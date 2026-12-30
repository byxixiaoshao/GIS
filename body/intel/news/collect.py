"""新闻域（S2 试点）· 采集/解析。

从 finance_macro/core_engine.py 迁入 fetch_news / fetch_global_news 实现（新闻域内聚）。
采集辅助（_rss_items/_sina724_items/_jin10_items/_hit/detect_region/_record_health/
_cfg_feeds/DEFAULT_QUERIES/GLOBAL_NEWS_FEEDS）暂委托 core_engine——这些是跨域共享
基础设施，S1 共享层下沉时再迁 _shared/。本模块不反向依赖 monitor 旧大文件（agent_tree/tools_api）。

数据流（本模块职责）：
  抓取（RSS/新浪7x24/金十，_rss_items/_sina724_items/_jin10_items）
    → 清洗（切词剔除逻辑词 or/and/not → _hit 关键词命中）
    → 错误处理（每源 try-except，_record_health 记健康，单源失败不中断）
    → 返回结构 [{title,url,source,published(,region)}]
  去重/暂存/增量/水位线/缓存/证据登记在下游（core_engine/tools_api 入库层），本模块不重复。

对外：fetch_news(keywords, max_per_source) / fetch_global_news(max_per_source)
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor

# 复用 finance_macro 的采集辅助/配置（同项目平级顶层模块，finance_macro 已在 sys.path）
import body.core.data_engine.core_engine as ce

log = logging.getLogger("domains.news")

# 依赖（暂委托 core_engine；随共享层下沉迁 _shared）
_rss_items = ce._rss_items
_sina724_items = ce._sina724_items
_jin10_items = ce._jin10_items
_hit = ce._hit
detect_region = ce.detect_region
_record_health = ce._record_health
_cfg_feeds = ce._cfg_feeds
DEFAULT_QUERIES = ce.DEFAULT_QUERIES
GLOBAL_NEWS_FEEDS = ce.GLOBAL_NEWS_FEEDS


# 关键词切词：逗号/空格/竖线分隔，小写，剔除 "or"/"and"/"not" 等逻辑词。
# 外部传入 "a OR b" 语法时防字面量匹配（只保留真实检索词）。
def _build_terms(keywords):
    terms = [t.strip().lower() for t in re.split(r"[ ,|]+", str(keywords)) if t.strip()]
    return [t for t in terms if t not in ("or", "and", "not")]


def fetch_news(keywords=None, max_per_source=8):
    """客观抓取财经新闻标题，返回 [{title,url,source,published}]。"""
    keywords = keywords or DEFAULT_QUERIES["news"]["keywords"]
    max_per_source = max_per_source or DEFAULT_QUERIES["news"]["max_per_source"]
    # 切词后剔除 "or"/"and" 等逻辑词（_build_terms 保证不混入字面量逻辑词）
    terms = _build_terms(keywords)
    # RSS 源：api.yml [news].feeds 覆盖（sina724 固定保留）；留空用内置默认
    feeds = [("sina724", "新浪财经7x24", None)]
    _mcp = ce._cfg_feeds("news", "feeds")
    if _mcp:
        feeds += [(f.get("kind", "rss"), f.get("name"), f.get("url"))
                  for f in _mcp if isinstance(f, dict) and f.get("url")]
    else:
        feeds += [
            ("rss", "CNBC Economy", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"),
            ("rss", "CNBC Markets", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"),
            ("rss", "MarketWatch", "https://feeds.marketwatch.com/marketwatch/marketpulse/"),
            ("rss", "FXStreet", "https://www.fxstreet.com/rss/news"),
        ]
    # Feed 网络等待互相独立，并发抓取避免单个 MCP stdio 请求串行等待多个
    # 20s×3 重试的慢源；map 保持配置顺序，输出仍稳定可复现。
    def _fetch_feed_filtered(feed):
        """单 feed 抓取+关键词过滤，健康登记；失败 → 空列表（降级不抛）。"""
        kind, name, url = feed
        try:
            if kind == "sina724":
                raw = ce._sina724_items(max_per_source)
            elif kind == "dongcai":
                raw = ce._dongcai_items(url, max_per_source)
            elif kind == "jin10":
                raw = ce._jin10_items(url, max_per_source)
            else:
                raw = ce._rss_items(url, max_per_source)
            # 中文快讯（东财/金十）不按英文 keywords 过滤（否则被默认英文词全滤掉）；
            # 英文 RSS 仍按 keywords 命中过滤。
            if kind in ("dongcai", "jin10"):
                kept = raw
            else:
                kept = [i for i in raw if ce._hit(i["title"], terms)]
            log.info("news %s: 取 %d 命中 %d", name, len(raw), len(kept))
            ce._record_health(name, True)
            return kept
        except Exception as e:
            log.warning("news %s 失败: %s", name, e)
            ce._record_health(name, False, e)
            return []

    with ThreadPoolExecutor(
            max_workers=min(5, max(1, len(feeds))), thread_name_prefix="mcp-news") as pool:
        batches = list(pool.map(_fetch_feed_filtered, feeds))
    return [item for batch in batches for item in batch]


def fetch_global_news(max_per_source=15):
    """全球新闻：海外 RSS（覆盖全球/中东/欧洲）+ 国内全球快讯（新浪7x24/金十）。

    返回 [{title,url,source,published,region}]。region 由 detect_region 按标题内容
    自动打标（US/CN/EU/JP/HK/ME/OT），不写死中美。每源 try-except 不中断。
    与 fetch_news 的区别：fetch_news 按关键词过滤美股/AI 等窄主题；本函数广域取全球头条。
    """
    items = []
    for spec in GLOBAL_NEWS_FEEDS:
        try:
            raw = ce._rss_items(spec["url"], max_per_source)
            for i in raw:
                i["region"] = ce.detect_region(i["title"])
            log.info("global_news %s: 取 %d", spec["name"], len(raw))
            ce._record_health(spec["name"], True)
            items.extend(raw)
        except Exception as e:
            log.warning("global_news %s 失败: %s", spec["name"], e)
            ce._record_health(spec["name"], False, e)
    # 国内全球快讯（本身含全球事件，不做中美过滤，按内容打 region）
    for kind, name, fetcher in (("sina724", "新浪财经7x24", _sina724_items),
                                ("jin10", "金十数据", lambda n: _jin10_items(None, n))):
        try:
            raw = fetcher(max_per_source)
            for i in raw:
                i["region"] = ce.detect_region(i["title"])
            log.info("global_news %s: 取 %d", name, len(raw))
            ce._record_health(name, True)
            items.extend(raw)
        except Exception as e:
            log.warning("global_news %s 失败: %s", name, e)
            ce._record_health(name, False, e)
    return items
