"""fx域。

六件套：collect（采集）/engine（引擎）/tools（工具）/store（Schema）/
agent（子 Agent，S6）/routes+mcp（S7 接口层）/module（统一情报模块骨架）。

对外：from body.intel.fx import get_fx_currencies, get_fx_history, FxModule

FxModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 core_engine
（heavy imports：curl_cffi/feedparser/pandas），顶层直接 import 会让任何
`import domains.fx` 连带加载 core_engine，拖慢 tools.get_fx_history 首次调用
（函数内延迟 import core_engine 触发本包 __init__）。惰性导出保持
`from body.intel.fx import FxModule` 可用，又不连带加载 module——仅真正访问
FxModule 时才加载。
"""
from body.intel.fx.tools import get_fx_currencies
from body.intel.fx.tools import get_fx_history

__all__ = ['get_fx_currencies', 'get_fx_history']


def __getattr__(name):
    """PEP 562：FxModule 惰性导出（避免 import domains.fx 连带加载 module）。"""
    if name == "FxModule":
        from body.intel.fx.module import FxModule
        return FxModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
