"""geo域。

六件套：collect（采集）/engine（引擎）/tools（工具）/store（Schema）/
agent（子 Agent，S6）/routes+mcp（S7 接口层）/module（统一情报模块骨架）。

对外：from body.intel.geo import calculate_geopolitical_risk, get_event_tag_counts, GeoModule

GeoModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 顶层 import core_engine
（heavy imports：feedparser/pandas/curl_cffi），顶层直接 import 会让任何
`import domains.geo` 连带加载 module，拖慢 collect.calculate_geopolitical_risk 首次调用。
惰性导出保持 `from body.intel.geo import GeoModule` 可用，又不连带加载 module——仅真正
访问 GeoModule 时才加载。
"""
from body.intel.geo.collect import calculate_geopolitical_risk
from body.intel.geo.tools import get_event_tag_counts

__all__ = ['calculate_geopolitical_risk', 'get_event_tag_counts']


def __getattr__(name):
    """PEP 562：GeoModule 惰性导出（避免 import domains.geo 连带加载 module）。"""
    if name == "GeoModule":
        from body.intel.geo.module import GeoModule
        return GeoModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
