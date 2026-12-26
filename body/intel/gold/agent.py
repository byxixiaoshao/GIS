"""gold域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：GoldAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

import json


class GoldAgent(BaseSubAgent):
    role = "黄金与宏观政策分析师"
    tools = ["search_asset", "get_policy_impact", "get_latest_news",
             "get_recent_history", "quant_macd"]

    def gather(self, instruction):
        """采集黄金标的 + 政策影响 + 资源新闻 + 黄金 MACD（typed code）。"""
        out = {"gold_asset": None, "policy": None, "resource_news": None,
               "gold_macd": None}
        # 黄金标的：优先命中的现货/ETF，黄金 ETF 兜底
        for code in ("XAU", "黄金ETF", "sh518880"):
            hit = self._allowed("search_asset")(code)
            if hit.get("found"):
                out["gold_asset"] = hit
                break
        out["policy"] = self._allowed("get_policy_impact")(instruction, limit=8)
        out["resource_news"] = self._allowed("get_latest_news")(
            limit=8, category="资源")
        # 黄金技术面：近 ~90 日收盘 → MACD（确定性计算，值来自 quant_calc，不估算）
        try:
            hist = json.loads(self._allowed("get_recent_history")(["GC=F"], days=90))
            closes = (hist.get("histories") or {}).get("GC=F") or []
            if len(closes) >= 35:
                res = json.loads(self._allowed("quant_macd")(closes))
                self._record_quant("quant_macd", {"len": len(closes)}, res)
                out["gold_macd"] = res
            else:
                out["gold_macd"] = {"status": "blocked",
                                    "reason": "黄金历史样本不足(%d)" % len(closes)}
        except Exception as e:
            out["gold_macd"] = {"status": "blocked", "reason": str(e)}
        return out


