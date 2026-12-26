# -*- coding: utf-8 -*-
"""monitor/commodity_factors.py — 大宗商品因子（金银比/铜油比/商品广度），确定性非 LLM。

接入目标（情报领域补强 T68·因子层）：
  - relationship_matrix 加 `commodities` 键（第七路，TTL 缓存）
  - agent_tree._decision_signals 加 `commodity_factors`（仿 T57 cycle_phase）
  - quant_cycle_phase 加 commodity 旁路信号（不喂长周期滤波）

纯函数 compute_factors：零 I/O，数据由调用方准备（hist_map）；fail-closed——任一成分
历史不足 → 该因子 blocked（绝不估算）。数据层 commodity_hist_snapshot 复用
tools_api.get_commodities_history（新浪外盘日K，已有 6h 缓存）。

金银比 = GC=F/SI=F（同为美元/金衡盎司，单位一致可直接比）；
铜油比 = HG=F/CL=F（美元/磅 ÷ 美元/桶，惯例相对强度指标，非严格量纲可比）；
商品广度 = mean(zscore(原油/布伦特/铜/白银))（各成分自身窗口标准化后取均值，无量纲）。
"""
from __future__ import annotations

import time

import numpy as np

# 与 tools_api._COMMODITY_SINA 键一致
CORE_KEYS = ("crude_oil", "brent", "copper", "silver", "gold")
_WINDOW = 60
_MOM = 20

_snapshot_cache = {"ts": 0.0, "data": None}
_SNAPSHOT_TTL = 300  # 5 分钟（与 _gold_nasdaq_corr 同级，避免每次进 Tab 重抓新浪）


def _series(hist, key):
    return [float(c) for _d, c in (hist.get(key) or []) if c is not None]


def _aligned_ratio(hist, num_key, den_key):
    """两成分按日期交集对齐后逐日比值（金银比/铜油比）。"""
    nm = {d: float(c) for d, c in (hist.get(num_key) or []) if c is not None}
    dm = {d: float(c) for d, c in (hist.get(den_key) or []) if c is not None}
    common = sorted(set(nm) & set(dm))
    return [nm[d] / dm[d] for d in common if dm[d]]


def _zs(values, cur):
    if len(values) < 5:
        return None
    m = float(np.mean(values))
    s = float(np.std(values, ddof=1)) if len(values) > 1 else 0.0
    if s <= 1e-12:
        return 0.0
    return (float(cur) - m) / s


def _percentile(values, cur):
    if not values:
        return None
    return round(100.0 * sum(1 for v in values if v <= cur) / len(values), 1)


def _momentum(values, n=_MOM):
    if len(values) <= n or not values[-n]:
        return None
    return round((values[-1] / values[-n] - 1.0) * 100.0, 2)


def _direction(z):
    if z is None:
        return "unknown"
    if z >= 0.5:
        return "high"
    if z <= -0.5:
        return "low"
    return "mid"


def compute_factors(hist_map, window=_WINDOW, mom=_MOM):
    """纯函数：金银比/铜油比/商品广度 → {status, factors}。fail-closed。

    hist_map: {key: [(date, close), ...]}（crude_oil/brent/copper/silver/gold，升序）。
    """
    def _factor(name, series, note):
        """单因子计算：样本<5 → blocked，否则 z/方向/分位/动量。"""
        if len(series) < 5:
            return {"name": name, "status": "blocked",
                    "reason": "历史样本不足（<5 交易日）", "note": note}
        cur = series[-1]
        z = _zs(series, cur)
        return {"name": name, "status": "ok", "value": round(cur, 3),
                "zscore": round(z, 2) if z is not None else None,
                "direction": _direction(z),
                "percentile": _percentile(series, cur),
                "momentum_pct": _momentum(series, mom),
                "note": note}

    gs = _aligned_ratio(hist_map, "gold", "silver")
    co = _aligned_ratio(hist_map, "copper", "crude_oil")
    f_gs = _factor("gold_silver", gs,
                   "金银比=GC=F/SI=F（同为美元/金衡盎司，单位一致可直接比）")
    f_co = _factor("copper_oil", co,
                   "铜油比=HG=F/CL=F（美元/磅÷美元/桶，惯例相对强度，非严格量纲可比）")
    zs = []
    for k in ("crude_oil", "brent", "copper", "silver"):
        s = _series(hist_map, k)
        if len(s) >= 5:
            z = _zs(s, s[-1])
            if z is not None:
                zs.append(z)
    if len(zs) == 4:
        bz = float(np.mean(zs))
        f_br = {"name": "breadth", "status": "ok", "value": round(bz, 3),
                "zscore": round(bz, 2), "direction": _direction(bz),
                "percentile": None, "momentum_pct": None,
                "note": "商品广度=mean(zscore(原油/布伦特/铜/白银))（各成分自身窗口标准化）"}
    else:
        f_br = {"name": "breadth", "status": "blocked",
                "reason": "成分缺失（需原油/布伦特/铜/白银全部）",
                "note": "商品广度=mean(zscore(原油/布伦特/铜/白银))"}
    return {"status": "ok", "factors": {"gold_silver": f_gs, "copper_oil": f_co, "breadth": f_br}}


def commodity_hist_snapshot(days=90):
    """取核心商品历史（tools_api.get_commodities_history），供 compute_factors。fail-closed。"""
    from body.core.data_engine import tools_api
    hist = {}
    for k in CORE_KEYS:
        try:
            hist[k] = tools_api.get_commodities_history(k, days=days) or []
        except Exception:
            hist[k] = []
    if not any(hist.values()):
        return {"status": "blocked", "reason": "商品历史全取不到（数据源限流/休市）"}
    return {"status": "ok", "hist_map": hist, "days": int(days)}


def snapshot(days=90):
    """带 TTL 缓存的完整快照：{status, factors, as_of, degraded}。"""
    now = time.time()
    if _snapshot_cache["data"] is not None and now - _snapshot_cache["ts"] < _SNAPSHOT_TTL:
        return _snapshot_cache["data"]
    hs = commodity_hist_snapshot(days=days)
    if hs.get("status") != "ok":
        out = {"status": "blocked", "reason": hs.get("reason", "商品因子不可算"),
               "degraded": ["commodity:" + (hs.get("reason") or "no_data")]}
        _snapshot_cache["data"] = out
        _snapshot_cache["ts"] = now
        return out
    cf = compute_factors(hs["hist_map"])
    ok = [k for k, v in cf["factors"].items() if v.get("status") == "ok"]
    degraded = ["commodity:%s" % k for k, v in cf["factors"].items() if v.get("status") != "ok"]
    out = {"status": "ok" if ok else "blocked", "factors": cf["factors"],
           "ok": ok, "degraded": degraded,
           "as_of": time.strftime("%Y-%m-%d %H:%M:%S")}
    _snapshot_cache["data"] = out
    _snapshot_cache["ts"] = now
    return out
