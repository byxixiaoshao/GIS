"""news域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：FinanceNewsAgent, TechNewsAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)


class FinanceNewsAgent(BaseSubAgent):
    role = "金融新闻分析师"
    tools = ["search_news", "get_latest_news"]
    emits_event_shock = True

    def gather(self, instruction):
        """检索金融相关新闻（search_news 优先，回退 get_latest_news 金融类）。"""
        r = self._allowed("search_news")(instruction, limit=10)
        if not r["news"]:
            r = self._allowed("get_latest_news")(limit=10, category="金融")
        return r



class TechNewsAgent(BaseSubAgent):
    role = "科技新闻分析师"
    tools = ["search_news", "get_latest_news"]
    emits_event_shock = True

    def gather(self, instruction):
        """检索科技相关新闻（search_news 优先，回退 get_latest_news 科技类）。"""
        r = self._allowed("search_news")(instruction, limit=10)
        if not r["news"]:
            r = self._allowed("get_latest_news")(limit=10, category="科技")
        return r


