"""commodities域。

六件套：collect（采集）/engine（引擎）/tools（工具）/store（Schema）/
agent（子 Agent，S6）/routes+mcp（S7 接口层）/module（统一情报模块骨架）。

对外：from body.intel.commodities import fetch_commodities, get_commodities,
      get_commodities_history, CommoditiesModule

CommoditiesModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 collect
（collect 顶层 import core_engine，heavy imports：curl_cffi/tools_api），顶层直接
import 会让任何 `import domains.commodities` 连带加载 core_engine，拖慢
collect.fetch_commodities 首次调用。惰性导出保持 `from body.intel.commodities import
CommoditiesModule` 可用，又不连带加载 module——仅真正访问 CommoditiesModule 时才加载。
"""
from body.intel.commodities.collect import fetch_commodities
from body.intel.commodities.tools import get_commodities
from body.intel.commodities.tools import get_commodities_history

__all__ = ['fetch_commodities', 'get_commodities', 'get_commodities_history']


def __getattr__(name):
    """PEP 562：CommoditiesModule 惰性导出（避免 import domains.commodities 连带加载 module）。"""
    if name == "CommoditiesModule":
        from body.intel.commodities.module import CommoditiesModule
        return CommoditiesModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
