#!/usr/bin/env python3
"""生成一个"旧版"SQLite 库，用于演示升级迁移与旧库漏判的识别。

库里的一切时刻都按旧版紧凑格式存储（整秒省略小数部分），并包含
旧代码漏判放进来的亚秒重叠装车单：

- MO-0001 卸车 2026-02-03T10:00:00.700000Z，MO-0002 装车 2026-02-03T10:00:00Z
  （同一轮对，实际重叠 0.7s；旧版字典序比较放过）
- MO-0003 卸车 2026-02-08T08:00:00.300000Z，MO-0009 装车 2026-02-08T08:00:00Z
  （不同轮对、同一机车轮位，实际重叠 0.3s；旧版同样放过）
- MO-0004 无冲突，用于对照"其他装车照常计入"。

用法: python3 scripts/make_legacy_db.py <目标路径.db>
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timezone

# 旧版建表语句（与现版一致；本次修复不改表结构，只改时刻存储格式）。
LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    locomotive TEXT NOT NULL,
    read_at     TEXT NOT NULL,
    km          REAL NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (locomotive, read_at)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS orders (
    order_no    TEXT PRIMARY KEY,
    locomotive  TEXT NOT NULL,
    wheel_pos   TEXT NOT NULL,
    wheelset_id TEXT NOT NULL,
    loaded_at   TEXT NOT NULL,
    unloaded_at TEXT,
    updated_at  TEXT NOT NULL
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_orders_wheelset ON orders(wheelset_id, loaded_at);
CREATE INDEX IF NOT EXISTS idx_orders_loco_pos ON orders(locomotive, wheel_pos, loaded_at);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""

STAMP = "2026-02-01T00:00:00Z"


def canon_old(text: str) -> str:
    """旧版紧凑格式：整秒省略小数部分（正是秒边界比较出错的格式）。"""
    dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


ORDERS = [
    # (单号, 机车, 轮位, 轮对, 装车, 卸车)
    ("MO-0001", "DF4-9001", "L1", "WS-LEG-1", "2026-02-01T08:00:00Z", "2026-02-03T10:00:00.700000Z"),
    ("MO-0002", "DF4-9001", "L1", "WS-LEG-1", "2026-02-03T10:00:00Z", "2026-02-05T10:00:00Z"),
    ("MO-0003", "DF4-9001", "L1", "WS-LEG-1", "2026-02-06T08:00:00Z", "2026-02-08T08:00:00.300000Z"),
    ("MO-0009", "DF4-9001", "L1", "WS-LEG-2", "2026-02-08T08:00:00Z", "2026-02-10T08:00:00Z"),
    ("MO-0004", "DF4-9001", "L2", "WS-LEG-1", "2026-02-10T08:00:00Z", "2026-02-12T08:00:00Z"),
]

READINGS = [
    # (时刻, 累计公里)
    ("2026-02-01T08:00:00Z", 5000.0),
    ("2026-02-03T10:00:00Z", 5799.3),
    ("2026-02-03T10:00:00.700000Z", 5800.0),
    ("2026-02-05T10:00:00Z", 6400.0),
    ("2026-02-06T08:00:00Z", 6400.0),
    ("2026-02-08T08:00:00Z", 6500.0),
    ("2026-02-08T08:00:00.300000Z", 6500.1),
    ("2026-02-10T08:00:00Z", 6900.0),
    ("2026-02-12T08:00:00Z", 7100.0),
]


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = sys.argv[1]
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    if os.path.exists(path):
        sys.exit(f"目标已存在，拒绝覆盖: {path}")

    # 默认 journal 模式（非 WAL），单文件自包含，便于直接拷入数据卷。
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    conn.executemany(
        "INSERT INTO orders(order_no, locomotive, wheel_pos, wheelset_id,"
        " loaded_at, unloaded_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        [
            (no, loco, pos, ws, canon_old(loaded), canon_old(unloaded), STAMP)
            for no, loco, pos, ws, loaded, unloaded in ORDERS
        ],
    )
    conn.executemany(
        "INSERT INTO readings(locomotive, read_at, km, updated_at) VALUES (?,?,?,?)",
        [("DF4-9001", canon_old(ts), km, STAMP) for ts, km in READINGS],
    )
    conn.execute("INSERT INTO meta(key, value) VALUES ('ledger_version', '3')")
    conn.commit()
    conn.close()
    print(f"旧版库已生成: {path}（{len(ORDERS)} 单 / {len(READINGS)} 读数，紧凑时刻格式）")


if __name__ == "__main__":
    main()
