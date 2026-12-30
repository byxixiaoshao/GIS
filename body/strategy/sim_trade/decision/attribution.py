"""模拟交易域 · 决策链（S6 拆分，decision/ 包）。

原 decision.py（1679 行）拆分：scores/gates/review/agent/attribution/evidence/
graph/discipline/round 9 模块 + __init__ 全量 re-export。行为零改动。
"""
import json
import logging
import os
import re
import datetime
import concurrent.futures

from body.core.data_engine import tools_api as tools
import body.core.data_engine.core_engine as ce
from body._shared import agent_base as _ab

log = logging.getLogger("decision")


def _attribution_direction(signals, results):
    """归因方向 typed 提取（非 LLM）：子 Agent report.direction 优先，否则 MC 上涨概率派生。

    返回 "bullish"|"bearish"|"neutral"|"unknown"。
    """
    for r in (results or []):
        dr = ((r.get("report") or {}).get("direction")
              or (r.get("data") or {}).get("direction"))
        if dr in ("bullish", "bearish", "neutral", "long", "short"):
            return {"long": "bullish", "short": "bearish"}.get(dr, dr)
    p = ((signals or {}).get("mc_gold") or {}).get("probability_up")
    if isinstance(p, (int, float)):
        return "bearish" if p < 0.45 else ("bullish" if p > 0.55 else "neutral")
    return "unknown"



def _typed_attribution(signals):
    """H-5：typed code 确定性归因提取（非 LLM），补 evidence_id/as_of（可追溯）。

    signals（_decision_signals 输出）各字段缺 evidence_id/as_of（H-5 round2 ②③ 正是此），
    此处为每个非空归因字段自动生成 evidence_id + as_of，供 CorrectionAgent 可追溯。
    """
    if not isinstance(signals, dict):
        return {}
    out = {}
    _now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for k in ("beta_alpha", "event_timing", "technical_volume", "mc_gold",
              "event_reversal", "hedge_signal", "real_rate", "liquidity_state",
              "corr_gold_nasdaq", "cycle_phase", "commodity_factors"):
        v = signals.get(k)
        if v is None:
            continue
        if isinstance(v, dict):
            item = dict(v)
            # evidence_id 用 signals 对象字段名（可追溯，CorrectionAgent 认"signals 字段名"）
            item.setdefault("evidence_id", k)
            item.setdefault("as_of", _now)
            out[k] = item
        else:
            out[k] = {"value": v, "evidence_id": k, "as_of": _now}
    if signals.get("corr_gold_nasdaq_note"):
        out["corr_gold_nasdaq_note"] = signals["corr_gold_nasdaq_note"]
    return out



def _attribution_note(attr):
    """H-5：归因摘要文本（typed code 确定性，供 CorrectionAgent 审 reasoning 可见完整归因）。"""
    parts = []
    for k in ("beta_alpha", "event_timing", "technical_volume", "mc_gold",
              "event_reversal", "hedge_signal", "real_rate", "liquidity_state",
              "cycle_phase", "commodity_factors"):
        v = attr.get(k)
        if v is None:
            continue
        eid = v.get("evidence_id") if isinstance(v, dict) else None
        s = json.dumps(v, ensure_ascii=False, default=str)
        if len(s) > 120:
            s = s[:120] + "…"
        parts.append("%s=%s(evidence_id=%s)" % (k, s, eid or "typed"))
    return "；".join(parts)



def _apply_position_sizing(decision, signals, account_id):
    """T52 概率加权 sizing：prob_up（黄金 MC）+ vol（标的波动）+ 2% 风险预算 → qty。

    fail-closed：prob_up/vol/价/净值任一缺失 → blocked（不伪造 qty）；仅黄金 MC 有 prob_up
    （T35 signals.mc_gold），非黄金标的不自动定仓（决策须显式给 qty）。
    """
    sym = str((decision or {}).get("symbol") or "")
    side = (decision or {}).get("side")
    _mg = signals.get("mc_gold") if isinstance(signals.get("mc_gold"), dict) else {}
    pu = _mg.get("probability_up")
    if pu is None:
        return {"status": "blocked", "reason": "no_prob_up", "note": "仅黄金 MC 有 prob_up"}
    try:
        from body.strategy.sim_trade import trade_engine as _te
        from body.core.data_engine import tools_api as _ta
        vol = json.loads(_ta.quant_asset_volatility(sym, window=120)).get("volatility")
        price, _s = _te.get_realtime_price(sym)
        cls = _te.classify(sym)
        eq = _te.compute_equity(account_id)
        equity = eq.get("equity") if eq else None
    except Exception as e:
        return {"status": "blocked", "reason": "sizing_input_failed", "note": "%s" % e}
    if not vol or not price or not equity or not cls:
        return {"status": "blocked", "reason": "missing_input"}
    _asset_class, mult = cls
    try:
        sl = float(decision.get("sl_price")) if decision.get("sl_price") is not None else (
            price - 2 * price * vol if side == "buy" else price + 2 * price * vol)
    except (TypeError, ValueError):
        sl = None
    return _te.compute_position_sizing(pu, vol, price, sl, equity, mult)

__all__ = ['_attribution_direction', '_typed_attribution', '_attribution_note', '_apply_position_sizing']
