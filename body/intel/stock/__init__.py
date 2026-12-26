"""stock域。

六件套：collect（采集）/engine（引擎）/tools（工具）/store（Schema）/
agent（子 Agent，S6）/routes+mcp（S7 接口层）。
module.py  统一情报模块骨架（StockModule 5 类方法 + _adapt）。

对外：from body.intel.stock import fetch_stock, get_global_markets, StockModule

StockModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 stock_engine.py
（heavy imports：pandas/curl_cffi/alerts/server_config/source_health/apiconfig/quant_calc）
与 core_engine.py，顶层直接 import 会让任何 `import domains.stock` 连带加载，
拖慢 collect.fetch_stock 首次调用（函数内延迟 import collect 触发本包 __init__）。
惰性导出保持 `from body.intel.stock import StockModule` 可用，又不连带加载
engine——仅真正访问 StockModule 时才加载。
"""
from body.intel.stock.collect import fetch_stock
from body.intel.stock.tools import get_global_markets

__all__ = ['fetch_stock', 'get_global_markets']


def __getattr__(name):
    """PEP 562：StockModule 惰性导出（避免 import domains.stock 连带加载 engine）。"""
    if name == "StockModule":
        from body.intel.stock.module import StockModule
        return StockModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
