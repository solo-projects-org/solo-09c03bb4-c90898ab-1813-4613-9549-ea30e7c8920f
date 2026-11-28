"""服务层测试：重叠校验、待核计算、读数更正的局部性、快照语义。"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app import db, service
from app.models import OrderIn, ReadingIn
from app.timeutil import canon_store, parse_utc

from .conftest import (
    LOCO,
    LOCO2,
    POS,
    POS2,
    T1,
    T2,
    T3,
    T4,
    WS,
    WS2,
    insert_order_stored,
    insert_reading_stored,
    order_no,
)


def _order(n, loco=LOCO, pos=POS, ws=WS, loaded=T1, unloaded=T2):
    return OrderIn(
        order_no=order_no(n),
        locomotive=loco,
        wheel_pos=pos,
        wheelset_id=ws,
        loaded_at=parse_utc(loaded, "loaded_at"),
        unloaded_at=parse_utc(unloaded, "unloaded_at") if unloaded else None,
    )


def _reading(loco, ts, km):
    return ReadingIn(
        locomotive=loco, read_at=parse_utc(ts, "read_at"), km=km
    )


# ---------- 基本走行公里与待核 ----------

def test_happy_path_km_is_endpoint_difference(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1520.5))
        result = service.replace_orders(c, [_order(1)])
        assert result.replaced_orders == 1
        assert result.ledger_version == 1

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.record_count == 1
    assert hist.confirmed_km_total == pytest.approx(520.5)
    assert hist.pending_count == 0
    rec = hist.records[0]
    assert rec.km == pytest.approx(520.5)
    assert rec.pending == []


def test_missing_each_end_listed_separately(tmp_db):
    # 只给装车端，缺卸车端
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.replace_orders(c, [_order(1)])
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.pending_count == 1
    assert hist.pending_items[0].reason == "missing_unloaded_reading"
    assert hist.records[0].km is None
    assert hist.confirmed_km_total == 0.0

    # 换成只有卸车端（缺装车端）
    with db.write_tx(tmp_db) as c:
        c.execute("DELETE FROM readings")
        service.upsert_reading(c, _reading(LOCO, T2, 2000.0))
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    reasons = {p.reason for p in hist.pending_items}
    assert reasons == {"missing_loaded_reading"}
    assert hist.records[0].km is None


def test_regression_km_still_counted_and_flagged(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 2000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1980.0))  # 倒退 20
        service.replace_orders(c, [_order(1), _order(2, ws=WS, loaded=T3, unloaded=T4)])
        service.upsert_reading(c, _reading(LOCO, T3, 1980.0))
        service.upsert_reading(c, _reading(LOCO, T4, 2080.0))  # 正常 +100

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.pending_count == 1
    assert hist.pending_items[0].reason == "km_regression"
    # 倒退单 -20 照常计入：-20 + 100 = 80
    assert hist.confirmed_km_total == pytest.approx(80.0)
    by_no = {r.order_no: r for r in hist.records}
    assert by_no[order_no(1)].km == pytest.approx(-20.0)
    assert by_no[order_no(1)].pending == ["km_regression"]
    assert by_no[order_no(2)].pending == []


def test_open_order_unloaded_end_not_pending(tmp_db):
    # 未卸车：只查装车端读数，不把缺卸车端当待核，也不计公里
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 500.0))
        service.replace_orders(c, [_order(1, unloaded=None)])
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.records[0].unloaded_at is None
    assert hist.pending_count == 0
    assert hist.confirmed_km_total == 0.0

    # 未卸车且连装车端读数也没有 -> 仍要列缺装车端
    with db.write_tx(tmp_db) as c:
        c.execute("DELETE FROM readings")
    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert [p.reason for p in hist.pending_items] == ["missing_loaded_reading"]


# ---------- 重叠校验 ----------

def test_touching_intervals_allowed(tmp_db):
    # 首尾相接：单1 [T1,T2)，单2 [T2,T3)
    with db.write_tx(tmp_db) as c:
        result = service.replace_orders(
            c,
            [_order(1, loaded=T1, unloaded=T2), _order(2, loaded=T2, unloaded=T3)],
        )
    assert result.replaced_orders == 2


def test_touching_on_both_dims_and_three_chain(tmp_db):
    # 同一轮对三连单首尾相接；同时同机车同轮位也相接，均应放行
    with db.write_tx(tmp_db) as c:
        service.replace_orders(
            c,
            [
                _order(1, loaded=T1, unloaded=T2),
                _order(2, loaded=T2, unloaded=T3),
                _order(3, loaded=T3, unloaded=T4),
            ],
        )
    # 越过相接点一秒即重叠：单1 卸车晚于单2 装车 -> 拒绝
    bad = [
        _order(1, loaded=T1, unloaded="2026-01-03T08:00:01Z"),
        _order(2, loaded=T2, unloaded=T3),
    ]
    with pytest.raises(service.LedgerError):
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)


def test_wheelset_overlap_rejected_and_rolled_back(tmp_db):
    # 先落一份合法台账
    with db.write_tx(tmp_db) as c:
        service.replace_orders(c, [_order(1, loaded=T1, unloaded=T2)])

    bad = [_order(1, loaded=T1, unloaded=T2), _order(2, loaded=T1, unloaded=T3)]
    with pytest.raises(service.LedgerError) as ei:
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)
    assert len(ei.value.violations) == 1
    assert "轮对" in ei.value.violations[0]

    # 回滚后原台账仍在
    with db.read_tx(tmp_db) as c:
        n = c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        assert n == 1
        hist = service.wheelset_history(c, WS)
    assert [r.order_no for r in hist.records] == [order_no(1)]
    assert service.get_version(c) == 1


def test_same_loco_same_position_overlap_rejected(tmp_db):
    # 不同轮对但同一机车同一轮位重叠
    bad = [
        _order(1, ws=WS, loaded=T1, unloaded=T3),
        _order(2, ws=WS2, loaded=T2, unloaded=T4),
    ]
    with pytest.raises(service.LedgerError) as ei:
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)
    assert any("轮位" in v for v in ei.value.violations)
    with db.read_tx(tmp_db) as c:
        assert c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"] == 0


def test_different_positions_do_not_conflict(tmp_db):
    # 同机车不同轮位可重叠
    with db.write_tx(tmp_db) as c:
        service.replace_orders(
            c,
            [
                _order(1, pos=POS, ws=WS, loaded=T1, unloaded=T3),
                _order(2, pos=POS2, ws=WS2, loaded=T2, unloaded=T4),
            ],
        )


def test_open_interval_overlaps_with_next_mount(tmp_db):
    # 开口区间（未卸车）与后续装车冲突
    bad = [
        _order(1, loaded=T1, unloaded=None),
        _order(2, loaded=T2, unloaded=T3),
    ]
    with pytest.raises(service.LedgerError):
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)


# ---------- 读数更正的局部性 ----------

def test_correct_reading_touches_only_reading_row(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1500.0))
        service.replace_orders(c, [_order(1)])

    before = dict(
        tmp_db.execute("SELECT * FROM orders WHERE order_no=?", (order_no(1),)).fetchone()
    )

    # 更正装车时刻读数（只改 readings 一行）
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1100.0))

    after = dict(
        tmp_db.execute("SELECT * FROM orders WHERE order_no=?", (order_no(1),)).fetchone()
    )
    assert after == before, "装车单行不应因读数更正而变化"

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    assert hist.records[0].loaded_km == 1100.0
    assert hist.records[0].km == pytest.approx(400.0)

    # 再补一笔其它时刻读数，仍不影响装车单表行数
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T3, 1600.0))
    with db.read_tx(tmp_db) as c:
        assert c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"] == 1


def test_upsert_same_key_updates_in_place(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T1, 1234.0))
        rows = c.execute(
            "SELECT km FROM readings WHERE locomotive=? AND read_at=?",
            (LOCO, canon_store(parse_utc(T1, "read_at"))),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["km"] == 1234.0


def test_non_utc_input_normalized(tmp_db):
    # 带 +08:00 偏移的时刻应换算成同一 UTC 键
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(
            c,
            ReadingIn(
                locomotive=LOCO,
                read_at=parse_utc("2026-01-01T16:00:00+08:00", "read_at"),
                km=10.0,
            ),
        )
        row = c.execute(
            "SELECT read_at FROM readings WHERE locomotive=?", (LOCO,)
        ).fetchone()
    # 库内一律存定宽 UTC 串（6 位微秒），字典序即实际时间序
    assert row["read_at"] == "2026-01-01T08:00:00.000000Z"


# ---------- 快照与并发 ----------

def test_read_not_blocked_by_open_write_transaction(tmp_db):
    # 写事务开启未提交期间，读仍返回旧的已提交状态
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.replace_orders(c, [_order(1)])

    tmp_db.execute("BEGIN IMMEDIATE")
    try:
        tmp_db.execute(
            "INSERT INTO readings(locomotive, read_at, km, updated_at) "
            "VALUES(?,?,?,?)",
            (LOCO2, T1, 9.0, "stamp"),
        )
        # 另开连接做只读查询，应看到提交前状态且不被阻塞
        ro = db.connect(tmp_db.execute("PRAGMA database_list").fetchone()["file"])
        with db.read_tx(ro) as rc:
            stats = service.health_stats(rc)
            # 未提交的第 2 笔读数不可见，仍只看到已提交的 1 笔
            assert stats["reading_count"] == 1
            assert stats["order_count"] == 1
        ro.close()
    finally:
        tmp_db.execute("ROLLBACK")


def test_history_snapshot_consistent_under_concurrent_correction(tmp_db):
    with db.write_tx(tmp_db) as c:
        service.upsert_reading(c, _reading(LOCO, T1, 1000.0))
        service.upsert_reading(c, _reading(LOCO, T2, 1500.0))
        service.replace_orders(c, [_order(1)])

    errors: list[Exception] = []
    seen: list[tuple[int, float]] = []

    def reader() -> None:
        try:
            ro = db.connect(
                tmp_db.execute("PRAGMA database_list").fetchone()["file"]
            )
            for _ in range(20):
                with db.read_tx(ro) as rc:
                    hist = service.wheelset_history(rc, WS)
                    # 快照内：版本号与公里数必然自洽
                    # （T1 读数 1000/1100/1200 对应差值 500/400/300）
                    seen.append((hist.ledger_version, hist.confirmed_km_total))
                    assert hist.confirmed_km_total in (500.0, 400.0, 300.0)
            ro.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    for km in (1100.0, 1200.0, 1000.0):
        with db.write_tx(tmp_db) as c:
            service.upsert_reading(c, _reading(LOCO, T1, km))
    t.join()
    assert not errors
    assert seen


# ---------- 亚秒精度：误拒/漏判回归（按实际 UTC 时刻校验） ----------

W2 = "2026-01-03T08:00:00Z"            # 整秒（与 T2 同一时刻）
W2_HALF = "2026-01-03T08:00:00.500000Z"  # 同一秒稍晚
W2_LATE = "2026-01-03T08:00:00.700000Z"  # 同一秒更晚


def test_subsecond_load_after_whole_second_unload_allowed(tmp_db):
    # 误拒回归：前一单整秒卸车，后一单同一秒稍晚装车 —— 实际不重叠，必须入账
    with db.write_tx(tmp_db) as c:
        result = service.replace_orders(
            c,
            [
                _order(1, loaded=T1, unloaded=W2),
                _order(2, loaded=W2_HALF, unloaded=T3),
            ],
        )
    assert result.replaced_orders == 2


def test_subsecond_unload_after_whole_second_load_rejected(tmp_db):
    # 漏判回归：后一单整秒装车，前一单同一秒稍晚才卸车 —— 实际重叠 0.7s，必须拒绝
    bad = [
        _order(1, loaded=T1, unloaded=W2_LATE),
        _order(2, loaded=W2, unloaded=T3),
    ]
    with pytest.raises(service.LedgerError) as ei:
        with db.write_tx(tmp_db) as c:
            service.replace_orders(c, bad)
    msg = " ".join(ei.value.violations)
    assert order_no(1) in msg and order_no(2) in msg
    # 整批回滚，台账为空
    with db.read_tx(tmp_db) as c:
        assert c.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"] == 0


def test_subsecond_exact_touch_still_allowed(tmp_db):
    # 同一实际时刻首尾相接（含亚秒精度相等）仍允许
    with db.write_tx(tmp_db) as c:
        service.replace_orders(
            c,
            [
                _order(1, loaded=T1, unloaded=W2_HALF),
                _order(2, loaded=W2_HALF, unloaded=T3),
            ],
        )


# ---------- 旧库升级：保留原单、冲突识别、读数按原时刻匹配与排序 ----------

L_LOAD = "2026-02-01T08:00:00Z"
L_UNLOAD_FRAC = "2026-02-03T10:00:00.700000Z"  # 前一单同秒稍晚才卸车
L_LOAD2 = "2026-02-03T10:00:00Z"               # 后一单整秒装车（旧代码漏判放行）
L_UNLOAD2 = "2026-02-05T10:00:00Z"
L_LOAD3 = "2026-02-06T08:00:00Z"
L_UNLOAD3 = "2026-02-08T08:00:00Z"


def _seed_legacy_overlap_db(conn):
    """旧版紧凑/混合格式直接写库：漏判的亚秒重叠对 + 一笔正常单 + 读数。"""
    insert_order_stored(conn, "MO-0001", LOCO, POS, WS, L_LOAD, L_UNLOAD_FRAC)
    insert_order_stored(conn, "MO-0002", LOCO, POS, WS, L_LOAD2, L_UNLOAD2)
    insert_order_stored(conn, "MO-0003", LOCO, POS, WS, L_LOAD3, L_UNLOAD3)
    for ts, km in (
        (L_LOAD, 5000.0),
        (L_LOAD2, 5799.3),
        (L_UNLOAD_FRAC, 5800.0),
        (L_UNLOAD2, 6400.0),
        (L_LOAD3, 6400.0),
        (L_UNLOAD3, 6700.0),
    ):
        insert_reading_stored(conn, LOCO, ts, km)


def test_legacy_upgrade_preserves_orders_and_flags_conflict(tmp_db):
    with db.write_tx(tmp_db) as c:
        _seed_legacy_overlap_db(c)

    # 升级：服务重启时 init_db 自动迁移；重复执行必须幂等
    db.init_db(tmp_db)
    db.init_db(tmp_db)

    # 原单保留、时刻不变（整秒紧凑串补齐为定宽串，小数串原样）
    rows = tmp_db.execute(
        "SELECT order_no, loaded_at, unloaded_at FROM orders ORDER BY order_no"
    ).fetchall()
    assert [r["order_no"] for r in rows] == ["MO-0001", "MO-0002", "MO-0003"]
    assert rows[0]["unloaded_at"] == L_UNLOAD_FRAC
    assert rows[1]["loaded_at"] == "2026-02-03T10:00:00.000000Z"
    assert parse_utc(rows[1]["loaded_at"], "t") == parse_utc(L_LOAD2, "t")

    with db.read_tx(tmp_db) as c:
        hist = service.wheelset_history(c, WS)
    # 冲突双方单号都列出；两冲突单暂缓计入；正常单 MO-0003 的 300 照常计入
    assert [(p.order_no, p.other_order_no) for p in hist.conflicts] == [
        ("MO-0001", "MO-0002")
    ]
    assert hist.conflicts[0].dimension == "wheelset"
    assert hist.confirmed_km_total == pytest.approx(300.0)
    by_no = {r.order_no: r for r in hist.records}
    assert by_no["MO-0001"].km == pytest.approx(800.0)
    assert by_no["MO-0002"].km == pytest.approx(600.7)
    assert by_no["MO-0001"].pending == ["interval_conflict"]
    assert by_no["MO-0002"].pending == ["interval_conflict"]
    assert by_no["MO-0003"].pending == []
    conflict_items = [p for p in hist.pending_items if p.reason == "interval_conflict"]
    assert {p.order_no for p in conflict_items} == {"MO-0001", "MO-0002"}


def test_legacy_reading_corrected_by_original_instant(tmp_db):
    # 旧库整秒读数，升级后按原时刻再次提交 -> 更正同一行，不新增
    with db.write_tx(tmp_db) as c:
        insert_reading_stored(c, LOCO, "2026-02-01T08:00:00Z", 5000.0)
    db.init_db(tmp_db)
    with db.write_tx(tmp_db) as c:
        out = service.upsert_reading(c, _reading(LOCO, "2026-02-01T08:00:00Z", 5123.0))
    assert out.read_at == "2026-02-01T08:00:00Z"  # API 时间格式照旧
    rows = tmp_db.execute(
        "SELECT read_at, km FROM readings WHERE locomotive=?", (LOCO,)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["km"] == 5123.0
    assert rows[0]["read_at"] == "2026-02-01T08:00:00.000000Z"


def test_readings_sorted_by_actual_time_mixed_legacy_formats(tmp_db):
    # 旧库混合格式：同秒的整秒紧凑串与小数串，升级后按实际时间排序
    with db.write_tx(tmp_db) as c:
        insert_reading_stored(c, LOCO, "2026-02-03T10:00:00.700000Z", 5800.0)
        insert_reading_stored(c, LOCO, "2026-02-03T10:00:00Z", 5799.3)
        insert_reading_stored(c, LOCO, "2026-02-01T08:00:00Z", 5000.0)
    db.init_db(tmp_db)
    with db.read_tx(tmp_db) as c:
        got = [r.read_at for r in service.list_readings(c, LOCO)]
    assert got == [
        "2026-02-01T08:00:00Z",
        "2026-02-03T10:00:00Z",
        "2026-02-03T10:00:00.700000Z",
    ]


def test_conflict_listed_from_both_wheelsets_and_scoped(tmp_db):
    # 同一机车轮位上的跨轮对冲突：涉事双方轮对各自查询都能看到冲突双方单号；
    # 与该轮对无关的他方冲突（MO-0002 x MO-0003）不出现在 WS 的查询里。
    def stored(ts):
        return canon_store(parse_utc(ts, "t"))

    with db.write_tx(tmp_db) as c:
        # A(WS) 与 B(WS2) 在同一 (机车,轮位) 上重叠 0.3s；C(WS3) 与 B 重叠 0.4s，与 A 无关
        insert_order_stored(c, "MO-0001", LOCO, POS, WS,
                            stored("2026-02-01T08:00:00Z"), stored("2026-02-03T10:00:00.300000Z"))
        insert_order_stored(c, "MO-0002", LOCO, POS, WS2,
                            stored("2026-02-03T10:00:00Z"), stored("2026-02-05T10:00:00.400000Z"))
        insert_order_stored(c, "MO-0003", LOCO, POS, "WS-999",
                            stored("2026-02-05T10:00:00Z"), stored("2026-02-07T10:00:00Z"))
        for ts, km in (
            ("2026-02-01T08:00:00Z", 100.0),
            ("2026-02-03T10:00:00Z", 159.0),
            ("2026-02-03T10:00:00.300000Z", 160.0),
            ("2026-02-05T10:00:00Z", 299.0),
            ("2026-02-05T10:00:00.400000Z", 300.0),
            ("2026-02-07T10:00:00Z", 400.0),
        ):
            insert_reading_stored(c, LOCO, stored(ts), km)

    with db.read_tx(tmp_db) as c:
        h_ws = service.wheelset_history(c, WS)
        h_ws2 = service.wheelset_history(c, WS2)
        h_ws3 = service.wheelset_history(c, "WS-999")

    # WS：只列与自己有关的 (MO-0001, MO-0002)，不列 MO-0002 x MO-0003
    assert [(p.order_no, p.other_order_no) for p in h_ws.conflicts] == [
        ("MO-0001", "MO-0002")
    ]
    assert h_ws.conflicts[0].dimension == "loco_pos"
    assert h_ws.confirmed_km_total == 0.0  # 唯一一单涉冲突，暂缓计入

    # WS2：两段冲突都列出，本侧单号在前
    assert [(p.order_no, p.other_order_no) for p in h_ws2.conflicts] == [
        ("MO-0002", "MO-0001"),
        ("MO-0002", "MO-0003"),
    ]
    assert h_ws2.confirmed_km_total == 0.0

    # WS3：只看到 (MO-0003, MO-0002)
    assert [(p.order_no, p.other_order_no) for p in h_ws3.conflicts] == [
        ("MO-0003", "MO-0002")
    ]
    assert h_ws3.confirmed_km_total == 0.0
