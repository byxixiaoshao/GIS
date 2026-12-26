"""模拟交易域 · 决策链（S6 拆分）。

从 monitor/agent_tree.py 迁入：_score_decision_consistency / _open_gates /
CorrectionAgent / SimTradeAgent / ReflectionAgent / _aggregate / run_sim_round
及决策链辅助（_dxy_change/_build_mermaid/MC_ASSET 等）。

子 Agent 与基类门面（agent_tree）、共享基类（_shared.agent_base）复用；
金融一致性门禁/归因/方向规则作为本域插件（typed code 硬项）。行为零改动。
"""
import concurrent.futures
import datetime
import json
import logging
import os
import re

from body.core.data_engine import tools_api as tools
import body.core.data_engine.core_engine as ce

# 交易白名单配置（api.yml trade.whitelist，缺失回退硬编码）
try:
    from body.strategy.sim_trade.trade_config import load_trade_whitelist
except ImportError:  # 兼容包内/顶层两种导入方式
    from body.strategy.sim_trade.trade_config import load_trade_whitelist

from body._shared import agent_base as _ab
from body._shared.agent_base import (
    _build_report, _eid, _event_records, _last_llm_failure,
    _LLM_COOLDOWN, SENSITIVE_IRON_RULE, MC_INTENT_KEYWORDS,
    MC_ASSET, MC_DAYS, MC_SIMULATIONS, _detect_event_type)

# 兼容：决策链统一走 agent_base._chat（可被测试 monkeypatch 命中），
# 行为与直接 import _chat 完全一致。
_chat = _ab._chat

_at = None  # 惰性（打破 decision↔agent_tree 循环导入）


def _get_at():
    """惰性获取 agent_tree（循环导入防护：agent_tree 模块级 import decision）。"""
    global _at
    if _at is None:
        from body.scheduler import agent_tree as _at_mod
        _at = _at_mod
    return _at
from body.scheduler.agent_tree import (FinanceNewsAgent, TechNewsAgent, TechInnovationAgent,
    WarNewsAgent, GoldAgent, StockFundAgent, PolicyAgent, ForexAgent,
    NarrativeAgent, MacroAgent,
    MacroCycleAgent, IndustryAgent, LiquidityAgent, VolatilityAgent,
    SupplyDemandAgent, AgricultureAgent, EventAgent, CrossAssetAgent,
    SimTradeAgent, ReflectionAgent,
    TRADING_DECISION_PROMPT, GRAPH_KEYWORD_POOL, CORRECTION_PROMPT,
    _DIRECTION_SIDE, _CORRECTION_TOOL_WHITELIST, _decision_signals,
    _correction_note, ROOT, ROUTE_RULES, THINKING_FRAMEWORK_PROMPT,
    DEBATE_BEAR_PROMPT, DEBATE_BULL_PROMPT, DEBATE_JUDGE_PROMPT,
    _review_aborted, _review_done, _review_wake, _schedule_review_retry)

# 模块加载时的原 _decision_signals（run_sim_round 判别测试 monkeypatch 场景：model patch dec 本地、
# degrades patch at 模块属性——两者对象不同，需分别命中）
_ORIG_DECISION_SIGNALS = _decision_signals

log = logging.getLogger("decision")



def _score_mc_direction(act, side, gold_like, pu):
    """mc_direction 项（50 分）：黄金类 open 与 prob_up 方向。"""
    if act == "open" and gold_like and isinstance(pu, (int, float)):
        if abs(pu - 0.5) < 0.03:
            return {"name": "mc_direction", "weight": 50, "earned": 25,
                    "verdict": "中性", "note": "prob_up≈0.5，方向信号弱"}
        elif (side == "buy" and pu > 0.5) or (side == "sell" and pu < 0.5):
            return {"name": "mc_direction", "weight": 50, "earned": 50,
                    "verdict": "一致", "note": "方向与 prob_up=%s 一致" % pu}
        else:
            return {"name": "mc_direction", "weight": 50, "earned": 0,
                    "verdict": "背离", "note": "方向与 prob_up=%s 相反" % pu}
    return {"name": "mc_direction", "weight": 50, "earned": None,
            "verdict": "跳过", "note": "非黄金类开仓或 prob_up 缺失"}


def _score_rule_alignment(act, sym_up, gold_like, rules):
    """rule_alignment 项（30 分）：rule_a 收紧不加仓风险资产、rule_b 避险时黄金方向。"""
    risk_add = act == "open" and sym_up in ("AAPL", "NVDA", "SH600519", "QQQ")
    if rules:
        if "rule_a" in rules and risk_add:
            return {"name": "rule_alignment", "weight": 30, "earned": 0,
                    "verdict": "背离", "note": "rule_a 流动性收紧却加仓风险资产"}
        elif "rule_a" in rules and act == "open" and gold_like:
            return {"name": "rule_alignment", "weight": 30, "earned": 30,
                    "verdict": "一致", "note": "rule_a 收紧，黄金避险方向合理"}
        elif "rule_b" in rules and act == "open" and gold_like:
            return {"name": "rule_alignment", "weight": 30, "earned": 30,
                    "verdict": "一致", "note": "rule_b 避险升温，黄金方向合理"}
        else:
            return {"name": "rule_alignment", "weight": 30, "earned": 15,
                    "verdict": "中性", "note": "规则触发但与本步决策无直接冲突"}
    return {"name": "rule_alignment", "weight": 30, "earned": None,
            "verdict": "跳过", "note": "无规则触发"}


def _score_liquidity_regime(act, ls):
    """liquidity_regime 项（20 分）：宽松支持开仓。"""
    if act == "open":
        if ls == "宽松":
            return {"name": "liquidity_regime", "weight": 20, "earned": 20,
                    "verdict": "一致", "note": "流动性宽松支持开仓"}
        elif ls in ("紧缩", "混沌"):
            return {"name": "liquidity_regime", "weight": 20, "earned": 5,
                    "verdict": "谨慎", "note": "流动性%s，开仓需谨慎" % ls}
        else:
            return {"name": "liquidity_regime", "weight": 20, "earned": None,
                    "verdict": "跳过", "note": "流动性状态缺失"}
    if ls in ("紧缩", "混沌"):
        return {"name": "liquidity_regime", "weight": 20, "earned": 20,
                "verdict": "一致", "note": "流动性%s，观望/平仓合理" % ls}
    return {"name": "liquidity_regime", "weight": 20, "earned": 10,
            "verdict": "中性", "note": "流动性%s" % ls}


def _score_decision_consistency(decision, sig):
    """LLM 决策 vs 模型信号一致性评分（typed code 0-100，非 LLM；缺数据项跳过不判分）。

    ① mc_direction(50)：黄金类 open 与 prob_up 方向；② rule_alignment(30)：rule_a 收紧不
    加仓风险资产、rule_b 避险时黄金方向；③ liquidity_regime(20)：宽松支持开仓。
    """
    act = (decision or {}).get("action")
    side = (decision or {}).get("side")
    symbol = str((decision or {}).get("symbol") or "")
    _mg = sig.get("mc_gold") if isinstance(sig.get("mc_gold"), dict) else {}
    pu = _mg.get("probability_up")
    sym_up = symbol.upper()
    gold_like = any(g in sym_up for g in ("GC=F", "XAUUSD", "GOLD", "SH518880"))
    items = [
        _score_mc_direction(act, side, gold_like, pu),
        _score_rule_alignment(act, sym_up, gold_like,
                              sig.get("rules_triggered") or []),
        _score_liquidity_regime(act, sig.get("liquidity_state")),
    ]
    scored = [i for i in items if i["earned"] is not None]
    total = sum(i["weight"] for i in scored)
    earned_total = sum(i["earned"] for i in scored)
    score = int(round(earned_total / total * 100)) if total else None
    return {"score": score, "max_score": 100, "items": items,
            "consistent": bool(score is not None and score >= GATE_CONSISTENCY_MIN)}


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


def _is_filled(execution):
    """判定决策是否实际成交（open/close 成功）。被拦截/持观望/审查 hold → 未成交（False）。"""
    return bool(execution and execution.get("status") == "ok"
                and execution.get("action") in ("open", "close"))


def _compute_penalty_flags(decision, review_chain, consistency, signals, results, execution=None):
    """高压轨惩罚标签（typed code，非 LLM）：仅对已实际成交后的违规计费。

    未成交/被一致性门禁拦截/审查 blocked|revise/覆盖率不足/缺 evidence_id → 返回 []（不扣罚金；
    拒单副作用：log reject + 降 credit_score + 冷却，见 _apply_reject_penalty）。

    execution: 实际执行结果（open_position/close_position 返回）。未成交 → 不扣。
    已成交后违规才计：low_consistency（低一致性已成交）、counter_trend_no_sl_tp（逆势无SL/TP已成交）、
    correction 已成交后仍违规（rare）。叠加倍率由 trade_engine.apply_cost 计算（封顶 3.0）。
    """
    if not _is_filled(execution):
        return []   # 未成交/被拦截：不得扣罚金（只记 reject + 降 credit + 冷却）
    flags = []
    # ① correction 已成交后仍违规（pass 但 verdict 残留，rare）
    for rc in (review_chain or []):
        v = rc.get("verdict")
        if v == "blocked":
            flags.append("correction_blocked")
            break
        if v == "revise":
            flags.append("correction_revise")
            break
    # ② no_evidence_id：已成交后证据缺失（rare）
    for rc in (review_chain or []):
        for e in (rc.get("errors") or []):
            if e.get("type") in ("unverified", "missing_evidence", "no_evidence_id"):
                flags.append("no_evidence_id")
                break
        else:
            continue
        break
    # ③ low_consistency：一致性评分 < 60（已成交，属"低一致性已成交"违规）
    score = (consistency or {}).get("score")
    if score is not None and score < GATE_CONSISTENCY_MIN:
        flags.append("low_consistency")
    # ④ counter_trend_no_sl_tp：逆势开仓（归因 vs 决策方向相反）且无 SL/TP（已成交）
    act = (decision or {}).get("action")
    side = (decision or {}).get("side")
    if act == "open" and side in ("buy", "sell"):
        attr = _attribution_direction(signals, results)
        dec_dir = "bullish" if side == "buy" else "bearish"
        if attr in ("bullish", "bearish") and attr != dec_dir:
            if not (decision or {}).get("sl_price") and not (decision or {}).get("tp_price"):
                flags.append("counter_trend_no_sl_tp")
    # 去重保序
    seen = set()
    out = []
    for f in flags:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def _apply_reject_penalty(account_id, decision, execution, review_chain, consistency):
    """拒单（未成交/被拦截）副作用：降 credit_score + 触发冷却（禁开）。**不扣余额**。

    适用：审查 blocked|revise、一致性门禁拦截、覆盖率不足（hold）、缺 evidence_id、其他 blocked（未成交）。
    返回 reject 明细（供 log_event）或 None（无需记录）。
    """
    from body.strategy.sim_trade import trade_engine as te
    reason = None
    if review_chain:
        for rc in (review_chain or []):
            if rc.get("verdict") in ("blocked", "revise"):
                reason = "correction_" + rc.get("verdict")
                break
    if not reason and execution and execution.get("status") == "blocked":
        reason = execution.get("reason") or "blocked"
    if not reason and execution and execution.get("status") == "ok" and execution.get("action") == "hold":
        reason = execution.get("note") or "hold"
    if not reason:
        return None
    # 降 credit（-5/次，下限0）+ 冷却（30min 禁开）；不扣余额
    credit_after = te.demote_credit(account_id, 5, reason)
    cooldown_until = te.set_cooldown(account_id, 1800, reason)
    return {"action": "reject_penalty", "reason": reason,
            "credit_after": credit_after, "cooldown_until": cooldown_until,
            "note": "未成交/被拦截：不扣余额，降 credit + 冷却（禁开）"}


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


def _review_missing_context(degraded, missing):
    """核心上下文缺失 → blocked（fail-closed，不伪造）。"""
    return {"verdict": "blocked", "severity": "critical",
            "reason": "missing_context", "degraded": degraded,
            "errors": [{"type": "missing_context",
                        "claim": "缺少核心审查上下文：" + ",".join(missing),
                        "reason": "核心上下文缺失，无法完整审查",
                        "required_fix": "传 draft_report 与 decision（及 sub_agent_reports/evidence_index）",
                        "evidence_id": None}],
            "missing_queries": [], "consistency_gate": None,
            "coverage_summary": [],
            "final_instruction": "核心上下文缺失，禁止放行（fail-closed）"}


def _review_llm_unavailable(force, degraded, pre_errors, gate, coverage):
    """LLM 不可用：typed 硬项命中 → blocked；否则审查不可用 → hold（≠ 否决）。"""
    if force:
        # typed 硬项（覆盖/归因/矛盾）优先：结论确有问题 → blocked（非“审查不可用”）
        return {"verdict": "blocked", "severity": "high",
                "reason": "typed_hard_item", "degraded": degraded,
                "errors": pre_errors + [{"type": "missing_data",
                                         "claim": "审核模型不可用，但存在 typed 硬项",
                                         "reason": "LLM 不可用且 typed 硬项命中（覆盖/归因/矛盾）",
                                         "required_fix": "补 typed 硬项或重审",
                                         "evidence_id": None}],
                "missing_queries": [], "consistency_gate": gate,
                "coverage_summary": coverage,
                "final_instruction": "typed 硬项命中且 LLM 不可用，禁止交易"}
    # 审查不可用 ≠ 否决；只为可恢复的限流/后端故障提供独立于修订轮数的延迟重试提示。
    failure = _ab._last_llm_failure() or {}
    retryable = failure.get("kind") in ("rate_limit", "backend_unavailable", "circuit_open")
    retry_after = (max(_LLM_COOLDOWN, float(failure.get("retry_after_sec") or 0))
                   if retryable else None)
    return {"verdict": "hold", "severity": "critical",
            "reason": "llm_unavailable", "retryable": retryable,
            "retry_after_sec": retry_after, "degraded": degraded,
            "errors": pre_errors + [{"type": "missing_data",
                                     "claim": "审核模型不可用（超时/限流重试耗尽）",
                                     "reason": "api.yml llm.model 取不到或重试耗尽（审查不可用 ≠ 否决）",
                                     "required_fix": "服务端稍后重审，或人工复核",
                                     "evidence_id": None}],
            "missing_queries": [], "consistency_gate": gate,
            "coverage_summary": coverage,
            "final_instruction": "审查不可用：降级 hold（llm_unavailable），不装作结论有问题"}


def _review_invalid_json(degraded, pre_errors, gate, coverage):
    """审核输出解析失败 → blocked（fail-closed，不伪造）。"""
    return {"verdict": "blocked", "severity": "high",
            "reason": "invalid_json", "degraded": degraded,
            "errors": pre_errors + [{"type": "logic", "claim": "审核输出解析失败",
                                     "reason": "CorrectionAgent 未输出合法 JSON",
                                     "required_fix": "重审或人工复核",
                                     "evidence_id": None}],
            "missing_queries": [], "consistency_gate": gate,
            "coverage_summary": coverage,
            "final_instruction": "审核输出非法，禁止放行草稿（fail-closed）"}


class CorrectionAgent:
    """修正/审计 Agent（红队，独立审计官）：对主 Agent 草稿做独立复核。

    权限：可只读调用子 Agent/查询工具补查（_CORRECTION_TOOL_WHITELIST）；
    禁止下单、禁止改 trade_engine、禁止替主 Agent 重写整篇报告。
    输出 verdict=pass|revise|blocked + errors/missing_queries/consistency_gate/coverage_summary。
    model_role=decision（强模型，禁止 flash-lite）；LLM 不可用/输出非法 → verdict=blocked（fail-closed）。
    """

    name = "CorrectionAgent"
    role = "独立审计官"

    def review(self, ctx):
        """ctx 含：draft / evidence / sub_reports / decision / signals / positions /
        account / as_of / market_closed / instruction / allow_empty_context。
        返回 verdict 结构（严格 JSON）。"""
        # typed fail-closed：核心上下文缺失 → blocked（Q2）；增强缺失 → degraded（仍可审）
        draft = ctx.get("draft") or ""
        decision = ctx.get("decision") or {}
        degraded = [k for k in ("sub_reports", "evidence", "positions", "account")
                    if not ctx.get(k)]
        missing = []
        if not (draft if isinstance(draft, str) else str(draft)).strip() and not decision:
            missing = ["draft", "decision"]
        elif not (ctx.get("sub_reports") or []) and not (ctx.get("evidence") or []):
            if not ctx.get("allow_empty_context"):
                missing = ["sub_reports", "evidence"]
        if missing:
            return _review_missing_context(degraded, missing)
        coverage = self._coverage_summary(ctx.get("sub_reports") or [])
        pre_errors, force = self._precheck(ctx, coverage)
        gate, gate_errors, gate_force = self._gate(ctx)
        pre_errors = pre_errors + gate_errors
        force = force or gate_force
        payload = self._payload(ctx, coverage, pre_errors, gate)
        # 审查是深度推理任务：max_tokens 要给足（推理模型先耗 reasoning_tokens，额度不够会
        # content=None/finish=length），单次超时 180s；审查在后台线程跑，不阻塞调用方。
        text = _ab._chat(CORRECTION_PROMPT % payload,
                     "请严格按【输出格式】输出你的 JSON 判定（只输出 JSON，不要其他文字）。",
                     max_tokens=9000, timeout=180)
        if not text:
            return _review_llm_unavailable(force, degraded, pre_errors, gate, coverage)
        try:
            parsed = self._parse_verdict(text)
        except Exception:
            parsed = None
        if not parsed:
            return _review_invalid_json(degraded, pre_errors, gate, coverage)
        parsed["coverage_summary"] = coverage
        parsed["errors"] = self._merge_errors(parsed.get("errors") or [], pre_errors)
        if not parsed.get("consistency_gate"):
            parsed["consistency_gate"] = gate
        if degraded:
            parsed["degraded"] = degraded
        # typed 硬项（覆盖/归因/矛盾）不可被 LLM 放行 → 强制 blocked
        if force:
            parsed["verdict"] = "blocked"
            parsed.setdefault("severity", "high")
            parsed["final_instruction"] = "typed 硬项拦截（覆盖/归因/矛盾），禁止交易"
        return parsed

    @staticmethod
    def _coverage_summary(sub_reports):
        """typed code：子 Agent 覆盖率汇总（非 LLM）。"""
        out = []
        for r in sub_reports or []:
            rep = r.get("report") or {}
            out.append({"agent": r.get("agent"), "covered": rep.get("covered", 0),
                        "total": rep.get("total", 0), "blocked": rep.get("blocked", [])})
        return out

    def _precheck(self, ctx, coverage):
        """typed 硬项预检：覆盖率 <0.5（负责标的 Agent）、主因缺归因三键、
        未核实数字（unverified）、宏观归因缺 signals、SL/TP 距离校验。

        返回 (errors, force_blocked)。force_blocked=True 时 LLM 不得放行。"""
        decision = ctx.get("decision") or {}
        sym = decision.get("symbol")
        draft = ctx.get("draft") or ""
        reasoning = decision.get("reasoning") or ""
        errors, force = _precheck_coverage(decision, coverage)
        errors = errors + _precheck_attribution(decision, ctx)
        errors = errors + _precheck_unverified(draft)
        text = reasoning + " " + (draft if isinstance(draft, str) else str(draft))
        errors = errors + _precheck_macro_signals(text, ctx)
        errors = errors + _precheck_sl_tp(decision, sym, self._check_sl_tp_distance)
        return errors, force

    @staticmethod
    def _check_sl_tp_distance(decision, sym, pv, label, k=1.5):
        """SL/TP 距离校验：|pv - price|/price >= K×vol（vol 来自 quant_asset_volatility，typed）。

        行情/波动率取不到 → None（跳过，不误报）。"""
        if not sym:
            return None
        try:
            res = json.loads(tools.quant_asset_volatility(sym, window=120))
            if res.get("status") != "ok" or res.get("volatility") is None:
                return None
            vol = float(res["volatility"])
            closes = tools._asset_hist_closes(sym, 5)
            price = float(closes[-1])
            if price <= 0 or vol <= 0:
                return None
            dist = abs(pv - price) / price
            if dist < k * vol:
                return {"type": "sl_tp_unverified",
                        "claim": "%s=%s 距现价 %.4f" % (label, pv, dist),
                        "reason": "SL/TP 距离低于波动率量级（<%s×vol=%.4f），非 typed 计算"
                                 % (k, k * vol),
                        "required_fix": "SL/TP 须 ≥ %s×波动率，或给出 typed 计算依据" % k,
                        "evidence_id": None}
            return None
        except Exception:
            return None

    @staticmethod
    def _gate(ctx):
        """typed code 一致性门：action/direction 归一化 + 归因方向 typed 提取 + 矛盾拦截。

        返回 (gate, errors, force)。side 由 direction 派生（LLM 填错 → side_mismatch 并归一化）；
        归因方向由子 Agent report.direction 优先，否则 MC 上涨概率 typed 派生；矛盾 typed 拦截。
        """
        d = ctx.get("decision") or {}
        errors = []
        act = d.get("action")
        side = d.get("side")
        direction = d.get("direction")
        if direction in _DIRECTION_SIDE:
            derived = _DIRECTION_SIDE[direction]
            if side and side != derived:
                errors.append({"type": "side_mismatch",
                               "claim": "LLM 填 side=%s 与 direction=%s 冲突" % (side, direction),
                               "reason": "side 与 direction 派生不一致",
                               "required_fix": "按 direction 派生 side 或改 direction",
                               "evidence_id": None})
            d["side"] = derived      # typed code 归一化，禁止 LLM 错误 side 进决策
            action_direction = direction
        else:
            if act == "open":
                action_direction = ("open_long" if side == "buy"
                                    else ("open_short" if side == "sell" else "open"))
            elif act == "close":
                action_direction = "close"
            elif act == "hold":
                action_direction = "hold"
            else:
                action_direction = None
        attribution = _gate_attribution(ctx)
        contra_errors, force = _gate_contradiction(attribution, action_direction, ctx)
        errors = errors + contra_errors
        return {"attribution_direction": attribution,
                "action_direction": action_direction,
                "consistent": not force,
                "note": "action/attribution 方向均由 typed code 派生；LLM 只判定一致性"}, errors, force

    @staticmethod
    def _merge_errors(llm_errors, typed_errors):
        """合并 LLM 与 typed 预检 errors（去重，typed 在前）。"""
        seen = set()
        out = []
        for e in typed_errors + llm_errors:
            key = (e.get("type"), e.get("claim"))
            if key not in seen:
                seen.add(key)
                out.append(e)
        return out

    @staticmethod
    def _parse_verdict(text):
        """解析审查 JSON：取 {...} 片段且 verdict∈(pass/revise/blocked)，非法抛 ValueError。"""
        s, e = text.find("{"), text.rfind("}")
        if s == -1 or e <= s:
            raise ValueError("no json")
        d = json.loads(text[s:e + 1])
        if d.get("verdict") not in ("pass", "revise", "blocked"):
            raise ValueError("bad verdict")
        return d

    @staticmethod
    def _payload(ctx, coverage, pre_errors, gate):
        """构造审查材料（草稿 + 证据 + 子 Agent 军报 + 决策 + 持仓 + as_of/market_closed）。"""
        draft = ctx.get("draft") or ""
        ev = ctx.get("evidence") or []
        def _ev_value(e):
            """证据值转字符串（dict 转 JSON，截 1200 字符）。"""
            v = e.get("value")
            if isinstance(v, dict):
                return json.dumps(v, ensure_ascii=False, default=str)[:1200]
            return str(v)[:1200]
        def _ev_line(e):
            """证据格式化一行（事件/数值两型）。"""
            if e.get("event"):
                return "- %s [事件/%s] %s | source=%s | time=%s | url=%s | status=%s" % (
                    e.get("evidence_id"), e.get("agent"), e.get("title", ""),
                    e.get("source") or "缺失", e.get("time") or "缺失",
                    e.get("url") or "", e.get("status") or "ok")
            return "- %s [%s/%s] status=%s value=%s as_of=%s" % (
                e.get("evidence_id"), e.get("agent"), e.get("tool") or "",
                e.get("status"), _ev_value(e), e.get("as_of") or "")
        ev_idx = "\n".join(_ev_line(e) for e in ev[:80])
        subs = "\n".join("- %s: 军报 %s" % (r.get("agent"), json.dumps(r.get("report") or {},
                                                                          ensure_ascii=False))
                          for r in (ctx.get("sub_reports") or []))
        d = ctx.get("decision") or {}
        pos = ctx.get("positions") or {}
        acc = ctx.get("account") or {}
        mkt = ctx.get("market_closed")
        as_of = ctx.get("as_of") or ""
        return json.dumps({
            "instruction": ctx.get("instruction") or "",
            "draft_report": (draft if isinstance(draft, str) else json.dumps(draft, ensure_ascii=False, default=str))[:4000],
            "decision": d, "signals": ctx.get("signals") or {},
            "positions": pos, "account": acc, "as_of": as_of, "market_closed": mkt,
            "evidence_index": ev_idx, "sub_agent_reports": subs,
            "precheck_errors": pre_errors, "consistency_gate": gate},
            ensure_ascii=False, default=str)

    def run_missing_queries(self, missing_queries):
        """按 missing_queries 做只读工具补查（typed code，白名单内；Agent 类仅记录不执行）。

        返回 [{tool, status, result|reason}]；补查结果需带 as_of（由 tools 返回）。"""
        out = []
        for q in missing_queries or []:
            if not isinstance(q, dict):
                out.append({"tool": str(q)[:120], "status": "blocked",
                            "reason": "补查必须使用 {tool, asset, ...} 对象结构"})
                continue
            tool = q.get("tool")
            spec = _CORRECTION_TOOL_WHITELIST.get(tool)
            if not spec:
                out.append({"tool": str(tool)[:120], "status": "blocked",
                            "reason": "非只读白名单或未知工具（禁止越权补查）"})
                continue
            required, allowed_kw = spec
            absent = [name for name in required if q.get(name) is None]
            if absent:
                out.append({"tool": tool, "status": "blocked",
                            "reason": "缺必需参数：" + ",".join(absent)})
                continue
            try:
                args = [q[a] for a in required]
                kw = {k: q[k] for k in allowed_kw if q.get(k) is not None}
                fn = getattr(tools, tool)
                res = fn(*args, **kw)
                value = json.loads(res) if isinstance(res, str) else res
                failed = isinstance(value, dict) and value.get("status") == "blocked"
                out.append({"tool": tool, "status": "blocked" if failed else "ok",
                            "result": value,
                            "reason": value.get("reason") if failed else None,
                            # ② 补查可追溯：as_of 取工具返回（as_of/date/timestamp/last_date）；
                            # 无则回退当前取数时间（查询即本次执行，非伪造），保证每条补查带 as_of。
                            "as_of": (_extract_as_of(value)
                                      or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))})
            except Exception as e:
                out.append({"tool": tool, "status": "blocked",
                            "reason": "%s" % type(e).__name__})
        return out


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


def _extract_graph_keywords(texts):
    """typed code：从指令/情报/账户上下文提取图谱检索关键词（确定性，非 LLM，不猜）。"""
    joined = " ".join(str(t) for t in texts if t).lower()
    return [k for k in GRAPH_KEYWORD_POOL if k in joined]


def _format_graph_lesson(graphs):
    """把检索到的经验图谱解析为可读教训文本（§3.2 格式）。无命中 → 占位，不编造。"""
    if not graphs:
        return "（无历史图谱命中）"
    lines = []
    for g in graphs[:10]:
        try:
            d = json.loads(g.get("graph_json") or "{}")
        except Exception:
            continue
        lesson = d.get("core_lesson") or ""
        if not lesson:
            continue
        line = "系统检测到历史相似教训：%s" % lesson
        if not lesson.endswith(("。", "！", "？", ".", "!")):
            line += "。"
        chain = d.get("transmission_chain") or []
        if chain:
            chain_txt = " → ".join("%s（%s）%s" % (c.get("node"), c.get("relation"), c.get("target"))
                                     for c in chain)
            line += "。因果链：%s" % chain_txt
        if d.get("trigger_event"):
            line += "。触发事件：%s" % d.get("trigger_event")
        if d.get("is_hard_rule"):
            line += "。强约束：必须遵守，禁止逆该教训开仓。"
        lines.append(line)
    return "\n".join(lines) if lines else "（无历史图谱命中）"


# 可交易标的白名单（全市场：黄金/大宗/外汇/股票/ETF；价格均走既有工具，fail-closed）
# 统一由 api.yml trade.whitelist.symbols 驱动，缺失回退硬编码（trade_config）
TRADEABLE_SYMBOLS = load_trade_whitelist()["symbols"]

# 模拟盘指令为空时的默认监控上下文（让子 Agent 有明确查询目标，避免 keyword/assets 空 → 覆盖率不足）
DEFAULT_SIM_CTX = ("全球金融市场宏观监控（模拟盘决策）：原油 CL=F、布伦特 BZ=F、黄金 GC=F、"
                   "伦敦金 XAUUSD=X、美元指数、美股英伟达 NVDA、苹果 AAPL、"
                   "A股沪深300 510300、中证500 510500、黄金ETF 518880、"
                   "全球流动性、美联储政策、地缘风险、就业与通胀")

# 标的 → 负责子 Agent（Q3 用户确认映射）：覆盖门槛据此找负责 Agent 的军报。
# 统一由 api.yml trade.whitelist.agents 驱动，缺失回退硬编码（trade_config）
SYMBOL_AGENT_MAP = load_trade_whitelist()["agents"]


ALL_AGENTS = {
    "FinanceNewsAgent": FinanceNewsAgent,
    "TechNewsAgent": TechNewsAgent,
    "TechInnovationAgent": TechInnovationAgent,
    "WarNewsAgent": WarNewsAgent,
    "GoldAgent": GoldAgent,
    "StockFundAgent": StockFundAgent,
    "PolicyAgent": PolicyAgent,
    "ForexAgent": ForexAgent,
    "NarrativeAgent": NarrativeAgent,
    # 宏观因子层（SKILL.md §1，净增 6 个）
    "MacroAgent": MacroAgent,
    "IndustryAgent": IndustryAgent,
    "LiquidityAgent": LiquidityAgent,
    "VolatilityAgent": VolatilityAgent,
    "SupplyDemandAgent": SupplyDemandAgent,
    "AgricultureAgent": AgricultureAgent,
    "EventAgent": EventAgent,
    "CrossAssetAgent": CrossAssetAgent,
    "SimTradeAgent": SimTradeAgent,
    "MacroCycleAgent": MacroCycleAgent,
    "ReflectionAgent": ReflectionAgent,
}


# 首席汇总时附加的大宗商品 + 地缘风险推演要求
GEOPOLITICAL_MACRO_PROMPT = (
    "请结合大宗商品（原油、铜）价格走势，以及输入的地缘风险指数"
    "（如果指数>70，说明避险情绪极强），综合推演对黄金和股市的影响。"
)

# 宏观传导推演矩阵（全球视角铁律）：汇总结论必须体现汇率—政策—股市的跨国联动。
# 文案保持中性金融术语（不出现会被内容安全拦截的硬词），可安全进入系统提示。
TRANSMISSION_MATRIX_RULE = (
    "宏观传导推演矩阵（全球视角铁律，结论必须体现）：\n"
    "- 美元走强 → 非美货币贬值（如人民币、日元）→ 外资流出A股/港股 → 压制黄金。\n"
    "- 日元/欧元贬值 → 可能引发竞争性贬值或避险情绪升温 → 资金流向美股或黄金。\n"
    "- 最终结论必须结合「汇率异动 + 多国政策（美联储/欧洲央行/日本央行/中国）+ "
    "多国股市表现」，给出全球视角的综合判断，而非单市场孤立结论。"
)

# 要求最终报告包含 Mermaid 图表的指令（送 LLM；即使 LLM 不出图，下游会确定性兜底补图）
MERMAID_OUTPUT_RULE = (
    "报告末尾必须附一个标准 Mermaid Markdown 代码块（以 ```mermaid 开头、``` 结尾）："
    "可用 graph TD 画「宏观事件 → 资产价格传导」的逻辑流程图，"
    "或用 timeline 画「未来关键宏观数据日程表」。图表内容需与你的结论一致。"
)

# 最终报告四板块结构（§3.1）：固定顺序；_aggregate 与 _write_report_md 共用。
# 每项为 (板块标题, [归属的子 Agent 名])。
REPORT_SECTORS = [
    ("宏观与政策", ["PolicyAgent", "FinanceNewsAgent",
                     "MacroAgent", "IndustryAgent", "EventAgent", "MacroCycleAgent"]),
    ("地缘与汇率", ["WarNewsAgent", "ForexAgent",
                     "LiquidityAgent"]),
    ("科技与产业", ["TechNewsAgent", "TechInnovationAgent"]),
    ("大类资产推演（黄金·股市）", ["GoldAgent", "StockFundAgent", "NarrativeAgent",
                                      "VolatilityAgent", "SupplyDemandAgent",
                                      "CrossAssetAgent"]),
    ("农业与食品", ["AgricultureAgent"]),
]

# 科技「吸血效应」交叉呼应铁律（§3.2）：科技突破→风险偏好迁移→黄金/科技股跷跷板。
# 文案保持中性金融术语（可安全进入系统提示，不触发内容安全）。
TECH_SIPHON_RULE = (
    "科技「吸血效应」交叉推演铁律（「科技与产业」与「大类资产推演」两板块必须交叉呼应）：\n"
    "- 当科技产业出现重大突破（如 AI 算力跃升、半导体景气上行）时，必须重点评估其对"
    "资本的「吸血效应」——风险偏好迁移导致资金从避险资产（黄金）抽离、流向风险资产"
    "（科技股，含 A股科技板块），即「科技股↑ / 黄金↓」的跷跷板效应。\n"
    "- 必须对黄金与科技股/A股的方向给出明确结论（谁承压、谁受益），不得含糊。"
)

# 跨资产传导规则（§2 关系型监控）：确定性编排强制注入；CrossAssetAgent 用确定性计算判定触发。
# 文案保持中性金融术语，可安全进入系统提示（不触发内容安全）。
CROSS_ASSET_RULES = (
    "跨资产传导铁律（必须交叉分析「全球流动性代理」与「事件流动性代理」）：\n"
    "- 规则 A（流动性 vs 风险资产）：若全球流动性代理显示收紧（美元指数↑、美债10Y收益率↑），"
    "则风险资产（股市/基金）承压，黄金受实际利率压制。\n"
    "- 规则 B（地缘/事件 vs 避险资产）：若事件流动性代理飙升（VIX↑、冲突新闻剧增），"
    "资金会从股市抽离、涌入黄金（避险）。\n"
    "- 规则 C（背离警告）：若美元指数暴涨、但黄金和美股同时在涨，这是极度异常信号"
    "（市场或交易非理性狂热/严重通胀），必须在报告中发出【红色警告】。\n"
    "- 与科技吸血效应（TECH_SIPHON_RULE）并存不冲突：规则 C 关注「美元+黄金+美股同涨」的"
    "极端背离，吸血效应关注「科技→黄金」跷跷板，二者互补。\n"
)

# 概率推演（Monte Carlo）：Agents propose（event_shock 假设），typed code computes。
# 指令命中这些关键词时，确定性编排走 MC 链路（取价 → 自身日波动率 → 概率区间 → 研报段）。
# _EVENT_TYPE_KW/_detect_event_type 已上收 _shared/agent_base（S7，供 policy 域共用）。


def _dxy_change():
    """取美元指数当日涨跌幅（用于生成传导图的动态方向）。取不到返回 0.0。"""
    try:
        d = json.loads(tools.get_forex_data())
        for p in d.get("pairs", []):
            if p["symbol"] == "DX-Y.NYB":
                return p.get("change_pct") or 0.0
    except Exception as e:
        log.warning("传导图取美元指数失败: %s", e)
    return 0.0


def _build_mermaid(macro_context=None):
    """生成「宏观事件→资产价格传导」的 Mermaid graph TD（确定性兜底）。

    即使 LLM 未输出图表，也能保证最终报告必含一个标准 Mermaid 代码块。
    美元方向由实时 DXY 涨跌幅驱动，标签均为中性金融术语。
    """
    dxy = _dxy_change()
    dd = "走强" if dxy >= 0 else "走弱"
    dxy_s = "%+.2f" % dxy
    lines = [
        "```mermaid",
        "graph TD",
        '    EV["全球宏观事件：多国央行政策 / 通胀与就业数据 / 地缘风险"]',
        '    EV --> USD["美元指数' + dd + '（DXY ' + dxy_s + '%）"]',
        '    USD -->|"非美货币承压"| CNY["人民币 / 日元 贬值"]',
        '    USD -->|"利差与避险"| FLOW["外资流向美元资产"]',
        '    FLOW --> EQ["压制 A股 / 港股（外资流出）"]',
        '    FLOW --> AU["压制黄金（美元计价）"]',
        '    USD -->|"日元/欧元贬值"| COMP["竞争性贬值 / 避险情绪升温"]',
        '    COMP --> USEQ["资金流向美股"]',
        '    COMP --> SAFE["或流向黄金避险"]',
        '    EQ -.-> AU',
        "```",
    ]
    return "\n".join(lines)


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


# ---------- 提交前纪律硬校验（2026-12-24 用户确认，六类） ----------
# 数据频率 TTL：日频=7 天；周期/宏观月季频=30~90 天（陈旧数据仅在当确定性主因且未标 lagged/reference 时拦）
# 一致性硬门禁阈值（typed 门禁，非日志评分）：<60 拦截 open；60-79 warning 放行；>=80 放行
GATE_CONSISTENCY_MIN = 60
GATE_CONSISTENCY_WARN = 80

_STALE_TTL_MAP = {
    "real_rate": 7, "corr_gold_nasdaq": 7, "mc_gold": 7, "commodity_factors": 7,
    "beta_alpha": 7, "technical_volume": 7, "event_timing": 7, "liquidity_state": 7,
    "cycle_phase": 90, "macro_calendar": 30, "employment": 30,
}
# 历史教训主因表述：主因词 + 0~24 字内 + 教训类词（仅当主因相邻且无佐证才拦，普通背景措辞不触发）
_HISTORY_LESSON_RE = re.compile(
    r"(主因|因为|依据|由于|基于|归因于|理由是).{0,24}(教训|经验|之前就这样|历史教训|上次这样|此前发生过)")
# 滞后/参考标注：有这些词视为已标背景（不作为确定性主因），不拦
_LAGGED_MARKER_RE = re.compile(r"lagged|滞后|参考|背景|佐证|不作为主因|secondary|仅作参考", re.I)
# 边际变化表述（用户第 4 点：delta/prev/consensus 之一；放宽到自然边际表述防误杀）
_MARGIN_RE = re.compile(
    r"delta|prev|prior|consensus|预期差|前值|边际|较前|环比|变化幅度|vs\.?\s*前|与上期", re.I)
# 术语语义明确错误映射白名单（不做纯正则 hard-block；仅明确矛盾/混用才拦）
_KNOWN_TERM_ERROR_RE = [
    ("方向矛盾", re.compile(
        r"(看多|做多).{0,12}(但|却|不过|然而).{0,12}(看空|做空)|"
        r"(看空|做空).{0,12}(但|却|不过|然而).{0,12}(看多|做多)")),
    ("买卖混用", re.compile(r"(买入|开多).{0,10}同时.{0,10}(卖出|开空)|(卖出|开空).{0,10}同时.{0,10}(买入|开多)")),
]


def _extract_as_of(v):
    """从 signals 字段提取 as_of（dict 的 as_of/date/timestamp/last_date，或嵌套）。"""
    if isinstance(v, dict):
        for k in ("as_of", "asof", "date", "timestamp", "last_date", "as_of_date"):
            if v.get(k):
                return v[k]
        for sub in v.values():
            r = _extract_as_of(sub)
            if r:
                return r
    return None


def _as_of_age_days(as_of):
    """as_of 距今天数；解析失败返回 None（fail-open 不误杀）。"""
    try:
        if isinstance(as_of, (int, float)):
            dt = datetime.datetime.fromtimestamp(as_of)
        else:
            txt = str(as_of)
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
                try:
                    dt = datetime.datetime.strptime(txt[:len(fmt)], fmt)
                    break
                except ValueError:
                    continue
            else:
                dt = datetime.datetime.strptime(txt[:10], "%Y-%m-%d")
        return (datetime.datetime.now() - dt).days
    except Exception:
        return None


def _is_primary_factor(reasoning, field):
    """字段名出现在主因位置（主因词 0~30 字内）——被当确定性主因。"""
    return bool(re.search(r"(主因|因为|依据|由于|基于|归因于|理由).{0,30}%s" % re.escape(field),
                          reasoning, re.I))


def _has_margin_change(reasoning, signals, decision):
    """交易决策 reasoning/signals 是否含边际变化（delta/prev/consensus/预期差/前值/边际/环比）。"""
    if _MARGIN_RE.search(reasoning or ""):
        return True
    for v in signals.values():
        if isinstance(v, dict) and any(k in v for k in ("delta", "prev", "prior", "consensus", "previous")):
            return True
    return False


def _known_term_error(reasoning):
    """术语语义明确错误（仅白名单；其余交审查）。"""
    for term, pat in _KNOWN_TERM_ERROR_RE:
        if pat.search(reasoning or ""):
            return term
    return None


def _enforce_decision_discipline(decision, signals, account_id=None):
    """提交前 typed 硬校验（决策 LLM 输出 reasoning 后、CorrectionAgent 审查前）。

    六类纪律（2026-12-24 用户确认，防误杀优先）：
    1. 历史教训类：仅当「教训/经验/之前就这样」被作为决策主因（主因词相邻）且无 memory_refs/evidence_id → hard-block。
    2. 陈旧数据：按数据频率 TTL（日频 7 天；周期/宏观月季频 30~90 天）；仅当被当确定性主因且未标 lagged/reference → 拦。
    3. 术语语义：不做纯正则 hard-block；仅明确错误映射白名单（方向矛盾/买卖混用）拦，其余交审查。
    4. 无边际变化：交易决策（open/close）reasoning/signals 必须含 delta/prev/consensus 之一，否则 block；非交易问答不拦。
    5. hard-block 不扣余额、不滚债（只记 reject/hard_block_* + required_fix），补数据后可重跑。
    返回 (decision, blocks[])；blocks 非空时 decision[action] 强制 hold + reasoning 追加【纪律拦截】。
    """
    blocks = []
    reasoning = decision.get("reasoning") or ""
    action = decision.get("action")
    # 4) 无边际变化（仅交易决策 open/close；非交易问答不拦）
    if action in ("open", "close") and not _has_margin_change(reasoning, signals, decision):
        blocks.append({"type": "hard_block_no_margin_change",
                       "required_fix": "交易决策 reasoning/signals 必须含 delta/prev/consensus 之一（边际变化），补齐后重跑"})
    # 1) 历史教训类（主因表述且无 memory_refs/evidence_id；普通背景措辞不触发）
    if (_HISTORY_LESSON_RE.search(reasoning)
            and not (decision.get("memory_refs")
                     or re.search(r"evidence_id\s*[:=]", reasoning or ""))):
        blocks.append({"type": "hard_block_historical_memory",
                       "required_fix": "历史教训被当主因但无 memory_refs/evidence_id 佐证，禁止引用；补证据或改为背景"})
    # 2) 陈旧数据（TTL 分频；仅当被当确定性主因且未标 lagged/reference；无 as_of 不误杀）
    for field, ttl in _STALE_TTL_MAP.items():
        sig = signals.get(field)
        as_of = _extract_as_of(sig)
        if not as_of:
            continue
        age = _as_of_age_days(as_of)
        if age is not None and age > ttl:
            if _is_primary_factor(reasoning, field) and not _LAGGED_MARKER_RE.search(reasoning):
                blocks.append({"type": "hard_block_stale_data", "field": field,
                               "as_of": str(as_of)[:20], "ttl_days": ttl, "age_days": age,
                               "required_fix": "%s as_of=%s 已 %d 天（TTL %d 天）且被当确定性主因未标 lagged/reference；补数据或标背景"
                                               % (field, str(as_of)[:10], age, ttl)})
    # 3) 术语语义（仅明确错误映射白名单；其余交审查）
    term = _known_term_error(reasoning)
    if term:
        blocks.append({"type": "hard_block_term_semantics", "term": term,
                       "required_fix": "术语语义明确错误：%s，修正方向表述" % term})
    # 5) 落地：强制 hold + reasoning 追加【纪律拦截】（不扣余额、不滚债）
    if blocks:
        decision = dict(decision)
        decision["action"] = "hold"
        decision["discipline_blocks"] = [b["type"] for b in blocks]
        decision["reasoning"] = (reasoning.rstrip()
                                 + "\n【纪律拦截（typed hard-block）】"
                                 + "; ".join(b["type"] for b in blocks)
                                 + "。required_fix："
                                 + "; ".join(b.get("required_fix", "") for b in blocks)).strip()
    return decision, blocks

# ---------- 模拟盘主流程（2026-12-24：移除 ChiefAgent，确定性 Python 编排） ----------
def _sim_route(instruction):
    """模拟盘确定性子 Agent 集合（不经 LLM 路由）：行情/新闻/政策/地缘/宏观/汇率等 + SimTradeAgent。

    新流程（确定性 Python 编排，不经过 ChiefAgent）：子 Agent 并行取证 + 账户只读快照
    → 组装结构化情报与持仓上下文 → 生成拟交易决策 → CorrectionAgent 审查 → trade_engine 执行。
    """
    names = ["SimTradeAgent", "GoldAgent", "FinanceNewsAgent", "PolicyAgent", "WarNewsAgent",
             "MacroAgent", "ForexAgent", "StockFundAgent",
             "CrossAssetAgent", "VolatilityAgent", "LiquidityAgent"]
    return [ALL_AGENTS[n]() for n in names if n in ALL_AGENTS]


def _evidence_index(evidence):
    """把证据总线记录压成短索引（evidence_id + 摘要/计算值），供 LLM 引用。"""
    if not evidence:
        return ""
    rows = []
    for ev in evidence[:80]:  # 保留逐事件来源/时间，同时限制 prompt 体积
        if ev.get("tool"):
            val = ev.get("value")
            if isinstance(val, dict) and "float" in val:
                val = val["float"]
            rows.append("- %s [%s/%s] status=%s value=%s" % (
                ev["evidence_id"], ev.get("agent"), ev["tool"],
                ev.get("status"), val))
        elif ev.get("event"):
            title = ce.sanitize_news(ev.get("title", ""))[:160]
            rows.append("- %s [事件/%s] %s | source=%s | time=%s | url=%s" % (
                ev["evidence_id"], ev.get("agent"), title,
                ce.sanitize_news(ev.get("source", ""))[:80],
                ev.get("time") or "未知", ev.get("url") or ""))
        else:
            s = ce.sanitize_news(ev.get("summary", ""))[:100]
            rows.append("- %s [%s] %s" % (ev["evidence_id"],
                                           ev.get("agent"), s))
    return "\n".join(rows)

def _parse_trade_decision(raw):
    """从 LLM 输出解析交易决策 JSON；失败/不可用 → hold（不交易，绝不瞎猜）。"""
    if not raw:
        return {"action": "hold", "reasoning": "LLM 不可用，确定性降级为观望"}
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {"action": "hold", "reasoning": "无法解析决策，保守观望"}
    try:
        d = json.loads(m.group(0))
    except Exception:
        return {"action": "hold", "reasoning": "决策 JSON 解析失败，保守观望"}
    act = str(d.get("action", "hold")).lower()
    if act not in ("open", "close", "hold"):
        act = "hold"
    direction = d.get("direction")
    if direction not in _DIRECTION_SIDE:
        # 兜底：无 direction 时按 action+side 派生（typed code，禁止 LLM 错 side 进决策）
        if act == "open":
            direction = ("open_long" if d.get("side") == "buy"
                         else ("open_short" if d.get("side") == "sell" else None))
        elif act == "close":
            direction = ("close_long" if d.get("side") == "sell"
                         else ("close_short" if d.get("side") == "buy" else None))
        else:
            direction = None
    return {"action": act, "symbol": d.get("symbol"), "direction": direction,
            "side": d.get("side"), "qty": d.get("qty"),
            "reasoning": d.get("reasoning", "")}

def _results_digest(results):
    """无量化证据时的免碎摘要（离线/未触发 quant 时辩论仍可引用子结论）。"""
    return "\n".join("- %s: %s" % (r["agent"],
                                    ce.sanitize_news(r.get("summary", ""))[:80])
                      for r in results)

def _build_evidence(results, quant_calls):
    """证据总线：登记 Agent 摘要、逐条新闻/政策事件与 quant 真值。"""
    ev = []
    for r in results:
        agent = r.get("agent", "unknown")
        ids = []
        # 军报先构建（typed code，非 LLM）：evidence 携带军报真值（可追溯）
        rep = r.setdefault("report", _build_report(r.get("data")))
        eid = _eid("res", agent, r.get("summary", ""))
        ev.append({
            "evidence_id": eid, "agent": agent, "role": r.get("role"),
            "summary": r.get("summary", ""), "deterministic": False,
            # 军报真值（typed code，可追溯）：status/value(confidence)/as_of + 军报摘要
            "status": rep.get("status") or ("ok" if rep.get("covered") else "missing"),
            "value": rep.get("confidence"),
            "as_of": r.get("as_of") or rep.get("as_of"),
            "report": {k: rep.get(k) for k in
                       ("covered", "total", "confidence", "direction",
                        "conflict_signals") if k in rep},
        })
        ids.append(eid)
        # 逐条事件（包括缺 source/time 的 unverified）与军报使用同一事件ID。
        for event in _event_records(r.get("data") or {}):
            event_id = event["evidence_id"]
            ev.append({**event, "agent": agent, "event": True,
                       "deterministic": True})
            ids.append(event_id)
        # report 有限长；事件过多时总线保留最近遇到的 30 条/Agent。
        if len(ids) > 31:
            keep = set(ids[:1] + ids[-30:])
            ids = [x for x in ids if x in keep]
        rep = r.setdefault("report", rep)  # rep 已在循环开头构建
        rep["evidence_ids"] = ids
    for q in quant_calls:
        payload_key = json.dumps(q.get("payload"), sort_keys=True, default=str)
        ev.append({
            "evidence_id": _eid("quant", q.get("tool"), payload_key,
                                str(q.get("value"))),
            "agent": q.get("agent"), "tool": q.get("tool"),
            "payload": q.get("payload"), "status": q.get("status"),
            "value": q.get("value"), "deterministic": True,
        })
    return ev

def _rewrite_decision(instruction, prompt_args, decision, review, account_id):
    """主 Agent 按 CorrectionAgent 修正要求重写交易决策（每次审查最多调用一次）。"""
    mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt = prompt_args
    fix_txt = json.dumps(review.get("errors") or [], ensure_ascii=False)
    sys_p = TRADING_DECISION_PROMPT % (mkt_txt, symbols, acct_ctx, intel, lesson_txt,
                                        sig_txt)
    user_p = ("市场研判指令：%s\n前一版决策：%s\n独立审计官修正要求（必须修正）：%s\n"
              "请重写 JSON 交易决策（只提方向/标的/数量，禁止编造数值）。" % (
                  ce.sanitize_news(instruction),
                  json.dumps(decision, ensure_ascii=False, default=str),
                  fix_txt))
    raw = _ab._chat(sys_p, user_p, max_tokens=4096)
    return _parse_trade_decision(raw)

def _correction_gate(instruction, decision, signals, results, positions,
                     summary, account_id, evidence, prompt_args):
    """CorrectionAgent 审核循环：首审+一次修订复审，仍 revise 则 fail-closed hold。

    pass → 原样返回（随后进 _open_gates typed 门禁 + trade_engine）；
    blocked/hold → 强制 hold；每轮可执行白名单只读补查并回灌证据及重写上下文。
    wake_cancel 仍可提前终止审查。
    返回 (final_decision, review_chain)。
    """
    from body.strategy.sim_trade import trade_engine as te
    corr = CorrectionAgent()
    review_chain = []
    d = dict(decision)
    evidence = list(evidence or [])
    wake_id = _get_at()._review_wake(account_id, "交易审查")
    rnd = 0
    max_rounds = 2
    while rnd < max_rounds:
        rnd += 1
        # 手动终止：用户 wake_cancel 对应唤醒任务 → 终止无限重试（fail-closed 返回 hold）
        if _get_at()._review_aborted(wake_id):
            te.log_event(account_id, "reject", {"reason": "review_aborted", "round": rnd})
            return {"action": "hold",
                    "reasoning": "审查被手动终止（wake_cancel），强制观望",
                    "correction": None}, review_chain
        ctx = {"draft": "", "evidence": evidence, "sub_reports": results,
               "decision": d, "signals": signals, "positions": positions,
               "account": summary, "as_of": None, "market_closed": None,
               "instruction": instruction}
        rev = corr.review(ctx)
        review_chain.append({"round": rnd, "verdict": rev.get("verdict"),
                             "severity": rev.get("severity"),
                             "reason": rev.get("reason"),
                             "retryable": rev.get("retryable", False),
                             "retry_after_sec": rev.get("retry_after_sec"),
                             "errors": rev.get("errors", []),
                             "consistency_gate": rev.get("consistency_gate")})
        te.log_event(account_id, "correction", {"round": rnd,
                                                 "verdict": rev.get("verdict"),
                                                 "severity": rev.get("severity"),
                                                 "errors": rev.get("errors", []),
                                                 "missing_queries": rev.get("missing_queries", [])})
        # 只读补查（白名单工具）；结果仅记录，不伪造
        mq_res = corr.run_missing_queries(rev.get("missing_queries") or [])
        if mq_res:
            # 补查结果回灌证据总线和下一轮重写上下文，不只写日志。
            for item in mq_res:
                payload = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                evidence.append({"evidence_id": _eid("supp", item.get("tool"), payload),
                                 "agent": "CorrectionAgent", "tool": item.get("tool"),
                                 "status": item.get("status"),
                                 "value": item.get("result"), "reason": item.get("reason"),
                                 # ② 补查可追溯：带 evidence_id + as_of（由白名单工具返回）
                                 "as_of": item.get("as_of"),
                                 "deterministic": True})
            mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt = prompt_args
            intel += "\n审查补查结果（可引用证据总线 ID）：\n" + json.dumps(
                evidence[-len(mq_res):], ensure_ascii=False, default=str)
            prompt_args = (mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt)
            te.log_event(account_id, "correction", {"round": rnd, "supplemental": mq_res})
        verdict = rev.get("verdict")
        if verdict == "pass":
            # ④ 审查出结果：除 fire_wake 外，再 register_wake「审查结果处理」唤醒（工具端 Agent 查 wake_due 处理）
            _get_at()._review_done(wake_id, result_instruction=(
                "交易审查通过（verdict=pass，round=%d）：CorrectionAgent 已放行，决策进入一致性门禁与 trade_engine。"
                "可查 sim_trade(action='summary') 或账本核对执行结果。" % rnd))
            return d, review_chain
        if verdict == "blocked":
            _get_at()._review_done(wake_id, result_instruction=(
                "交易审查 blocked（verdict=blocked，round=%d）：CorrectionAgent 禁止交易动作，已强制 hold。"
                "修正要求：%s。可查 sim_trade(action='sim_round_status') 或账本核对。"
                % (rnd, rev.get("final_instruction") or "见审查链 errors")))
            te.log_event(account_id, "reject", {"reason": "correction_blocked",
                                                "round": rnd,
                                                "errors": rev.get("errors", [])})
            return {"action": "hold", "reasoning": "CorrectionAgent blocked：禁止交易动作",
                    "correction": rev.get("final_instruction")}, review_chain
        if verdict == "hold":
            # 限流只暂缓当前交易；保持 hold，并安排一次延迟唤醒重跑全新情报/决策审查。
            # ④ 注：hold 非「正常出结果」，由下方 retry 唤醒通知，不再重复建结果唤醒。
            _get_at()._review_done(wake_id)
            retry_after = rev.get("retry_after_sec") if rev.get("retryable") else None
            retry_task = None
            if retry_after:
                try:
                    retry_task = te.register_wake(
                        instruction=("CorrectionAgent 遇到暂时限流/后端不可用，当前动作已安全降级 hold。"
                                     "请重新运行 sim_trade(action='sim_round_step') 获取新鲜情报后完整重审；"
                                     "这次是一次延迟补审任务，不沿用旧价格。"),
                        in_seconds=max(60, min(86400, int(retry_after))),
                        title="交易审查限流后补审", trigger_type="time")
                except Exception as e:
                    log.warning("注册限流后补审唤醒失败: %s", type(e).__name__)
            return {"action": "hold",
                    "reasoning": "CorrectionAgent 审查暂不可用（llm_unavailable），当前降级观望%s" %
                                ("；已安排一次延迟补审" if retry_task else "；请稍后手动重审"),
                    "correction": rev.get("final_instruction"),
                    "retry_after_sec": retry_after,
                    "retry_task": retry_task}, review_chain
        # revise → 最多一次重写；第二轮仍 revise 时 fail-closed hold。
        if rnd >= max_rounds:
            _get_at()._review_done(wake_id, result_instruction=(
                "交易审查两轮后仍 revise（verdict=revise，round=%d）：已降级观望（fail-closed）。"
                "查 log_event('correction') 核对修正要求，补数据后重跑。" % rnd))
            te.log_event(account_id, "reject", {"reason": "correction_revision_limit",
                                                "round": rnd,
                                                "errors": rev.get("errors", [])})
            return {"action": "hold", "reasoning": "CorrectionAgent 两轮后仍要求修订，降级观望",
                    "correction": rev.get("final_instruction")}, review_chain
        d = _rewrite_decision(instruction, prompt_args, d, rev, account_id)

def run_sim_round(instruction, mode=None):
    """模拟交易一局的一步决策。子 Agent 情报 + 持仓只读总结 → 统一汇入 →
    LLM 输出结构化交易决策 → trade_engine typed code 落地（价格/保证金/净值/强平全确定性）
    → 记决策链 → 高压强平/达标判断。LLM 只提方向/标的/数量，不碰数值。
    """
    from body.strategy.sim_trade import trade_engine as te
    acc = te.get_active_account(mode or "high_pressure")
    if not acc:
        r = te.start_round(mode or "high_pressure")
        if r.get("status") != "ok":
            return {"status": "blocked", "reason": r.get("reason")}
        acc = te.get_account(r["account_id"])
    account_id = acc["id"]
    # 1) 子 Agent 情报 + 持仓只读总结（SimTradeAgent 必唤醒，仅只读）
    agents = _sim_route(instruction)
    if "SimTradeAgent" not in [type(a).__name__ for a in agents]:
        agents.append(ALL_AGENTS["SimTradeAgent"]())
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
        futs = {ex.submit(a.run, instruction or DEFAULT_SIM_CTX): a for a in agents}
        results = [f.result() for f in concurrent.futures.as_completed(futs)]
    # 证据总线（typed code，可追溯）：子 Agent 量化调用 + 逐条原始事件
    quant_calls = []
    for a in futs.values():
        quant_calls.extend(getattr(a, "quant_calls", []))
    evidence = _build_evidence(results, quant_calls)
    # 情报 + 军报 + 逐条事件证据：决策 LLM 可见来源/时间，摘要不再是唯一输入。
    intel_parts = []
    for r in results:
        intel_parts.append("- %s: %s" % (r.get("agent"),
                                          ce.sanitize_news(r.get("summary", ""))))
        intel_parts.append("  军报: %s" % json.dumps(r.get("report") or {},
                                                      ensure_ascii=False, default=str))
    event_rows = [e for e in evidence if e.get("event")]
    for e in event_rows[:80]:
        intel_parts.append("  事件证据: %s | %s | source=%s | time=%s | url=%s" % (
            e["evidence_id"], ce.sanitize_news(e.get("title", ""))[:180],
            ce.sanitize_news(e.get("source", ""))[:80], e.get("time") or "未知",
            e.get("url") or ""))
    intel = "\n".join(intel_parts)
    # 2) 账户只读现状（经 trade_engine 只读接口，非子 Agent 写路径）
    summary = te.account_summary(account_id)
    positions = te.position_detail(account_id)
    # 2b) 各市场开闭市状态（让决策 LLM 像真实市场一样“等开盘/换标的”）
    try:
        from body.core.crawler import market_clock as mkt
        mkt_rows = [{"market": r["market_label"], "session": r["session"], "label": r["label"],
                     "can_trade": r["allow"],
                     "next_open": r["next_open_label"]} for r in
                    mkt.market_status(list(TRADEABLE_SYMBOLS.keys()))]
    except Exception as e:
        log.warning("market_status for decision failed: %s", e)
        mkt_rows = []
    acct_ctx = json.dumps({"market_status": mkt_rows,
                           "summary": summary,
                           "positions": positions.get("positions", [])},
                          ensure_ascii=False, default=str)
    # 3) LLM 结构化交易决策（只提方向/标的/数量）
    symbols = "\n".join("  %s: %s" % (k, v) for k, v in TRADEABLE_SYMBOLS.items())
    mkt_txt = "\n".join("  %s: %s（%s）%s" % (r["market"], r["label"], r["session"],
                                             "· " + r["next_open"] if r.get("next_open") else "")
                        for r in mkt_rows) or "  未知（fail-open，正常交易）"
    # 3a) 历史血泪教训（图谱检索，typed code）：指令/情报/账户上下文提取关键词 → 检索 → 注入第五段
    try:
        from body.strategy.sim_trade import trade_engine as te
        kws = _extract_graph_keywords([instruction, intel, acct_ctx])
        hit_graphs, hit_ids = [], set()
        for kw in kws[:6]:
            gr = (te.get_relevant_graphs(kw, limit=5).get("graphs") or [])
            for g in gr:
                if g["id"] not in hit_ids:
                    hit_ids.add(g["id"])
                    hit_graphs.append(g)
        hit_graphs = hit_graphs[:10]
        lesson_txt = _format_graph_lesson(hit_graphs)
        te.log_event(account_id, "intel", {"graph_keywords": kws,
                                           "graph_ids": sorted(hit_ids),
                                           "note": "确定性编排决策前图谱检索（可追溯）"})
    except Exception as e:
        log.warning("图谱检索失败（降级为无教训段）: %s", e)
        kws, hit_ids, lesson_txt = [], set(), "（无历史图谱命中）"
    # 3b) 模型信号快照（typed code）：MC 分位 + liquidity_state + rule A/B/C + corr
    # 模型信号快照：dec 本地被 monkeypatch（model 场景）→ 用 dec；否则经 _at 动态
    # （degrades 场景 patch at._decision_signals，与后续 _get_at()._schedule_review_retry 引用方式一致）
    try:
        if _decision_signals is not _ORIG_DECISION_SIGNALS:
            signals = _decision_signals()
        else:
            signals = _get_at()._decision_signals()
    except Exception as e:
        log.warning("决策信号快照失败: %s", e)
        signals = {"liquidity_state": None, "rules_triggered": [],
                   "corr_gold_nasdaq": None, "mc_gold": None,
                   "window_hours": 24, "degraded": ["%s" % type(e).__name__]}
    sig_txt = json.dumps(signals, ensure_ascii=False, default=str)
    sys_p = TRADING_DECISION_PROMPT % (mkt_txt, symbols, acct_ctx, intel, lesson_txt,
                                        sig_txt)
    user_p = "市场研判指令：%s\n请给出本步 JSON 交易决策。" % ce.sanitize_news(instruction)
    raw = _ab._chat(sys_p, user_p, max_tokens=4096)
    if raw is None:
        # 首席决策模型不可用时直接停止本轮交易链：明确记账、fail-closed hold；
        # 不再用另一条 LLM 审查调用伪装“决策已完成”。可恢复故障仅安排一次新鲜数据重跑。
        failure = _ab._last_llm_failure() or {}
        retryable = failure.get("kind") in (
            "rate_limit", "backend_unavailable", "circuit_open")
        retry_after = (max(_LLM_COOLDOWN, float(failure.get("retry_after_sec") or 0))
                       if retryable else None)
        decision_chain_status = "unavailable"
        decision = {"action": "hold", "reasoning":
                    "决策链不可用（模型服务暂不可用），本轮 fail-closed 观望"}
        consistency = {"score": None, "items": [], "status": "unavailable"}
        corr_chain = [{"round": 0, "verdict": "hold", "reason": "llm_unavailable",
                       "retryable": retryable, "retry_after_sec": retry_after,
                       "errors": [], "final_instruction": "首席决策模型不可用，禁止本轮开仓/平仓"}]
        retry_task = (_get_at()._schedule_review_retry(instruction, retry_after, "首席决策")
                      if retry_after else None)
        corr_chain[0]["retry_task"] = retry_task
        te.log_event(account_id, "intel", {"instruction": instruction,
                                           "agents": [r.get("agent") for r in results],
                                           "intel": intel[:2000]})
        te.log_event(account_id, "decision", {"status": "unavailable",
                                              "reason": failure.get("kind") or "llm_unavailable",
                                              "retry_after_sec": retry_after,
                                              "decision": decision,
                                              "signals": signals,
                                              "consistency": consistency})
        te.log_event(account_id, "correction", corr_chain[0])
    else:
        decision_chain_status = "complete"
        decision = _parse_trade_decision(raw)
        # 归因三键按决策标的重算（signals 默认黄金；决策非黄金时用决策标的自身，防资产错配）
        _sym = decision.get("symbol")
        if _sym and _sym.upper() not in ("GC=F", "XAUUSD=X", "XAU"):
            import tools as _tools
            for _k, _fn, _args in (("beta_alpha", "quant_beta_alpha", (_sym,)),
                                   ("event_timing", "quant_event_timing", (_sym, 72)),
                                   ("technical_volume", "quant_technical_volume", (_sym,))):
                try:
                    _r = json.loads(getattr(_tools, _fn)(*_args))
                    if isinstance(_r, dict) and _r.get("status") == "ok":
                        signals[_k] = (_r.get("event") if _fn == "quant_event_timing" else _r)
                    else:
                        signals[_k] = None
                        signals.setdefault("degraded", []).append(
                            "%s:%s" % (_k, (_r or {}).get("reason") or "not_ok"))
                except Exception as _e:
                    signals[_k] = None
                    signals.setdefault("degraded", []).append(
                        "%s:%s" % (_k, type(_e).__name__))
        consistency = _score_decision_consistency(decision, signals)
        # H-5 typed 归因注入（非 LLM，确定性）：完整归因字典 + reasoning 追加归因摘要，
        # 供 CorrectionAgent 审 reasoning 可见完整归因（减少"归因不完整/缺 evidence_id"误判）
        try:
            _attr = _typed_attribution(signals)
            if _attr:
                decision["attribution"] = _attr
                _note = _attribution_note(_attr)
                if _note:
                    decision["reasoning"] = ((decision.get("reasoning") or "").rstrip()
                                             + "\n【typed 归因（typed code 计算，非 LLM）】" + _note).strip()
        except Exception as _e:
            log.warning("H-5 归因注入失败: %s", _e)
        te.log_event(account_id, "intel", {"instruction": instruction,
                                           "agents": [r.get("agent") for r in results],
                                           "intel": intel[:2000]})
        te.log_event(account_id, "decision", {"llm_raw": raw[:1000],
                                              "decision": decision,
                                              "signals": signals,
                                              "consistency": consistency})
        # 4) 提交前 typed 硬校验（决策 LLM 输出 reasoning 后、CorrectionAgent 审查前）
        decision, discipline_blocks = _enforce_decision_discipline(
            decision, signals, account_id)
        if discipline_blocks:
            te.log_event(account_id, "reject", {"reason": "hard_block_discipline",
                                                "hard_blocks": [b["type"] for b in discipline_blocks],
                                                "required_fix": [b.get("required_fix") for b in discipline_blocks]})
        # 4b) CorrectionAgent 独立复核（红队）：审查侧保持严格（discipline 不削弱）。
        decision, corr_chain = _correction_gate(
            instruction, decision, signals, results, positions, summary,
            account_id, evidence,
            (mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt))
        # 4c) 纪律拦截强制 hold（不可逆：审查 revise 不得绕过，落地前重新应用）。
        if discipline_blocks:
            decision = dict(decision)
            decision["action"] = "hold"
            decision["discipline_blocks"] = [b["type"] for b in discipline_blocks]
    # 5) 落地（typed code）：仅 open/close；hold/解析失败不交易
    act = decision.get("action")
    if act == "open":
        # P0+P1 硬门禁（typed code）：反向持仓 / 一致性 / 归因完整性 / 覆盖门槛
        gate = _open_gates(decision, signals, consistency, positions, results)
        for w in gate.get("warnings", []):
            te.log_event(account_id, "decision",
                         {"consistency_warning": True, "note": w})
        if gate.get("hold_reason"):
            te.log_event(account_id, "reject", {"reason": gate["hold_reason"],
                                                "symbol": decision.get("symbol"),
                                                "note": gate.get("warnings", [])})
            execution = {"status": "ok", "action": "hold",
                         "note": "覆盖不足（%s），该标的本步降级观望"
                                 % gate["hold_reason"]}
        elif gate.get("blocked"):
            _b = gate["blocked"]
            te.log_event(account_id, "reject", {"reason": _b.get("reason"),
                                                "symbol": decision.get("symbol"),
                                                "score": _b.get("score"),
                                                "note": _b.get("note")})
            execution = _b
        else:
            execution = None
        if execution is None:
            qty = decision.get("qty")
            try:
                qty = float(qty) if qty is not None else None
            except (TypeError, ValueError):
                qty = None
            sl_px, tp_px = decision.get("sl_price"), decision.get("tp_price")
            # T52 概率加权 sizing：决策未显式给 qty 时用模型信号（凯利+波动缩放+2%预算）
            if qty is None or qty <= 0:
                sized = _apply_position_sizing(decision, signals, account_id)
                decision = dict(decision)
                decision["sizing"] = sized
                if sized.get("status") == "ok" and sized.get("qty", 0) > 0:
                    qty = sized["qty"]
                    sl_px = sl_px if sl_px is not None else sized.get("sl_price")
                    tp_px = tp_px if tp_px is not None else sized.get("tp_price")
                    decision["qty"] = qty
            if qty is None or qty <= 0:
                execution = {"status": "blocked", "reason": "invalid_qty",
                             "note": "决策未给 qty 且模型 sizing 不可用"}
            else:
                execution = te.open_position(account_id, decision.get("symbol"),
                                             decision.get("side"), qty,
                                             sl_price=sl_px, tp_price=tp_px)
    elif act == "close":
        execution = te.close_position(account_id, symbol=decision.get("symbol"),
                                      side=decision.get("side"))
    else:
        execution = {"status": "ok", "action": "hold"}
    # 高压轨惩罚扣款（typed code；仅 high_pressure 生效，unlimited 跳过；flags 叠加封顶 3.0）。
    # flags 来源：correction verdict / no_evidence_id / counter_trend_no_sl_tp / low_consistency；
    # 被其他硬项拦截的仍计费（§5）。扣款明细写 trade_costs（可追溯）。
    _pflags = _compute_penalty_flags(decision, corr_chain, consistency, signals, results, execution)
    _pc = None
    if _pflags:
        # 每日上限 + 同一决策去重（只记一次；重复/超限 → skipped，不重复扣）
        _cap = te.penalty_daily_ok(account_id, te.PENALTY_BASE_COST, _pflags)
        if _cap.get("ok"):
            _pc = te.apply_cost(account_id, te.PENALTY_BASE_COST, flags=_pflags,
                                kind="penalty", reason="run_sim_round")
            _pc["flags"] = _pflags
        else:
            te.log_event(account_id, "reject", {"action": "penalty_skipped",
                                                "reason": _cap.get("reason"),
                                                "flags": _pflags})
            _pc = {"status": "skipped", "reason": _cap.get("reason"), "flags": _pflags}
    else:
        # 未成交/被拦截：不扣余额，只降 credit + 冷却（拒单副作用）
        _rjp = _apply_reject_penalty(account_id, decision, execution, corr_chain, consistency)
        if _rjp:
            te.log_event(account_id, "reject", _rjp)
    te.log_event(account_id, "mcp_call", {"step": "execution",
                                          "decision": decision, "result": execution,
                                          "penalty": _pc})
    return {"status": "ok", "account_id": account_id, "mode": acc["mode"],
            "decision_chain_status": decision_chain_status,
            "decision": decision, "execution": execution,
            "correction": corr_chain,
            "penalty": _pc,
            "account": te.account_summary(account_id),
            "agents_used": [r.get("agent") for r in results]}
