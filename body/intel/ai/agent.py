"""ai域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：TechInnovationAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared import agent_base as _ab
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

import body.core.data_engine.core_engine as ce  # noqa: E402


class TechInnovationAgent(BaseSubAgent):
    """科技产业与算力分析师：科技**行情** + 突破→资本流动推演。

    与 TechNewsAgent（仅科技新闻检索）划清边界：本 Agent 负责科技标的行情与
    「技术突破→风险/避险资产跷跷板」的推演。只经 tools 白名单访问 tools_api。
    """
    role = "科技产业与算力分析师"
    tools = ["get_tech_sector_data", "get_tech_news", "search_asset"]

    # §2.2 必含的系统提示：科技突破对风险/避险资产的跷跷板效应
    SYSTEM_EXTRA = (
        "科技的突破与产业革命是资本流动的核心驱动力。推演技术进展（如 AI 算力提升）"
        "对风险资产（科技股）和避险资产（黄金）的跷跷板效应。")

    def gather(self, instruction):
        """采集科技板块数据 + 科技新闻真值（get_tech_sector_data/get_tech_news）。"""
        out = {"tech_sector": None, "tech_news": None}
        try:
            out["tech_sector"] = self._allowed("get_tech_sector_data")()
        except Exception as e:
            out["tech_sector"] = {"error": str(e)}
        try:
            out["tech_news"] = self._allowed("get_tech_news")(limit=8)
        except Exception as e:
            out["tech_news"] = {"error": str(e)}
        return out

    def summarize(self, instruction, data):
        """在基类角色提示上叠加「科技突破→资本流动/跷跷板」的推演要求。"""
        system = ("你是 %s。只根据给定数据客观归纳事实，禁止编造、禁止给投资建议。"
                  "用中文，3 句以内。\n\n%s\n\n%s"
                  % (ce.sanitize_news(self.role), self.SYSTEM_EXTRA,
                     SENSITIVE_IRON_RULE))
        # 数据/指令送 LLM 前脱敏，避免硬敏感词触发国内模型 400
        user = "用户问题：%s\n本域数据：%s" % (
            ce.sanitize_news(instruction), ce.sanitize_news(_clean(data)))
        text = _ab._chat(system, user)
        if text:
            return text.strip()
        return self._rule_summary(data)


