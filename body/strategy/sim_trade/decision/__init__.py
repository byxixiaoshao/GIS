"""decision/ 包：全量 re-export（公共+下划线），兼容原 decision 模块导入。

原 decision.py 拆分为 scores/gates/review/agent/attribution/evidence/graph/
discipline/round。行为零改动。
"""
from .scores import *
from .gates import *
from .review import *
from .agent import *
from .attribution import *
from .evidence import *
from .graph import *
from .discipline import *
from .round import *
from .round import _get_at, _at, _ORIG_DECISION_SIGNALS

# 外部导出常量（原 decision.py 模块级，供外部/工具直接引用）
GEOPOLITICAL_MACRO_PROMPT = (

    "请结合大宗商品（原油、铜）价格走势，以及输入的地缘风险指数"
    "（如果指数>70，说明避险情绪极强），综合推演对黄金和股市的影响。"
)

TRANSMISSION_MATRIX_RULE = (
    "宏观传导推演矩阵（全球视角铁律，结论必须体现）：\n"
    "- 美元走强 → 非美货币贬值（如人民币、日元）→ 外资流出A股/港股 → 压制黄金。\n"
    "- 日元/欧元贬值 → 可能引发竞争性贬值或避险情绪升温 → 资金流向美股或黄金。\n"
    "- 最终结论必须结合「汇率异动 + 多国政策（美联储/欧洲央行/日本央行/中国）+ "
    "多国股市表现」，给出全球视角的综合判断，而非单市场孤立结论。"
)

MERMAID_OUTPUT_RULE = (
    "报告末尾必须附一个标准 Mermaid Markdown 代码块（以 ```mermaid 开头、``` 结尾）："
    "可用 graph TD 画「宏观事件 → 资产价格传导」的逻辑流程图，"
    "或用 timeline 画「未来关键宏观数据日程表」。图表内容需与你的结论一致。"
)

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

TECH_SIPHON_RULE = (
    "科技「吸血效应」交叉推演铁律（「科技与产业」与「大类资产推演」两板块必须交叉呼应）：\n"
    "- 当科技产业出现重大突破（如 AI 算力跃升、半导体景气上行）时，必须重点评估其对"
    "资本的「吸血效应」——风险偏好迁移导致资金从避险资产（黄金）抽离、流向风险资产"
    "（科技股，含 A股科技板块），即「科技股↑ / 黄金↓」的跷跷板效应。\n"
    "- 必须对黄金与科技股/A股的方向给出明确结论（谁承压、谁受益），不得含糊。"
)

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

from body._shared import agent_base as _ab
from body._shared.agent_base import _chat
