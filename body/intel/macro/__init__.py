"""macro域。

六件套：collect（采集）/engine（引擎）/tools（工具）/store（Schema）/
agent（子 Agent，S6）/routes+mcp（S7 接口层）/module（统一情报模块骨架）。

对外：from body.intel.macro import fetch_macro_calendar, fetch_credit_liquidity, \
       fetch_employment, fetch_macro_cycle, MacroModule

MacroModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 collect
（collect 顶层 import core_engine，heavy imports：feedparser/pandas/curl_cffi），
顶层直接 import 会让任何 `import domains.macro` 连带加载 core_engine，拖慢
collect.fetch_macro_calendar 首次调用。惰性导出保持 `from body.intel.macro import
MacroModule` 可用，又不额外连带加载（collect 已由本包 __init__ 顶层导入，
core_engine 实际已加载；module.py 自身轻量，仅定义骨架类）。
"""
from body.intel.macro.collect import fetch_macro_calendar
from body.intel.macro.collect import fetch_credit_liquidity
from body.intel.macro.collect import fetch_employment
from body.intel.macro.collect import fetch_macro_cycle

__all__ = ['fetch_macro_calendar', 'fetch_credit_liquidity', 'fetch_employment', 'fetch_macro_cycle']


def __getattr__(name):
    """PEP 562：MacroModule 惰性导出（避免 import domains.macro 连带加载 module）。"""
    if name == "MacroModule":
        from body.intel.macro.module import MacroModule
        return MacroModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
