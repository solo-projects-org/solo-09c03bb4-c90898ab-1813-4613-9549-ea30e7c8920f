"""业务逻辑：读数补录/更正、装车单整批替换与重叠校验、轮对走行公里查询。

设计要点：
- 走行公里与待核项在查询时现算，读数表只按 (机车, 时刻) 做单行 upsert，
  改一笔读数不触碰该机车任何装车单，无需重扫。
- 一次查询在同一个只读快照事务内完成，累计公里、待核项、冲突列表必然
  来自同一已提交状态。
- 装车单整批替换在一个写事务内：先删后插再全量校验，任一重叠即回滚，
  调用方失败后仍读到原台账；成功则按新台账出数。
- 所有参与 SQL 比较/排序/匹配的时刻一律存定宽 UTC 串（canon_store），
  字典序即实际时间序；API 出参再转回紧凑格式（api_form），格式照旧。
"""

from __future__ import annotations

import sqlite3

from .models import (
    ConflictPair,
    MountRecord,
    OrderIn,
    PendingItem,
    ReadingIn,
    ReadingOut,
    ReplaceResult,
    WheelsetHistory,
)
from .timeutil import api_form, canon_store, now_iso, parse_utc

# 未卸车的开口区间用远期哨兵值参与重叠比较；定宽串字典序即时间序。
_OPEN_END = "9999-12-31T23:59:59.999999Z"

# 冲突待核原因：装车区间与他单重叠，暂缓计入累计里程，待人工核。
REASON_CONFLICT = "interval_conflict"


class LedgerError(Exception):
    """台账校验未通过（区间重叠等），整笔写事务已回滚。"""

    def __init__(self, message: str, violations: list[str] | None = None) -> None:
        super().__init__(message)
        self.violations = violations or []


def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='ledger_version'").fetchone()
    return int(row["value"])


def _bump_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
        "WHERE key='ledger_version'"
    )
    return get_version(conn)


def _fmt_interval(loaded: str, unloaded: str | None) -> str:
    """库存时刻串 -> 展示用区间（API 紧凑格式；未卸车为开口区间）。"""
    end = api_form(unloaded) if unloaded is not None else "未卸车"
    return f"[{api_form(loaded)}, {end})"


# ---------- 机车累计公里读数 ----------

def upsert_reading(conn: sqlite3.Connection, payload: ReadingIn) -> ReadingOut:
    """按 (机车, UTC 时刻) 补录或更正一笔读数；不存在则插，存在则改。"""
    read_at = canon_store(parse_utc(payload.read_at, "read_at"))
    stamp = now_iso()
    existing = conn.execute(
        "SELECT 1 FROM readings WHERE locomotive=? AND read_at=?",
        (payload.locomotive, read_at),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO readings(locomotive, read_at, km, updated_at) VALUES(?,?,?,?)",
            (payload.locomotive, read_at, payload.km, stamp),
        )
    else:
        # 只动这一行；装车单表完全不参与，O(1) 更正。
        conn.execute(
            "UPDATE readings SET km=?, updated_at=? WHERE locomotive=? AND read_at=?",
            (payload.km, stamp, payload.locomotive, read_at),
        )
    row = conn.execute(
        "SELECT locomotive, read_at, km, updated_at FROM readings "
        "WHERE locomotive=? AND read_at=?",
        (payload.locomotive, read_at),
    ).fetchone()
    return ReadingOut(
        locomotive=row["locomotive"],
        read_at=api_form(row["read_at"]),
        km=row["km"],
        updated_at=row["updated_at"],
    )


def list_readings(conn: sqlite3.Connection, locomotive: str) -> list[ReadingOut]:
    # 定宽存储串字典序即实际时间序，ORDER BY 直接按实际 UTC 时刻排序。
    rows = conn.execute(
        "SELECT locomotive, read_at, km, updated_at FROM readings "
        "WHERE locomotive=? ORDER BY read_at",
        (locomotive,),
    ).fetchall()
    return [
        ReadingOut(
            locomotive=r["locomotive"],
            read_at=api_form(r["read_at"]),
            km=r["km"],
            updated_at=r["updated_at"],
        )
        for r in rows
    ]


# ---------- 装车单整批替换 ----------

def _overlap_violations(conn: sqlite3.Connection) -> list[str]:
    """全量台账重叠校验：同一轮对、或同一机车同一轮位，装车区间不得相交。

    按实际 UTC 时刻判定（定宽存储串字典序即时间序）；首尾相接
    （一单 unloaded_at 等于另一单 loaded_at）允许，故用严格不等号。
    未卸车单按开口区间（终点取远期哨兵值）参与判断。
    """
    rows = conn.execute(
        """
        SELECT a.order_no AS a_no, b.order_no AS b_no,
               a.wheelset_id AS a_ws, b.wheelset_id AS b_ws,
               a.locomotive AS loco, a.wheel_pos AS pos,
               a.loaded_at AS a_loaded, a.unloaded_at AS a_unloaded,
               b.loaded_at AS b_loaded, b.unloaded_at AS b_unloaded
        FROM orders a
        JOIN orders b
          ON a.order_no < b.order_no
         AND (
               a.wheelset_id = b.wheelset_id
            OR (a.locomotive = b.locomotive AND a.wheel_pos = b.wheel_pos)
         )
        WHERE COALESCE(a.unloaded_at, :open_end) > b.loaded_at
          AND COALESCE(b.unloaded_at, :open_end) > a.loaded_at
        ORDER BY a_no, b_no
        """,
        {"open_end": _OPEN_END},
    ).fetchall()

    violations: list[str] = []
    for r in rows:
        scope = (
            f"轮对 {r['a_ws']}"
            if r["a_ws"] == r["b_ws"]
            else f"机车 {r['loco']} 轮位 {r['pos']}"
        )
        violations.append(
            f"{scope} 的装车区间重叠: 单号 {r['a_no']} "
            f"{_fmt_interval(r['a_loaded'], r['a_unloaded'])} 与 {r['b_no']} "
            f"{_fmt_interval(r['b_loaded'], r['b_unloaded'])}"
        )
    return violations


def replace_orders(conn: sqlite3.Connection, batch: list[OrderIn]) -> ReplaceResult:
    """按批整体替换台账：替换后全量校验，不通过则回滚并抛 LedgerError。"""
    stamp = now_iso()
    normalized = [
        (
            o.order_no,
            o.locomotive,
            o.wheel_pos,
            o.wheelset_id,
            canon_store(parse_utc(o.loaded_at, "loaded_at")),
            canon_store(parse_utc(o.unloaded_at, "unloaded_at"))
            if o.unloaded_at is not None
            else None,
            stamp,
        )
        for o in batch
    ]
    conn.execute("DELETE FROM orders")
    conn.executemany(
        "INSERT INTO orders(order_no, locomotive, wheel_pos, wheelset_id, "
        "loaded_at, unloaded_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        normalized,
    )
    violations = _overlap_violations(conn)
    if violations:
        # 抛出后由 write_tx 回滚：DELETE+INSERT 全部撤销，原台账继续供数。
        raise LedgerError(
            f"台账校验未通过，发现 {len(violations)} 处区间重叠，已整批回滚",
            violations,
        )
    version = _bump_version(conn)
    return ReplaceResult(
        replaced_orders=len(normalized), ledger_version=version, violations=[]
    )


# ---------- 轮对历次装车走行公里与待核 ----------

def _reading_km(
    conn: sqlite3.Connection, locomotive: str, read_at: str
) -> float | None:
    # read_at 为库存定宽串，与 readings.read_at 精确匹配（同一实际 UTC 时刻）。
    row = conn.execute(
        "SELECT km FROM readings WHERE locomotive=? AND read_at=?",
        (locomotive, read_at),
    ).fetchone()
    return None if row is None else float(row["km"])


# 只核查该轮对的装车单、以及这些单占用的 (机车, 轮位) 上的全部装车单；
# 只上报至少有一侧属于本查询轮对的冲突对（与“它”有关的冲突）。
_CONFLICT_SQL = """
WITH ws_marks AS (
    SELECT DISTINCT locomotive, wheel_pos FROM orders WHERE wheelset_id = :ws
),
pool AS (
    SELECT order_no, wheelset_id, locomotive, wheel_pos, loaded_at, unloaded_at
    FROM orders
    WHERE wheelset_id = :ws
    UNION
    SELECT o.order_no, o.wheelset_id, o.locomotive, o.wheel_pos,
           o.loaded_at, o.unloaded_at
    FROM orders o
    JOIN ws_marks m
      ON m.locomotive = o.locomotive AND m.wheel_pos = o.wheel_pos
)
SELECT a.order_no AS a_no, b.order_no AS b_no,
       a.wheelset_id AS a_ws, b.wheelset_id AS b_ws,
       a.locomotive AS loco, a.wheel_pos AS pos,
       a.loaded_at AS a_loaded, a.unloaded_at AS a_unloaded,
       b.loaded_at AS b_loaded, b.unloaded_at AS b_unloaded
FROM pool a
JOIN pool b
  ON a.order_no < b.order_no
 AND (
       a.wheelset_id = b.wheelset_id
    OR (a.locomotive = b.locomotive AND a.wheel_pos = b.wheel_pos)
 )
WHERE (a.wheelset_id = :ws OR b.wheelset_id = :ws)
  AND COALESCE(a.unloaded_at, :open_end) > b.loaded_at
  AND COALESCE(b.unloaded_at, :open_end) > a.loaded_at
ORDER BY a_no, b_no
"""


def _wheelset_conflicts(
    conn: sqlite3.Connection, wheelset_id: str
) -> tuple[list[ConflictPair], dict[str, list[str]]]:
    """按实际 UTC 时刻核查该轮对及关联机车轮位的装车单。

    返回 (冲突对列表, 本查询轮对涉冲突单号 -> 对方单号列表)。
    新提交批次已过全量校验，正常不会有冲突；这里的冲突主要来自旧库
    （旧版紧凑串比较在秒边界漏判放进来的亚秒重叠单），升级保留原单后
    由查询侧识别、暂缓计入累计里程，待人工核。
    """
    rows = conn.execute(
        _CONFLICT_SQL, {"ws": wheelset_id, "open_end": _OPEN_END}
    ).fetchall()
    pairs: list[ConflictPair] = []
    peers: dict[str, list[str]] = {}
    for r in rows:
        same_ws = r["a_ws"] == r["b_ws"]
        if r["a_ws"] == wheelset_id:
            own, other = r["a_no"], r["b_no"]
        else:
            own, other = r["b_no"], r["a_no"]
        scope = (
            f"轮对 {r['a_ws']}"
            if same_ws
            else f"机车 {r['loco']} 轮位 {r['pos']}"
        )
        pairs.append(
            ConflictPair(
                order_no=own,
                other_order_no=other,
                dimension="wheelset" if same_ws else "loco_pos",
                detail=(
                    f"{scope} 的装车区间重叠: 单号 {r['a_no']} "
                    f"{_fmt_interval(r['a_loaded'], r['a_unloaded'])} 与 "
                    f"{r['b_no']} {_fmt_interval(r['b_loaded'], r['b_unloaded'])}"
                ),
            )
        )
        # 属于本查询轮对的每一侧都暂缓计入（同轮对冲突时双方都是本侧）。
        if r["a_ws"] == wheelset_id:
            peers.setdefault(r["a_no"], []).append(r["b_no"])
        if r["b_ws"] == wheelset_id:
            peers.setdefault(r["b_no"], []).append(r["a_no"])
    return pairs, peers


def wheelset_history(conn: sqlite3.Connection, wheelset_id: str) -> WheelsetHistory:
    """同一快照内汇总某轮对历次装车：走行公里现算，待核与冲突逐条列出。"""
    version = get_version(conn)
    rows = conn.execute(
        "SELECT order_no, locomotive, wheel_pos, wheelset_id, loaded_at, unloaded_at "
        "FROM orders WHERE wheelset_id=? ORDER BY loaded_at, order_no",
        (wheelset_id,),
    ).fetchall()
    conflicts, conflict_peers = _wheelset_conflicts(conn, wheelset_id)

    records: list[MountRecord] = []
    pending_items: list[PendingItem] = []
    confirmed_total = 0.0

    for r in rows:
        loaded_km = _reading_km(conn, r["locomotive"], r["loaded_at"])
        unloaded_km = (
            _reading_km(conn, r["locomotive"], r["unloaded_at"])
            if r["unloaded_at"] is not None
            else None
        )

        pending: list[str] = []
        if loaded_km is None:
            reason = "missing_loaded_reading"
            pending.append(reason)
            pending_items.append(
                PendingItem(
                    order_no=r["order_no"],
                    locomotive=r["locomotive"],
                    wheel_pos=r["wheel_pos"],
                    reason=reason,
                    detail=f"缺装车时刻 {api_form(r['loaded_at'])} 的机车累计公里读数",
                )
            )
        if r["unloaded_at"] is None:
            # 还在装车中：没有卸车端读数是正常状态，不列为待核，也不计走行公里。
            pass
        elif unloaded_km is None:
            reason = "missing_unloaded_reading"
            pending.append(reason)
            pending_items.append(
                PendingItem(
                    order_no=r["order_no"],
                    locomotive=r["locomotive"],
                    wheel_pos=r["wheel_pos"],
                    reason=reason,
                    detail=f"缺卸车时刻 {api_form(r['unloaded_at'])} 的机车累计公里读数",
                )
            )

        km: float | None = None
        if loaded_km is not None and unloaded_km is not None:
            km = unloaded_km - loaded_km
            if km < 0:
                reason = "km_regression"
                pending.append(reason)
                pending_items.append(
                    PendingItem(
                        order_no=r["order_no"],
                        locomotive=r["locomotive"],
                        wheel_pos=r["wheel_pos"],
                        reason=reason,
                        detail=(
                            f"读数倒退: 装车 {loaded_km} -> 卸车 {unloaded_km}，"
                            f"差值 {km}；公里数仍按差值计入，待人工核"
                        ),
                    )
                )

        peers = conflict_peers.get(r["order_no"])
        if peers:
            # 冲突单：列入待核，暂缓计入累计里程（其他装车照常计入）。
            pending.append(REASON_CONFLICT)
            for other in peers:
                pending_items.append(
                    PendingItem(
                        order_no=r["order_no"],
                        locomotive=r["locomotive"],
                        wheel_pos=r["wheel_pos"],
                        reason=REASON_CONFLICT,
                        detail=(
                            f"与单号 {other} 的装车区间按实际 UTC 时刻重叠，"
                            f"该单暂缓计入累计里程，待人工核"
                        ),
                    )
                )
        elif km is not None:
            # 核得的公里照常计入（含倒退单）；冲突单在上面的分支被拦下。
            confirmed_total += km

        records.append(
            MountRecord(
                order_no=r["order_no"],
                locomotive=r["locomotive"],
                wheel_pos=r["wheel_pos"],
                loaded_at=api_form(r["loaded_at"]),
                unloaded_at=api_form(r["unloaded_at"])
                if r["unloaded_at"] is not None
                else None,
                loaded_km=loaded_km,
                unloaded_km=unloaded_km,
                km=km,
                pending=pending,
            )
        )

    return WheelsetHistory(
        wheelset_id=wheelset_id,
        ledger_version=version,
        record_count=len(records),
        confirmed_km_total=round(confirmed_total, 6),
        pending_count=len(pending_items),
        pending_items=pending_items,
        records=records,
        conflicts=conflicts,
    )


def health_stats(conn: sqlite3.Connection) -> dict:
    reading_count = conn.execute("SELECT COUNT(*) AS c FROM readings").fetchone()["c"]
    order_count = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
    return {
        "status": "ok",
        "ledger_version": get_version(conn),
        "reading_count": reading_count,
        "order_count": order_count,
    }
