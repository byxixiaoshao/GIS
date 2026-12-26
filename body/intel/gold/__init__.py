"""黄金域（S3）。

六件套内聚：
  collect.py  数据采集（fetch_gold：伦敦金现货/COMEX 三级回退 + 国内黄金ETF）
  engine.py   gold_minute 自建分时采集引擎（_gold_minute_conn/gold_minute_sample/series/loop）
              + 骨架清洗/适配/存库（_adapt_gold_item/_clean_gold/store_gold_snapshot）
  module.py   统一情报模块骨架（GoldModule 5 类方法 + _adapt + get_gold_price）
  tools.py    黄金工具（get_gold_nasdaq_closes）
  store.py    gold_minute.db Schema/表访问
  agent.py    子 Agent（GoldAgent）[S6 决策层拆分]
  routes/mcp  /gold 路由 + MCP gold [S7 接口层]

对外：from body.intel.gold import fetch_gold, gold_minute_sample, gold_minute_series,
      gold_minute_loop, get_gold_nasdaq_closes, GoldModule

GoldModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 engine.py（heavy
imports：market_data 连带 pandas/curl_cffi）+ core_engine，顶层直接 import 会让任何
`import domains.gold` 连带加载 module，拖慢首次调用。惰性导出保持
`from body.intel.gold import GoldModule` 可用，又不连带加载 module——仅真正访问
GoldModule 时才加载。
"""
from body.intel.gold.collect import fetch_gold
from body.intel.gold.engine import (gold_minute_sample, gold_minute_series,
                                 gold_minute_loop, _gold_minute_conn)
from body.intel.gold.tools import get_gold_nasdaq_closes

__all__ = ["fetch_gold", "gold_minute_sample", "gold_minute_series",
           "gold_minute_loop", "get_gold_nasdaq_closes", "_gold_minute_conn"]


def __getattr__(name):
    """PEP 562：GoldModule 惰性导出（避免 import domains.gold 连带加载 module）。"""
    if name == "GoldModule":
        from body.intel.gold.module import GoldModule
        return GoldModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
