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

__all__ = ['_score_mc_direction', '_score_rule_alignment', '_score_liquidity_regime', '_score_decision_consistency']
