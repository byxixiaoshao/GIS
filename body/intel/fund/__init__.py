"""fund域。

六件套：collect（采集）/engine（引擎）/tools（工具）/store（Schema）/
agent（子 Agent，S6）/routes+mcp（S7 接口层）/module（统一情报模块骨架）。

对外：from body.intel.fund import fetch_fund, FundModule

FundModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 顶层 import
core_engine + fund_engine（heavy imports：curl_cffi/sqlite3），顶层直接 import 会让
任何 `import domains.fund` 连带加载 module，拖慢 fetch_fund 首次调用。惰性导出保持
`from body.intel.fund import FundModule` 可用，又不连带加载 module——仅真正访问
FundModule 时才加载。
"""
from body.intel.fund.collect import fetch_fund

__all__ = ['fetch_fund']


def __getattr__(name):
    """PEP 562：FundModule 惰性导出（避免 import domains.fund 连带加载 module）。"""
    if name == "FundModule":
        from body.intel.fund.module import FundModule
        return FundModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
