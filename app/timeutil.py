"""UTC 时刻解析与规范化。

两种规范串，各司其职：

- **定宽存储串**（`canon_store`）：始终 27 字符、6 位微秒、Z 结尾。
  所有参与 SQL 比较/排序/精确匹配的字段（readings.read_at、
  orders.loaded_at/unloaded_at）一律用它——等宽结构保证字典序即实际时间序，
  SQL 可直接做区间重叠判断与 ORDER BY。
  （旧版对整秒省略小数，得到 20 字符紧凑串，与 27 字符小数串混排时
  'Z'(0x5A) > '.'(0x2E)，字典序在秒边界与实际时间序相反，
  曾导致亚秒误拒/漏判；库升级由 app.db 的迁移把旧串补齐为定宽串。）

- **紧凑 API 串**（`canon`）：整秒省略小数部分，与旧版 API 输出一致。
  仅用于响应序列化与 updated_at 等展示字段，不参与任何比较。
"""

from __future__ import annotations

from datetime import datetime, timezone


class TimeError(ValueError):
    """时刻字段不合法（缺时区等）。"""


def parse_utc(value: datetime | str, field: str) -> datetime:
    """把入参解析为带时区的 datetime，并换算到 UTC。

    只接受带时区信息的时刻；裸时间（naive）一律拒绝，
    避免调用方误以为本地时间已按 UTC 处理。
    """
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            raise TimeError(f"{field} 不能为空")
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise TimeError(f"{field} 不是合法 ISO-8601 时刻: {text!r}") from exc
    if dt.tzinfo is None:
        raise TimeError(f"{field} 必须带时区偏移（UTC 时刻请用 Z 或 +00:00）")
    return dt.astimezone(timezone.utc)


def canon(dt: datetime) -> str:
    """紧凑规范 UTC 串（API 格式）：2026-01-01T08:00:00Z 或带 6 位微秒。"""
    dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def canon_store(dt: datetime) -> str:
    """定宽存储串：始终 27 字符（6 位微秒），字典序 == 实际 UTC 时间序。"""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def api_form(stored: str) -> str:
    """库存时刻串 -> API 紧凑串（整秒去掉 .000000），保证 API 时间格式照旧。"""
    return canon(parse_utc(stored, "stored_at"))


def now_iso() -> str:
    return canon(datetime.now(tz=timezone.utc))
