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

from body.scheduler.agent_tree import GRAPH_KEYWORD_POOL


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

__all__ = ['_extract_graph_keywords', '_format_graph_lesson', '_build_mermaid', '_dxy_change']
