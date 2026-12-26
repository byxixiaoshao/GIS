"""ai域。

六件套内聚：
  collect.py  数据采集（fetch_ai_tech/fetch_ai_models/fetch_tech_frontier）
  tools.py    科技工具（get_tech_sector_data/get_tech_news）
  module.py   统一情报模块骨架（AiModule 5 类方法 + _adapt）
  agent.py    子 Agent（TechInnovationAgent）[S6 决策层拆分]
  routes.py   路由规则 register_routes()（/ai-models /ai-tech）[S7 接口层]
  mcp.py      MCP 工具 register_mcp()（ai_tech/ai_models）[S7 接口层]

对外：from body.intel.ai import fetch_ai_tech, fetch_ai_models, fetch_tech_frontier,
      get_tech_sector_data, get_tech_news, AiModule

AiModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 collect（collect 顶层
import body.core.data_engine.core_engine as core_engine，heavy imports：pandas/curl_cffi）+ core_engine，顶层直接 import 会让
任何 `import domains.ai` 连带加载 core_engine，拖慢首次调用。惰性导出保持
`from body.intel.ai import AiModule` 可用，又不额外连带加载（collect 已由本包 __init__
顶层导入，core_engine 实际已加载；module.py 自身轻量，仅定义骨架类）。
"""
from body.intel.ai.collect import fetch_ai_tech, fetch_ai_models, fetch_tech_frontier
from body.intel.ai.tools import get_tech_sector_data, get_tech_news

__all__ = ["fetch_ai_tech", "fetch_ai_models", "fetch_tech_frontier",
           "get_tech_sector_data", "get_tech_news"]


def __getattr__(name):
    """PEP 562：AiModule 惰性导出（避免 import domains.ai 连带加载 module）。"""
    if name == "AiModule":
        from body.intel.ai.module import AiModule
        return AiModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
