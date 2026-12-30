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

from body.strategy.sim_trade.trade_config import load_trade_whitelist



GATE_CONSISTENCY_MIN = 60


GATE_CONSISTENCY_WARN = 80


SYMBOL_AGENT_MAP = load_trade_whitelist()["agents"]


def _open_gates(decision, signals, consistency, positions, results):
    """开仓前硬门禁链（typed code，非 LLM）：反向持仓 → 一致性 → 归因完整性 → 覆盖门槛。

    返回 {"blocked": {...}|None, "hold_reason": str|None, "warnings": [str]}；
    blocked 非空 → 拦截（fail-closed 不交易）；hold_reason 非空 → 该标的降级观望；
    全部放行 → blocked=None, hold_reason=None。门禁拦截由调用方记 log_event("reject")。
    """
    sym = decision.get("symbol")
    side = decision.get("side")
    warnings = []
    # 2.2 反向持仓硬约束（Q2：无 reversal_reason 豁免，一律 blocked）
    for p in (positions or {}).get("positions") or []:
        if p.get("symbol") == sym and p.get("side") and side and p["side"] != side:
            return {"blocked": {"status": "blocked", "reason": "opposite_position",
                                "note": "已持反向仓，禁止同 symbol 反向开仓（硬约束）"},
                    "hold_reason": None, "warnings": warnings}
    # 2.1 一致性硬门禁：<60 拦截 / 60-79 warning / >=80 或 None 放行
    score = (consistency or {}).get("score")
    if score is not None and score < GATE_CONSISTENCY_MIN:
        return {"blocked": {"status": "blocked", "reason": "inconsistent_with_signals",
                            "score": score, "items": (consistency or {}).get("items", [])},
                "hold_reason": None, "warnings": warnings}
    if score is not None and score < GATE_CONSISTENCY_WARN:
        warnings.append("一致性 %s（60-79），放行但需谨慎" % score)
    else:
        warnings.append("一致性 %s，放行" % (score if score is not None else "数据缺失（None）"))
    # 2.3 归因完整性：reasoning 含主因关键词且归因三键全 None/全 degraded → 拦截
    reasoning = decision.get("reasoning") or ""
    if any(k in reasoning for k in ("主因", "核心", "因为", "归因")):
        has_attr = any(signals.get(k) is not None
                       for k in ("beta_alpha", "event_timing", "technical_volume"))
        _dg = signals.get("degraded") or []
        all_degraded = bool(_dg) and all(
            k in _dg for k in ("beta_alpha", "event_timing", "technical_volume"))
        if not has_attr or all_degraded:
            return {"blocked": {"status": "blocked", "reason": "attribution_incomplete",
                                "note": "主因表述缺 Beta/超额、消息时点或技术量能（typed code 校验）"},
                    "hold_reason": None, "warnings": warnings}
    # 1.6 覆盖门槛：负责该标的的子 Agent 覆盖率 <0.5 → 降级 hold（映射外不降级，warning）
    owner = SYMBOL_AGENT_MAP.get(sym)
    if owner:
        rep = None
        for r in (results or []):
            if r.get("agent") == owner:
                rep = r.get("report")
                break
        if rep is None:
            warnings.append("%s 未唤醒或军报缺失（映射内，warning 不降级）" % owner)
        else:
            cov, tot = rep.get("covered", 0), rep.get("total", 0)
            if tot and (cov == 0 or cov / tot < 0.5):
                warnings.append("%s 覆盖率 %s/%s < 0.5，%s 降级 hold"
                                % (owner, cov, tot, sym))
                return {"blocked": None, "hold_reason": "low_coverage",
                        "warnings": warnings}
    return {"blocked": None, "hold_reason": None, "warnings": warnings}



def _gate_attribution(ctx):
    """归因方向 typed 提取（非 LLM）：子 Agent report.direction 优先，否则 MC 上涨概率派生。"""
    attribution = None
    for r in (ctx.get("sub_reports") or []):
        dr = ((r.get("report") or {}).get("direction")
               or (r.get("data") or {}).get("direction"))
        if dr in ("bullish", "bearish", "neutral", "long", "short"):
            attribution = {"long": "bullish", "short": "bearish"}.get(dr, dr)
            break
    if not attribution:
        p = ((ctx.get("signals") or {}).get("mc_gold") or {}).get("probability_up")
        if isinstance(p, (int, float)):
            attribution = ("bearish" if p < 0.45
                           else ("bullish" if p > 0.55 else "neutral"))
    return attribution or "unknown"



def _gate_contradiction(attribution, action_direction, ctx):
    """真实矛盾拦截（typed，非 LLM 自觉）：偏空却开多 / 偏空仍持多单。"""
    errors = []
    force = False
    if attribution == "bearish" and action_direction == "open_long":
        errors.append({"type": "contradiction",
                       "claim": "归因偏空（%s）却开多单" % attribution,
                       "reason": "归因偏空却开多单（typed 矛盾拦截）",
                       "required_fix": "改开空单，或先平多单再开空",
                       "evidence_id": None})
        force = True
    elif attribution == "bearish":
        for p in ((ctx.get("positions") or {}).get("positions") or []):
            if p.get("side") == "buy":
                errors.append({"type": "contradiction",
                               "claim": "归因偏空却仍持多单 %s" % p.get("symbol"),
                               "reason": "偏空归因下继续持多单（扛单），hold 提示",
                               "required_fix": "先平多单，或明确标记逆势 + SL/TP + 最大亏损",
                               "evidence_id": None})
                break
    return errors, force



def _precheck_coverage(decision, coverage):
    """覆盖率 <0.5（负责标的 Agent）→ (errors, force_blocked)。"""
    errors = []
    force = False
    sym = decision.get("symbol")
    owner = SYMBOL_AGENT_MAP.get(sym) if sym else None
    if owner:
        rep = next((c for c in coverage if c.get("agent") == owner), None)
        if rep:
            cov, tot = rep.get("covered", 0), rep.get("total", 0)
            if tot and (cov == 0 or cov / tot < 0.5):
                errors.append({"type": "coverage",
                               "claim": "%s 覆盖率 %s/%s" % (owner, cov, tot),
                               "reason": "负责标的核心 Agent 覆盖不足，不得给确定性结论",
                               "required_fix": "补查后重审，或降级 hold",
                               "evidence_id": None})
                force = True
    return errors, force



def _precheck_attribution(decision, ctx):
    """主因表述缺归因三键（beta_alpha/event_timing/technical_volume）→ errors。"""
    errors = []
    reasoning = decision.get("reasoning") or ""
    if any(k in reasoning for k in ("主因", "核心", "因为", "归因")):
        sig = ctx.get("signals") or {}
        has = any(sig.get(k) is not None
                  for k in ("beta_alpha", "event_timing", "technical_volume"))
        if not has:
            errors.append({"type": "missing_data", "claim": reasoning,
                           "reason": "主因表述缺 Beta/消息时点/量能（归因不完整）",
                           "required_fix": "补 typed 归因三键，或删除主因表述",
                           "evidence_id": None})
    return errors



def _precheck_unverified(draft):
    """未核实标注（typed 扫描草稿正文）：数字/日期未绑 evidence_id/as_of → unverified。"""
    errors = []
    if isinstance(draft, str) and draft.strip():
        _unverified_n = 0
        for m in re.finditer(r"\d+(?:\.\d+)?%|[0-9]{4}-[0-9]{2}-[0-9]{2}", draft):
            s, e = m.start(), m.end()
            seg = draft[max(0, s - 40): min(len(draft), e + 40)]
            if "evidence_id" not in seg and "as_of" not in seg and "evidence" not in seg:
                errors.append({"type": "unverified", "claim": seg.strip()[:80],
                               "reason": "草稿该数字/事件未绑定 evidence_id/as_of",
                               "required_fix": "补 evidence_id+as_of，或改为“未核实”标注",
                               "evidence_id": None})
                _unverified_n += 1
                if _unverified_n >= 5:
                    break
    return errors



def _precheck_macro_signals(text, ctx):
    """归因涉及 实际利率/流动性/超额 → signals 须含 typed 宏观信号。"""
    errors = []
    if any(k in text for k in ("实际利率", "流动性", "超额")):
        sig = ctx.get("signals") or {}

        def _bad(v):
            if v is None:
                return True
            return "degraded" in (v if isinstance(v, str)
                                 else json.dumps(v, ensure_ascii=False, default=str))
        missing_sig = [k for k in ("liquidity_state", "real_rate", "corr_gold_nasdaq")
                       if _bad(sig.get(k))]
        if missing_sig:
            errors.append({"type": "missing_data", "claim": text[:80],
                           "reason": "归因涉及 实际利率/流动性/超额，但 signals 缺 %s"
                                    % ",".join(missing_sig),
                           "required_fix": "补 typed 宏观信号（liquidity_state/real_rate/corr_gold_nasdaq）",
                           "evidence_id": None})
    return errors



def _precheck_sl_tp(decision, sym, check_fn):
    """SL/TP typed 校验：数值合法 + 距离现价 ≥ K×波动率（K=1.5，quant_asset_volatility）。"""
    errors = []
    for key, label in (("sl_price", "SL"), ("tp_price", "TP")):
        v = decision.get(key)
        if v is None:
            continue
        try:
            pv = float(v)
        except (TypeError, ValueError):
            errors.append({"type": "sl_tp_unverified", "claim": "%s=%s" % (key, v),
                           "reason": "SL/TP 非合法数值",
                           "required_fix": "补合法价格数值", "evidence_id": None})
            continue
        if pv <= 0:
            errors.append({"type": "sl_tp_unverified", "claim": "%s=%s" % (key, v),
                           "reason": "SL/TP 须 > 0",
                           "required_fix": "补 >0 的价格", "evidence_id": None})
            continue
        chk = check_fn(decision, sym, pv, label)
        if chk:
            errors.append(chk)
    return errors

__all__ = ['GATE_CONSISTENCY_MIN', 'GATE_CONSISTENCY_WARN', 'SYMBOL_AGENT_MAP', '_open_gates', '_gate_attribution', '_gate_contradiction', '_precheck_coverage', '_precheck_attribution', '_precheck_unverified', '_precheck_macro_signals', '_precheck_sl_tp']
