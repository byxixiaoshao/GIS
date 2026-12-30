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

from .gates import GATE_CONSISTENCY_MIN
from .attribution import _attribution_direction


_STALE_TTL_MAP = {
    "real_rate": 7, "corr_gold_nasdaq": 7, "mc_gold": 7, "commodity_factors": 7,
    "beta_alpha": 7, "technical_volume": 7, "event_timing": 7, "liquidity_state": 7,
    "cycle_phase": 90, "macro_calendar": 30, "employment": 30,
}


_HISTORY_LESSON_RE = re.compile(
    r"(主因|因为|依据|由于|基于|归因于|理由是).{0,24}(教训|经验|之前就这样|历史教训|上次这样|此前发生过)")


_LAGGED_MARKER_RE = re.compile(r"lagged|滞后|参考|背景|佐证|不作为主因|secondary|仅作参考", re.I)


_MARGIN_RE = re.compile(
    r"delta|prev|prior|consensus|预期差|前值|边际|较前|环比|变化幅度|vs\.?\s*前|与上期", re.I)


_KNOWN_TERM_ERROR_RE = [
    ("方向矛盾", re.compile(
        r"(看多|做多).{0,12}(但|却|不过|然而).{0,12}(看空|做空)|"
        r"(看空|做空).{0,12}(但|却|不过|然而).{0,12}(看多|做多)")),
    ("买卖混用", re.compile(r"(买入|开多).{0,10}同时.{0,10}(卖出|开空)|(卖出|开空).{0,10}同时.{0,10}(买入|开多)")),
]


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

__all__ = ['_STALE_TTL_MAP', '_HISTORY_LESSON_RE', '_LAGGED_MARKER_RE', '_MARGIN_RE', '_KNOWN_TERM_ERROR_RE', '_enforce_decision_discipline', '_is_primary_factor', '_has_margin_change', '_known_term_error', '_as_of_age_days', '_extract_as_of', '_is_filled', '_compute_penalty_flags', '_apply_reject_penalty']
