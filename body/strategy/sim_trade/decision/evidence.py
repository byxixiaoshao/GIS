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

from body.scheduler.agent_tree import (FinanceNewsAgent, TechNewsAgent, TechInnovationAgent,
    WarNewsAgent, GoldAgent, StockFundAgent, PolicyAgent, ForexAgent, NarrativeAgent, MacroAgent,
    MacroCycleAgent, IndustryAgent, LiquidityAgent, VolatilityAgent, SupplyDemandAgent,
    AgricultureAgent, EventAgent, CrossAssetAgent, SimTradeAgent, ReflectionAgent, _DIRECTION_SIDE)
from body._shared.agent_base import _build_report, _eid, _event_records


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



def _results_digest(results):
    """无量化证据时的免碎摘要（离线/未触发 quant 时辩论仍可引用子结论）。"""
    return "\n".join("- %s: %s" % (r["agent"],
                                    ce.sanitize_news(r.get("summary", ""))[:80])
                      for r in results)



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



def _sim_route(instruction):
    """模拟盘确定性子 Agent 集合（不经 LLM 路由）：行情/新闻/政策/地缘/宏观/汇率等 + SimTradeAgent。

    新流程（确定性 Python 编排，不经过 ChiefAgent）：子 Agent 并行取证 + 账户只读快照
    → 组装结构化情报与持仓上下文 → 生成拟交易决策 → CorrectionAgent 审查 → trade_engine 执行。
    """
    names = ["SimTradeAgent", "GoldAgent", "FinanceNewsAgent", "PolicyAgent", "WarNewsAgent",
             "MacroAgent", "ForexAgent", "StockFundAgent",
             "CrossAssetAgent", "VolatilityAgent", "LiquidityAgent"]
    return [ALL_AGENTS[n]() for n in names if n in ALL_AGENTS]

__all__ = ['ALL_AGENTS', '_evidence_index', '_build_evidence', '_results_digest', '_parse_trade_decision', '_sim_route']
