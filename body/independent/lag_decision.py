"""lag 决策模型（从同花顺 marketdb/updaters/auto.py 提取，去同花顺依赖，通用化）。

增量决策核心：以本地已有数据的"最大时间"为水位线，算落后多少，
按落后程度决定 FULL / INCREMENTAL / SKIP——不用等 API 支持 since-time。

解决"重启重抓 / 没水位线"：本地新鲜（lag=0）→ SKIP（0 流量）；
稍落后（lag<=max_lag）→ 增量（小窗口，只追加新）；大落后 → 全量重抓。

本模块只含决策逻辑（纯函数），不依赖任何数据库/HTTP/第三方。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# 产品决策：落后超过该阈值 → 全量重抓；否则走增量（小窗口）。
# 原项目取 7（10 日 dump 留 3 日重叠，lag>7 说明落后太多）。
DEFAULT_MAX_INCREMENTAL_LAG = 7


@dataclass(frozen=True)
class SyncDecision:
    mode: str          # "full" | "incremental" | "skip"
    lag: int           # 落后几个"周期单位"（交易日/批次）
    local_max: date | None
    target: date


def decide(
    local_max: date | None,
    trading_days: list[date],
    *,
    target: date | None = None,
    max_lag: int = DEFAULT_MAX_INCREMENTAL_LAG,
) -> SyncDecision:
    """决定 full/incremental/skip。

    local_max:   本地已有数据的最大日期（水位线）；None = 无数据 → full。
    trading_days: 周期日历（交易日列表，升序）；空 → 抛错。
    target:       目标日期（缺省 = trading_days 最后一天）。
    max_lag:      落后超过该值 → full（否则 incremental / skip）。
    """
    if not trading_days:
        raise RuntimeError("trading calendar is empty")
    end = target or trading_days[-1]

    if local_max is None:
        # 无本地数据 → 全量
        return SyncDecision(mode="full", lag=len(trading_days),
                            local_max=None, target=end)

    # 落后量：local_max 之后、end 之前（含 end）有多少个交易日
    lag = sum(1 for d in trading_days if local_max < d <= end)

    if lag == 0:
        mode = "skip"
    elif lag <= max_lag:
        mode = "incremental"
    else:
        mode = "full"

    return SyncDecision(mode=mode, lag=lag, local_max=local_max, target=end)


def decide_with_lag(
    local_max: date | None,
    lag: int,
    *,
    target: date,
    max_lag: int = DEFAULT_MAX_INCREMENTAL_LAG,
) -> SyncDecision:
    """当 lag 已算好时直接用（省去遍历交易日）。

    lag: 落后量（调用方自己算，如按批次/条数）。
    """
    if local_max is None:
        return SyncDecision(mode="full", lag=lag, local_max=None, target=target)
    if lag == 0:
        mode = "skip"
    elif lag <= max_lag:
        mode = "incremental"
    else:
        mode = "full"
    return SyncDecision(mode=mode, lag=lag, local_max=local_max, target=target)
