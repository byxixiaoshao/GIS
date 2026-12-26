"""新闻域（S2 试点）。

六件套内聚：
  collect.py  数据采集/解析（fetch_news/fetch_global_news）
  engine.py   采集引擎主循环（fetch_feeds/fetch_news/store_articles/latest_news/search_news/_http_get）
  module.py   统一情报模块骨架（NewsModule 5 类方法 + _adapt）
  tools.py    工具函数（get_latest_news/search_news）[后续]
  agent.py    子 Agent（FinanceNewsAgent）[后续]
  routes.py   路由规则 register_routes()[后续]
  mcp.py      输出/API register_mcp()[后续]

对外：from body.intel.news import fetch_news, fetch_global_news, NewsModule

NewsModule 经模块级 __getattr__（PEP 562）惰性导出：module.py 依赖 engine.py（heavy
imports：pandas/curl_cffi/feedparser），顶层直接 import 会让任何 `import domains.news`
连带加载 engine，拖慢 core_engine.fetch_news 首次调用（函数内延迟 import collect 触发
本包 __init__）。惰性导出保持 `from body.intel.news import NewsModule` 可用，又不连带
加载 engine——仅真正访问 NewsModule 时才加载。
"""
from body.intel.news.collect import fetch_news, fetch_global_news

__all__ = ["fetch_news", "fetch_global_news"]


def __getattr__(name):
    """PEP 562：NewsModule 惰性导出（避免 import domains.news 连带加载 engine）。"""
    if name == "NewsModule":
        from body.intel.news.module import NewsModule
        return NewsModule
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
