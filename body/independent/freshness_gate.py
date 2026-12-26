"""陈旧数据门禁（从同花顺 marketdb/checks/freshness.py 提取，通用化）。

fail-closed：本地数据落后超过阈值 → 拒绝增量，强制全量重下。
解决"陈旧数据不得用于判断"——宁可拒绝，也不拿过时数据继续。
"""
from __future__ import annotations

from datetime import date


class FreshnessError(RuntimeError):
    """本地数据落后超过安全阈值，拒绝增量更新。"""


def compute_lag(local_max: date | None, calendar: list[date], target: date) -> int:
    """落后量：local_max 之后、target 之前（含 target）的周期数。

    local_max 为 None（无数据）→ 落后整个日历长度。
    """
    if local_max is None:
        return len(calendar)
    return sum(1 for d in calendar if local_max < d <= target)


def freshness_or_raise(
    local_max: date | None,
    calendar: list[date],
    *,
    threshold: int,
    target: date,
) -> int:
    """计算落后量；超过 threshold 则抛 FreshnessError（fail-closed）。"""
    lag = compute_lag(local_max, calendar, target)
    if lag > threshold:
        raise FreshnessError(
            f"local data lags by {lag} units (threshold={threshold}). "
            "Refusing incremental update — re-download full snapshot first."
        )
    return lag
