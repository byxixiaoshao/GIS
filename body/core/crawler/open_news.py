"""open_news 本地实现：Google News RSS 关键词搜索（替代原 pip 包，接口一致）。

news_engine 用法：open_news.search(KEYWORD, time_limit="d", max_results=60)
返回 [{title,url,source,published}, ...]；原包在本仓库与 Windows 环境均缺失，
故按同一调用面提供本地实现。IP 对 Google News 受限时返回空列表，由调用方回退。
"""
import logging
import re
from urllib.parse import quote

from body.utils import apiconfig
from curl_cffi import requests as creq

log = logging.getLogger("open_news")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

# time_limit -> Google News RSS 的 when: 参数
_SPAN = {"h": "1h", "d": "1d", "w": "7d", "m": "1m", "y": "1y"}


def search(keyword, time_limit=None, max_results=60, timeout=20):
    """Google News RSS 搜索。失败/零结果返回 []，绝不抛出（调用方有回退链）。"""
    q = str(keyword or "").strip()
    if not q:
        return []
    if time_limit and time_limit in _SPAN:
        q = "%s when:%s" % (q, _SPAN[time_limit])
    url = (str(apiconfig.get("news", "google_rss_url",
            "https://news.google.com/rss/search?q=%s&hl=en-US&gl=US&ceid=US:en")) % quote(q))
    try:
        r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                     timeout=timeout)
        if r.status_code != 200 or not r.content:
            log.info("google news rss HTTP %s", r.status_code)
            return []
        import feedparser
        d = feedparser.parse(r.content)
    except Exception as e:
        log.info("google news rss 失败: %s", e)
        return []
    out = []
    for e in d.entries:
        title = (e.get("title") or "").strip()
        if not title:
            continue
        link = (e.get("link") or "").strip()
        source = (e.get("source") or {}).get("title", "") if e.get("source") else ""
        out.append({"title": re.sub(r"\s+", " ", title),
                    "url": link, "source": (source or "Google News")[:60],
                    "published": (e.get("published") or "").strip()})
        if len(out) >= max_results:
            break
    return out
