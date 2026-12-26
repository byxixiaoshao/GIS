"""农业域（S5）。

六件套：engine（agriculture_data 整体：USDA/NASS/农业农村部/农产品行情）、
collect（采集，并入 engine）、mcp（MCP agriculture，S7）、agent（AgricultureAgent，S6）、
routes+mcp（S7）、module（AgricultureModule 统一情报模块骨架）。

对外：from body.intel.agriculture import fetch_agriculture, nass_releases, usda_fundamentals,
      usda_crop_facts, moa_agri_news, agriculture_news, AgricultureModule

AgricultureModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖
engine.py（urllib/zipfile/csv 等标准库抓取层，import 不发网络）+ collect.py
（core_engine 连带 heavy 依赖），顶层直接 import 会让任何 `import domains.agriculture`
连带加载 module，拖慢首次调用。惰性导出保持 `from body.intel.agriculture import
AgricultureModule` 可用，又不连带加载 module——仅真正访问 AgricultureModule 时才加载。
"""
from body.intel.agriculture.engine import (nass_releases, usda_fundamentals,
                                        usda_crop_facts, moa_agri_news, agriculture_news)
from body.intel.agriculture.collect import fetch_agriculture
__all__ = ["fetch_agriculture", "nass_releases", "usda_fundamentals", "usda_crop_facts",
           "moa_agri_news", "agriculture_news"]


def __getattr__(name):
    """PEP 562：AgricultureModule 惰性导出（避免 import domains.agriculture 连带加载 module）。"""
    if name == "AgricultureModule":
        from body.intel.agriculture.module import AgricultureModule
        return AgricultureModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
