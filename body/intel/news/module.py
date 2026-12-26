#!/usr/bin/env python3
"""news 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

NewsModule 收拢 monitor/domains/news/engine.py 的新闻采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data   输入（I端 收，对接现有 fetch_news/fetch_feeds）
  ② clean_data   清洗（事件识别 + 多源合并去重，从 fetch 抽出 _adapt_item/_clean_items）
  ③ store_data   存库（落库，对接现有 store_articles）
  ④ output_data  输出（O端 给，对接现有 latest_news/search_news）
  ⑤ request      请求（统一 _http_get，限流/重试/配额）
  _adapt        特殊适配（news 特有：事件识别；多源合并去重在 clean_data 内）

向后兼容：不改变现有 fetch_news/store_articles/latest_news/search_news/_http_get 的
语义与签名（NewsModule 只是收拢引用，不复制逻辑）；fail-closed：请求失败/数据不足
→ 由调用方按 blocked 处理（本骨架不伪造任何数值/标题）。

对外：NewsModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
from . import engine as _eng

# 魔数收敛：查询默认条数（与 engine.latest_news/search_news 默认值对齐，避免散落魔数）。
_DEFAULT_LATEST_LIMIT = 400
_DEFAULT_SEARCH_LIMIT = 1000


class NewsModule:
    """新闻情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, use_feeds=False, **kwargs):
        """从数据源抓取原始新闻条目。

        use_feeds=False（默认）走 fetch_news（open_news.search 优先，失败回退多源 RSS 聚合）；
        use_feeds=True 走 fetch_feeds（多源聚合，304 条件请求省流量）。
        返回 [{title,url,source,published,...}]；数据源全部不可用 → []（调用方 fail-closed）。
        收拢不重复：直接委托 engine.fetch_news/fetch_feeds（现有逻辑不变）。
        """
        if use_feeds:
            return _eng.fetch_feeds()
        return _eng.fetch_news()

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw):
        """脏数据/格式/去重/归一。

        从 fetch 抽出：事件识别（_adapt_item 打 kw_hit）+ 多源合并去重
        （url/title hash，与 store_articles 的 INSERT OR IGNORE 同口径）。
        返回清洗后条目列表；空标题条目丢弃（与 store_articles 一致）。
        """
        return _eng._clean_items(raw)

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned, tone=None):
        """落库，返回入库数（新增条数）。

        自管连接（get_conn + 收尾关闭）；tone 为 GDELT 批次级情绪（None 则仅记新闻）。
        收拢不重复：委托 engine.store_articles（现有逻辑不变）。
        """
        conn = _eng.get_conn()
        try:
            _eng.migrate_legacy_times(conn)  # 历史时间格式归一（幂等，每进程只扫一次）
            return _eng.store_articles(conn, cleaned, tone)
        finally:
            conn.close()

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/搜索（WebUI/api_v1/mcp 调）。

        query 含 keyword/kw → search_news（全量历史搜索）；否则 → latest_news（最新）。
        limit 可覆盖默认条数（_DEFAULT_SEARCH_LIMIT/_DEFAULT_LATEST_LIMIT）。
        收拢不重复：委托 engine.search_news/latest_news（现有逻辑不变）。
        """
        keyword = query.get("keyword") or query.get("kw")
        limit = query.get("limit")
        if keyword:
            return _eng.search_news(keyword, limit=limit or _DEFAULT_SEARCH_LIMIT)
        return _eng.latest_news(limit=limit or _DEFAULT_LATEST_LIMIT)

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一 _http_get（429/限流 AIMD 重试 + 配额识别）。

        临时故障退避重试，永久故障（403/4xx 非 429）立即返回；配额用尽即返（不无脑重试）。
        收拢不重复：委托 engine._http_get（现有逻辑不变）。
        """
        return _eng._http_get(url, **kwargs)

    # ---------- 特殊适配（news 特有） ----------
    def _adapt(self, item):
        """单条新闻条目特殊适配：事件识别（关键词命中 → kw_hit 标记）。

        多源合并去重是批次行为（clean_data 内 _clean_items 完成），单条适配只做
        事件识别 + 格式归一，插在②清洗（clean_data 逐条调 _adapt_item）。
        """
        return _eng._adapt_item(item)
