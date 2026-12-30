#!/usr/bin/env python3
# news.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
import datetime
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
import feedparser
from curl_cffi import requests as creq
log = logging.getLogger("core_engine")
from .config import REGION_KEYWORDS
from .config import _cfg_feeds
from .config import UA
from .config import TIMEOUT
from .config import HDR
from .config import _cfg_get
from .config import log


def detect_region(title, summary=""):
    """按标题/摘要内容推断地域标签，返回 US/CN/EU/JP/HK/ME/OT 之一。

    纯确定性关键词命中（英文词边界、中文子串），无 LLM、不伪造；
    无命中归 OT。供新闻与政策入库时统一打 region 标。
    """
    text = ("%s %s" % (title or "", summary or "")).lower()
    for region, kws in REGION_KEYWORDS.items():
        for kw in kws:
            k = kw.lower()
            if not k.strip():
                continue
            if k.isascii():
                if re.search(r"\b%s\b" % re.escape(k.strip()), text):
                    return region
            elif k in text:
                return region
    return "OT"

POLICY_SOURCES = [
    # === 官方政策源（用户要求：政策只来自官方平台，剔除新闻聚合源）===
    # 海外央行/官方 RSS（直连可达）
    {"kind": "rss", "name": "美联储-货币政策新闻", "home": "US",
     "url": "https://www.federalreserve.gov/feeds/press_monetary.xml"},
    # 美联储全部新闻（FOMC 决议/会议纪要/监管发布），US 官方全量入口
    {"kind": "rss", "name": "美联储-全部新闻", "home": "US",
     "url": "https://www.federalreserve.gov/feeds/press_all.xml"},
    # 美国财政部官方公告（新闻页按年分片 JSON，非 RSS；制裁/关税/部长讲话）
    {"kind": "us_treasury", "name": "美国财政部-公告", "home": "US"},
    {"kind": "rss", "name": "欧洲央行-新闻发布", "home": "EU",
     "url": "https://www.ecb.europa.eu/rss/press.html"},
    {"kind": "rss", "name": "日本央行-动态", "home": "JP",
     "url": "https://www.boj.or.jp/en/rss/whatsnew.xml"},
    {"kind": "rss", "name": "欧委会-Presscorner", "home": "EU",
     "url": "https://ec.europa.eu/commission/presscorner/api/rss?lang=en"},
    # 国内部委官网（服务端渲染 HTML，本容器实测可直连）
    {"kind": "govcn", "name": "央行-新闻发布", "home": "CN",
     "url": "http://www.pbc.gov.cn/goutongjiaoliu/113456/113469/index.html",
     "referer": "http://www.pbc.gov.cn/"},
    {"kind": "govcn", "name": "央行-公开市场操作", "home": "CN",
     "url": "http://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125431/125475/index.html",
     "referer": "http://www.pbc.gov.cn/"},
    {"kind": "govcn", "name": "财政部-政策发布", "home": "CN",
     "url": "https://www.mof.gov.cn/zhengwuxinxi/zhengcefabu/",
     "referer": "https://www.mof.gov.cn/"},
    # 中国国家会议/政策主渠道（官方平台，直连抓取）：
    # 中国政府网政策文件库（中办/国办文件、国务院会议）、新华社时政
    # （政治局/中央经济工作/两会）、国家发改委（政策/会议）、农业农村部（涉农）。
    {"kind": "govcn", "name": "中国政府网-政策文件库", "home": "CN",
     "url": "https://www.gov.cn/zhengce/", "referer": "https://www.gov.cn/"},
    {"kind": "govcn", "name": "新华社-时政", "home": "CN",
     "url": "https://www.news.cn/politics/", "referer": "https://www.news.cn/"},
    {"kind": "govcn", "name": "国家发改委-新闻动态", "home": "CN",
     "url": "https://www.ndrc.gov.cn/xwdt/", "referer": "https://www.ndrc.gov.cn/"},
    {"kind": "govcn", "name": "农业农村部-要闻", "home": "CN",
     "url": "https://www.moa.gov.cn/", "referer": "https://www.moa.gov.cn/"},
]

GLOBAL_NEWS_FEEDS = [
    {"kind": "rss", "name": "CNBC-World",
     "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362"},
    {"kind": "rss", "name": "RT-World", "url": "https://www.rt.com/rss/news/"},
    {"kind": "rss", "name": "JerusalemPost", "url": "https://www.jpost.com/rss/rssfeedsfrontpage.aspx"},
    {"kind": "rss", "name": "NPR-World", "url": "https://feeds.npr.org/1004/rss.xml"},
    {"kind": "rss", "name": "Xinhua-China", "url": "https://www.news.cn/english/rss/chinarss.xml"},
]

def _apply_feeds_override(base_list, source, field):
    """用 api.yml [source].field（list[dict]，按 name 匹配 url）覆盖内置源清单 url。

    返回覆盖后的清单；api.yml 未配置或字段非 list 时原样返回。覆盖项按 name
    匹配，仅改 url，保留 kind/home 等内置字段，避免为每个源重复写全量结构。
    """
    overrides = _cfg_feeds(source, field)
    if not overrides:
        return base_list
    by_name = {o.get("name"): o.get("url") for o in overrides if isinstance(o, dict)}
    out = []
    for spec in base_list:
        s = dict(spec)
        if s.get("name") in by_name and by_name[s["name"]]:
            s["url"] = by_name[s["name"]]
        out.append(s)
    return out

POLICY_SOURCES = _apply_feeds_override(POLICY_SOURCES, "news", "policy_feeds")

GLOBAL_NEWS_FEEDS = _apply_feeds_override(GLOBAL_NEWS_FEEDS, "news", "global_feeds")

def fetch_news(keywords=None, max_per_source=8):
    """客观抓取财经新闻标题（实现迁 monitor/domains/news/collect.py，S2 新闻域试点）。"""
    from body.intel.news.collect import fetch_news as _f
    return _f(keywords=keywords, max_per_source=max_per_source)

def fetch_policy_events(keywords=None, hours=None, max_per_source=None):
    """fetch_policy_events（实现迁 monitor/domains/policy/collect.py，功能域拆分）。"""
    from body.intel.policy.collect import fetch_policy_events as _f
    return _f(keywords=keywords, hours=hours, max_per_source=max_per_source)

def fetch_global_news(max_per_source=15):
    """全球新闻（实现迁 monitor/domains/news/collect.py，S2 新闻域试点）。"""
    from body.intel.news.collect import fetch_global_news as _f
    return _f(max_per_source=max_per_source)

SENSITIVE_MAP_CN = {
    "战争": "地缘摩擦", "开战": "地缘摩擦", "交战": "地缘摩擦",
    "流血": "宏观风险冲击", "死亡": "宏观风险冲击", "伤亡": "宏观风险冲击",
    "导弹": "突发事件", "空袭": "突发事件", "袭击": "突发事件",
}

SENSITIVE_MAP_EN = {
    "war": "geopolitical friction",
    "bloodshed": "macro risk shock",
    "casualty": "macro risk shock", "casualties": "macro risk shock",
}

GEOPOLITICAL_KEYWORDS_EN = ["war", "sanction", "conflict", "military"]

GEOPOLITICAL_KEYWORDS_CN = ["制裁", "冲突", "军演"]

GEO_WEIGHT = {          # 地缘语义强度权重：命中多词取最大，不叠加
    "war": 1.0, "军演": 1.0, "military": 0.8,
    "sanction": 0.7, "制裁": 0.7, "conflict": 0.5, "冲突": 0.5,
}

GEO_SOURCE_CAP = 0.4    # 单源贡献不超过加权强度 40%，防单一源刷量主导指数

GEO_RATE_REF = 0.02     # 参考命中率：2% 视为「命中率」分量满

GEO_EVENT_REF = 100     # log 参考事件数（去重加权后）

RISK_SCORE_SATURATION = 15
GEO_W_RATE, GEO_W_EVENT = 0.5, 0.5   # 保留旧常量名（旧线性口径，新逻辑不再使用）

def sanitize_news(text):
    """把新闻标题/摘要里的敏感硬词替换为中性金融术语，返回脱敏后的文本。

    中文用 str.replace 逐词替换；英文用词边界正则（避免 casualty→shocky 这类
    子串误伤）。保证送入国内 LLM 的文本不含会报 400 的硬词。
    """
    out = str(text or "")
    for bad, good in SENSITIVE_MAP_CN.items():
        out = out.replace(bad, good)
    for bad, good in SENSITIVE_MAP_EN.items():
        out = re.sub(r"\b%s\b" % re.escape(bad), good, out, flags=re.IGNORECASE)
    return out

def _geo_weight(title_lower):
    """单条新闻的地缘语义权重：命中多词取最大，未命中返回 0。

    英文词用词边界且容忍常见复数（sanctions/conflicts/wars，如 \bsanctions?\b）；
    中文词用子串（与 _hit_geo 一致）。
    """
    best = 0.0
    for kw, w in GEO_WEIGHT.items():
        hit = (re.search(r"\b%s(?:s)?\b" % re.escape(kw), title_lower)
               if kw.isascii() else kw in title_lower)
        if hit and w > best:
            best = w
    return best

def _geo_cluster_key(title):
    """同事件去重簇键：标题归一化（去非字母数字）后取前 40 字。

    同一事件被多源报道时标题高度相似，用此键归并为 1 个事件，避免重复计数。
    """
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", (title or "").lower())[:40]

def calculate_geopolitical_risk(hours=24, db_path=None, detail_limit=8):
    """calculate_geopolitical_risk（实现迁 monitor/domains/geo/collect.py，功能域拆分）。"""
    from body.intel.geo.collect import calculate_geopolitical_risk as _f
    return _f(hours=hours, db_path=db_path, detail_limit=detail_limit)

def _hit_geo(title_lower):
    """单条新闻标题是否命中地缘风险关键词（英文词边界容忍复数、中文子串）。"""
    for kw in GEOPOLITICAL_KEYWORDS_EN:
        if re.search(r"\b%s(?:s)?\b" % re.escape(kw), title_lower):
            return True
    for kw in GEOPOLITICAL_KEYWORDS_CN:
        if kw in title_lower:
            return True
    return False

def _rss_items(url, limit):
    """curl_cffi 拉 RSS 正文 + feedparser 解析（裸 feedparser 会用无 UA 的
    urllib，常被 403，且对异常响应静默产出 0 条）。

    海外源（federalreserve.gov / ecb / boj 等）偶发连接被对端重置（curl 56，GFW/对方反爬），
    故对**网络异常**有限退避重试（共 3 次，2s/5s）；解析失败（bozo）不重试（数据问题，重试无益）。
    """
    import time as _t
    r = None
    last_err = None
    for attempt in range(3):
        try:
            r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                          timeout=TIMEOUT)
            last_err = None
            break
        except Exception as e:
            last_err = e
            if attempt < 2:
                _t.sleep((2, 5)[attempt])
    if last_err is not None:
        raise last_err
    d = feedparser.parse(r.content)
    if getattr(d, "bozo", False) and not d.entries:
        raise ValueError("rss 解析失败 bozo=%r" % getattr(d, "bozo", ""))
    src = (d.feed.get("title") or url)[:40]
    out = []
    for e in d.entries:
        title = (e.get("title") or "").strip()
        if not title:
            continue
        out.append({"title": title, "url": (e.get("link") or "").strip(),
                    "source": src,
                    "published": (e.get("published") or e.get("updated") or "").strip()})
        if len(out) >= limit:
            break
    return out

def _sina724_items(limit):
    """新浪财经 7x24 快讯（国内政策/市场，非 RSS，解析 JSON）。"""
    r = creq.get(str(_cfg_get("news", "base_url", "https://zhibo.sina.com.cn/api/zhibo/feed")),
                 params={"page": 1, "page_size": 20, "zhibo_id": 152},
                 headers=HDR, impersonate="chrome", timeout=TIMEOUT)
    out = []
    for it in r.json()["result"]["data"]["feed"]["list"]:
        text = re.sub(r"\s+", " ", (it.get("rich_text") or "").strip())
        if not text:
            continue
        out.append({"title": re.split(r"。|\n", text)[0][:90],
                    "url": (it.get("docurl") or "").strip(),
                    "source": "新浪财经7x24",
                    "published": (it.get("create_time") or "").strip()})
        if len(out) >= limit:
            break
    return out

def _jin10_items(url=None, limit=25):
    """金十快讯（国内/全球宏观政策快讯，解析 JSONP）。

    url 显式传（feed 配置）时用之；留空回退 api.yml [news].jin10_url。
    """
    url = url or str(_cfg_get("news", "jin10_url", "https://www.jin10.com/flash_newest.js"))
    r = creq.get(url,
                 headers={"User-Agent": UA, "Referer": str(_cfg_get("news", "jin10_home_url", "https://www.jin10.com/"))},
                 impersonate="chrome", timeout=TIMEOUT)
    txt = r.text
    m = re.search(r"\[.*\]", txt, re.S)  # 去掉 JSONP 包裹
    if not m:
        return []
    data = json.loads(m.group(0))
    out = []
    for it in data:
        payload = it.get("data") or {}
        content = payload.get("content") or payload.get("title") or ""
        content = re.sub(r"<[^>]+>", "", content).strip()  # 去 HTML 标签
        content = re.sub(r"\s+", " ", content)
        if not content:
            continue
        out.append({"title": content[:90],
                    "url": it.get("uri") or "",
                    "source": "金十数据",
                    "published": (it.get("time") or "").strip(),
                    "important": int(it.get("important") or 0)})
        if len(out) >= limit:
            break
    return out

def _dongcai_items(url, limit=20):
    """东财 7x24 快讯（国内宏观/市场快讯，JSON 无反爬，UA 即可）。

    url 来自 api.yml [news].feeds 的 dongcai 条目。返回 [{title,url,source,published}]；
    title 取 title，空则用 summary 前 50 字（去 HTML）；JSON 结构异常 → 空列表（fail-closed）。
    """
    try:
        r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome", timeout=TIMEOUT)
        data = r.json()
        items = (data.get("data") or {}).get("fastNewsList") or []
    except Exception as e:
        log = logging.getLogger("core_engine")
        log.warning("dongcai 快讯拉取/解析失败: %s", e)
        return []
    out = []
    for it in items:
        title = (it.get("title") or "").strip()
        if not title:
            summary = re.sub(r"<[^>]+>", "", it.get("summary") or "")
            summary = re.sub(r"\s+", " ", summary).strip()
            title = summary[:50].strip()
        if not title:
            continue
        out.append({"title": title,
                    "url": "",
                    "source": "东财快讯",
                    "published": (it.get("showTime") or "").strip()})
        if len(out) >= limit:
            break
    return out

def _us_treasury_items(limit=25):
    """美国财政部官方公告（home.treasury.gov 新闻数据分片）。

    财政部新闻页用 manifest.json + 按年分片 JSON（shards），非 RSS。
    拉 manifest 取覆盖当前年的分片（如 2026-2023），解析 items（date/datetime/
    title/url）；分片内已按时间倒序，取前 limit 条即最近公告。
    返回 [{title,url,source,published}]；manifest 无当前年分片时抛异常记 health。
    """
    base = str(_cfg_get("policy", "treasury_url", "https://home.treasury.gov"))
    r = creq.get(base + "/news-data/press-releases/manifest.json",
                 headers={"User-Agent": UA}, impersonate="chrome", timeout=TIMEOUT)
    shards = (r.json() or {}).get("shards") or []
    year = int(datetime.datetime.now().strftime("%Y"))
    shard = next((s for s in shards if s.get("endYear") == year), None)
    if shard is None:
        raise ValueError("财政部 manifest 无覆盖 %d 年的分片" % year)
    r2 = creq.get(base + shard["path"], headers={"User-Agent": UA},
                  impersonate="chrome", timeout=TIMEOUT)
    items = (r2.json() or {}).get("items") or []
    out = []
    for it in items:
        title = (it.get("title") or "").strip()
        url = (it.get("url") or "").strip()
        if not title:
            continue
        if url and not url.startswith("http"):
            url = base + url
        out.append({"title": title[:120], "url": url,
                    "source": "美国财政部-公告",
                    "published": (it.get("datetime") or it.get("date") or "").strip()})
        if len(out) >= limit:
            break
    return out

def _govcn_items(url, source_name, referer=None, limit=30):
    """官方部委政策列表抓取（服务端渲染 HTML，非 JS 壳）。

    解析 <a href=".../20261208xxx/index.html" title="标题"> 结构（央行/财政部等官网
    列表页统一模式），从 href 提取 YYYYMMDD 日期作 published。返回
    [{title,url,source,published}]；抓取或解析失败抛异常由调用方记 health。
    """
    hdrs = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if referer:
        hdrs["Referer"] = referer
    out = []
    # 官方部委对连续请求常限流返回空列表（HTTP 200 但无条目）：
    # 解析为空时退避重试一次，仍空才抛异常（记 health）。
    for attempt in range(2):
        r = creq.get(url, headers=hdrs, impersonate="chrome", timeout=TIMEOUT)
        html = r.text
        out = _parse_govcn_list(html, source_name, base_url=url)
        if out:
            break
        if attempt == 0:
            import time as _t
            _t.sleep(3)
    if not out:
        raise ValueError("官方列表解析为空（页面限流或结构变化）：%d字节" % len(html))
    return out[:limit]

PAGE_NOISE_RE = re.compile(
    r"京公网安备|备案|ICP|版权所有|网站地图|无障碍| aides|帮助中心|联系我们|"
    r"主辦|主办|站点地图|违法和不良信息举报")

def _parse_govcn_list(html, source_name, base_url=""):
    """解析官方部委列表 HTML：<a href=".../(20d{6})...">标题</a>。

    兼容两种官网列表模式：
      - 央行：<a href=".../20261208xxx/index.html" title="...">；
      - 财政部：<a href="http://nys.mof.gov.cn/.../202611/t20261124_4005326.htm">。
    从 href 提取 YYYYMMDD 作 published（非法日期如备案号数字串解析出的
    「2020-20-00」直接丢弃）；title 优先取 title 属性，缺失取锚文本；
    相对链接用 base_url 的 origin 补全（此前硬编码 www.gov.cn，
    央行链接会被拼错域名）。
    """
    origin = ""
    if base_url:
        om = re.match(r"(https?://[^/]+)", base_url)
        origin = om.group(1) if om else ""
    out = []
    # 兼容两种日期来源：href 内嵌 8 位日期（央行/财政部），或链接后紧邻
    # <span>YYYY-MM-DD</span>（中国政府网政策文件库：./202612/content_*.htm）。
    for m in re.finditer(
            r'<a([^>]*href=["\'][^"\']+["\'][^>]*)>(.*?)</a>(?:\s*<span>\s*(\d{4}-\d{2}-\d{2})\s*</span>)?',
            html, re.S):
        attrs = m.group(1)          # <a ...> 开标签属性（含 href / title）
        seg = m.group(2)            # 锚文本
        span_date = m.group(3)      # 可选：链接后 <span>YYYY-MM-DD</span>
        href = re.search(r'href=["\']([^"\']+)["\']', attrs)
        href = href.group(1) if href else ""
        tm = re.search(r'title=["\']([^"\']+)', attrs)
        if tm:
            title = tm.group(1).strip()
        else:
            title = re.sub(r"<[^>]+>", "", seg).strip()
        title = re.sub(r"\s+", " ", title)
        if not title or PAGE_NOISE_RE.search(title):
            continue
        dm = re.search(r"(20\d{6})", href)
        # 纯日期锚文本（如导航/分页“20261124”）无标题语义，跳过
        if not title or re.fullmatch(r"20\d{6}", title):
            continue
        # 日期：优先 href 8 位，其次紧邻 span 的 YYYY-MM-DD
        published = ""
        if dm:
            ds = dm.group(1)
            try:
                datetime.datetime.strptime(ds, "%Y%m%d")  # 非法日期（噪音数字串）跳过
                published = "%s-%s-%s" % (ds[:4], ds[4:6], ds[6:8])
            except ValueError:
                published = ""
        if not published and span_date:
            published = span_date
        if not published:
            continue
        if not href.startswith("http"):
            if href.startswith("./"):
                # 相对链接（中国政府网：./202612/content_*.htm）→ 按 base_url 解析
                if base_url:
                    # base_url 是目录路径（.../zhengce/）→ ./xxx = base_url + xxx
                    href = base_url.rstrip("/") + "/" + href[2:]
                elif origin:
                    href = origin + href[1:]
                else:
                    href = str(_cfg_get("policy", "gov_url", "https://www.gov.cn")) + href[1:]
            elif href.startswith("/"):
                if origin:
                    href = origin + href
                else:
                    href = str(_cfg_get("policy", "gov_url", "https://www.gov.cn")) + href
        out.append({"title": title[:100], "url": href.strip(),
                    "source": source_name, "published": published})
    # 近期优先（旧导航/侧边栏链接常排前，会挤出近期会议/政策条目）：
    # 有日期的按 published 降序，无日期排在最后。
    out.sort(key=lambda x: x.get("published", ""), reverse=True)
    return out

def _hit(title, terms):
    """客观关键词命中：英文词用词边界，中文词用子串。"""
    t = (title or "").lower()
    for term in terms:
        term = term.strip()
        if not term:
            continue
        if term.isascii():
            if re.search(r"\b%s\b" % re.escape(term), t):
                return True
        elif term in t:
            return True
    return False

def _parse_dt(s):
    """尽力解析时间字符串为本地 naive 时刻，失败返回 None。

    RFC2822（GMT/EST 等）与 ISO8601（Z / +08:00）带时区的串一律 astimezone()
    转本地后再去 tzinfo——否则 UTC 墙钟被当作本地时间，与 cutoff 比较会差
    时区偏移（东八区下 RSS 条目看起来早了 8 小时，24h 窗口被错误收窄）。
    """
    if not s:
        return None
    s = str(s).strip()
    fmts = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
            "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S GMT",
            "%Y年%m月%d日 %H:%M", "%Y-%m-%dT%H:%M:%S"]
    for f in fmts:
        try:
            dt = datetime.datetime.strptime(s, f)
            return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            continue
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None
