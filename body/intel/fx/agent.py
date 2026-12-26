"""fx域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：ForexAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

import json


class ForexAgent(BaseSubAgent):
    """外汇专岗：监控美元指数及非美货币波动，推演对全球股市与黄金的传导逻辑。"""
    role = ("你是外汇策略师。专门监控美元指数及非美货币波动，"
            "并推演其对全球股市和黄金的传导逻辑。")
    tools = ["get_forex_data", "get_forex_pair"]

    # 中文口语 → 汇率对查询码
    _PAIR_ALIAS = {
        "美元指数": "DXY", "美元": "DXY",
        "人民币": "USDCNY", "usdcny": "USDCNY", "usdcnh": "USDCNY",
        "日元": "JPY", "usdjpy": "JPY", "jpy": "JPY",
        "欧元": "EURUSD", "eurusd": "EURUSD", "eur": "EURUSD",
    }

    def gather(self, instruction):
        """采集全量汇率 + 指令命中货币对焦点真值（get_forex_data/get_forex_pair）。"""
        data = {"forex": json.loads(self._allowed("get_forex_data")())}
        hit = self._match_pair(instruction)
        if hit:
            data["pair_focus"] = json.loads(self._allowed("get_forex_pair")(hit))
        return data

    @classmethod
    def _match_pair(cls, instruction):
        """从指令反查货币对别名（_PAIR_ALIAS）；未命中返回 None。"""
        text = str(instruction or "").lower()
        for kw, code in cls._PAIR_ALIAS.items():
            if kw.lower() in text:
                return code
        return None


