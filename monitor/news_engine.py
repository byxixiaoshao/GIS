#!/usr/bin/env python3
"""新闻抓取引擎：open-news-api + gdelt-client → SQLite news 表。

每 INTERVAL 秒（默认 300s = 5 分钟）执行一轮：
  1) 新闻：按需求用 open_news.search(KEYWORD) 关键词搜索最新标题；
     若返回空（该 IP 对 Google News 受网络限制），回退到可达的 CNBC RSS
     （open_news 依赖的 feedparser）并按同一关键词过滤标题。
  2) tone：gdelt-client 查询同一关键词近 1 小时的平均 tone（timelinetone），
     超时/失败则置空并记录日志。tone 是「批次级」信号，不再逐行覆盖
     news.tone_score（那会让 analyzer 误以为已分析、且给每篇新闻同样的
     情绪值），改存 tone_snapshots 批次表；news.tone_score 仅由 analyzer
     的 LLM 判定填写。
  3) 去重：按 url 与 title 的 hash 去重（任一命中即跳过），写入 SQLite。
任何网络异常：打印日志并继续下一轮，不中断循环。
"""
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time

import feedparser
import pandas as pd
from curl_cffi import requests as creq

try:
    import open_news
except ImportError:  # 缺包时回退多源 RSS，不阻塞采集
    open_news = None
try:
    from gdelt_client import Filters, GdeltClient
except ImportError:
    Filters = GdeltClient = None

import source_health
import server_config
import alerts
import timeutil
import apiconfig

# 代码位于工作区根下一级子目录，data/logs/api.yml/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "news.db")

# 事件检索关键词：统一由 api.yml [news] 管理（留空回落内置默认）
KEYWORD = apiconfig.get("news", "keyword",
                        "gold OR Fed OR inflation OR Nvidia OR Powell OR tariff OR war OR China")
GDELT_KEYWORD = apiconfig.get("news", "gdelt_keyword",
                              "(gold OR Fed OR inflation OR Nvidia OR Powell OR tariff OR war OR China)")
# 事件驱动关键词：不再只盯黄金/股票，而是捕捉公司、央行、地缘等突发核心事件
TERMS = [
    # 核心人物 / 公司（事件驱动重点）
    "nvidia", "jensen huang", "tsmc", "openai", "microsoft", "apple",
    "tesla", "amazon", "meta", "google", "alphabet", "intel", "amd", "qualcomm",
    "micron", "spacex", "xai", "broadcom", "palantir", "oracle",
    # 央行 / 政策 / 宏观
    "federal reserve", "powell", "fed", "ecb", "boj", "boe", "pboc", "央行",
    "rate cut", "rate hike", "interest rate", "inflation", "cpi", "ppi", "pce",
    "gdp", "jobs report", "nonfarm", "payroll", "unemployment", "recession",
    "debt ceiling", "default", "stimulus", "taper", "yield", "treasury",
    # 地缘 / 风险
    "geopolitical", "war", "conflict", "invasion", "sanctions", "tariff",
    "crisis", "escalation", "tension", "iran", "russia", "ukraine", "taiwan",
    # 英德法俄（国家财经）
    "uk", "britain", "london", "germany", "berlin", "bundesbank", "france",
    "paris", "moscow", "英国", "德国", "法国", "俄罗斯", "俄乌", "欧洲央行",
    "china", "opec", "oil price", "crude",
    # 市场通用
    "gold", "xau", "stock", "nasdaq", "dow", "s&p", "equit", "market", "shares",
    "earnings", "etf",
    # A 股 / 中国（中文）
    "涨停", "跌停", "北向", "两融", "融资融券", "主力资金", "板块", "股票", "券商",
    "北交所", "退市", "上证", "沪指", "深证", "创业板", "科创", "沪深", "港股",
    "恒生", "证监会", "人民币", "内需", "资本市场",
    # 就业（中文）
    "就业", "失业", "裁员", "非农", "招聘", "城镇调查失业率",
]
INTERVAL = 300            # 5 分钟
GDELT_TIMEOUT = 30        # gdelt 单次调用超时（秒）
FEED_TIMEOUT = 20         # 单个源请求超时（秒）
FEED_MAX = 40             # 单源单轮最多采集条数（放宽以扩大总量）


def _interval():
    """当前轮询间隔（秒）：改 config.yml 即生效，无需重启。"""
    return server_config.get("news_engine.interval_sec", INTERVAL)


def _feed_max():
    """当前单源采集上限（条）。"""
    return server_config.get("news_engine.feed_max", FEED_MAX)
# 内置默认 RSS 源（api.yml [news].feeds 非空时覆盖；新浪 7x24 / 华尔街见闻固定）
_DEFAULT_RSS_FEEDS = [
    {"kind": "rss", "name": "CNBC Economy",
     "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"},
    {"kind": "rss", "name": "CNBC Markets",
     "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"},
    {"kind": "rss", "name": "CNBC Top News",
     "url": "https://www.cnbc.com/id/100003114/device/rss/rss.html"},
    {"kind": "rss", "name": "MarketWatch MarketPulse",
     "url": "https://feeds.marketwatch.com/marketwatch/marketpulse/"},
    {"kind": "rss", "name": "MarketWatch Top Stories",
     "url": "https://feeds.marketwatch.com/marketwatch/topstories/"},
    {"kind": "rss", "name": "WSJ Markets",
     "url": "https://feeds.a.dj.com/rss/RSSMarketsMain.xml"},
    {"kind": "rss", "name": "Seeking Alpha",
     "url": "https://seekingalpha.com/feed.xml"},
    {"kind": "rss", "name": "FXStreet", "url": "https://www.fxstreet.com/rss/news"},
    {"kind": "rss", "name": "OilPrice",
     "url": "https://oilprice.com/rss/main"},
]


def _news_feeds():
    """RSS 源清单：api.yml [news].feeds 非空则用它，否则内置默认（新浪724/华尔街见闻固定）。"""
    try:
        cfg = apiconfig._load().get("news")
        feeds_cfg = cfg.get("feeds") if isinstance(cfg, dict) else None
        if isinstance(feeds_cfg, list) and feeds_cfg:
            rss = []
            for f in feeds_cfg:
                if not isinstance(f, dict):
                    continue
                rss.append({"kind": f.get("kind", "rss"),
                            "name": f.get("name", "RSS"),
                            "url": f.get("url", ""),
                            "max": f.get("max", _feed_max())})
            return rss if rss else list(_DEFAULT_RSS_FEEDS)
    except Exception:
        pass
    return list(_DEFAULT_RSS_FEEDS)


# 多源聚合（不再「首个命中即返回」）：kind=rss 用 feedparser；kind=sina724 用新浪快讯 JSON
FEEDS = [
    {"kind": "sina724", "name": "新浪财经 7x24", "max": 50},
    {"kind": "wscn", "name": "华尔街见闻 快讯", "max": 40},
    {"kind": "sina_global", "name": "新浪全球财经", "max": 40},
] + _news_feeds()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("news_engine")


# ---------- SQLite ----------

def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("""CREATE TABLE IF NOT EXISTS news (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        url TEXT,
        source TEXT,
        timestamp TEXT,
        tone_score REAL,
        url_hash TEXT,
        title_hash TEXT,
        created_at TEXT,
        kw_hit INTEGER DEFAULT 0
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tone_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tone REAL,
        articles INTEGER,
        created_at TEXT
    )""")
    # A 软过滤：kw_hit 标记列（0/1）。旧库补列；重要性改由 LLM 判定，
    # 词表命中仅作 analyzer 的优先级提示，不再硬丢弃标题。
    _cols = {r[1] for r in conn.execute("PRAGMA table_info(news)")}
    if _cols and "kw_hit" not in _cols:
        conn.execute("ALTER TABLE news ADD COLUMN kw_hit INTEGER DEFAULT 0")
    # 去重：url 或 title 任一 hash 命中即视为重复
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_url ON news(url_hash) "
                 "WHERE url_hash IS NOT NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_title ON news(title_hash)")
    return conn


# ---------- 历史数据时间格式归一化 ----------

def migrate_legacy_times(conn):
    """把历史行的 timestamp/created_at（RFC2822、ISO 带 T 等）归一为
    本地 'YYYY-MM-DD HH:MM:SS'，保证与 datetime('now','localtime',...) 比较
    及前端排序口径一致。每进程只跑一次，分批提交避免长事务；
    无法解析的时间串置 NULL 以免永久重扫。"""
    LIMIT = 500
    for col in ("timestamp", "created_at"):
        while True:
            rows = conn.execute(
                "SELECT id, {c} FROM news WHERE {c} IS NOT NULL "
                "AND {c} NOT LIKE '____-__-__ __:__:__' "
                "LIMIT ?".format(c=col), (LIMIT,)).fetchall()
            if not rows:
                break
            for rid, val in rows:
                norm = timeutil.norm_local(val)
                conn.execute("UPDATE news SET {c}=? WHERE id=?".format(c=col),
                             (norm, rid))
            conn.commit()


# ---------- 新闻获取 ----------

def _hit(title):
    """标题是否命中关键词（英文词用词边界避免 war/warren 误配；中文词用子串）。

    A 改造后不再作为入库的硬门限，仅用于打 kw_hit 标记（优先级提示）。
    """
    t = (title or "").lower()
    for term in TERMS:
        if term.isascii():
            if re.search(r"\b%s\b" % re.escape(term), t):
                return True
        elif term in t:
            return True
    return False


def _sina724_items(limit):
    """新浪财经 7x24 快讯（A 股/中国市场）；非 RSS，直接解析其 JSON 接口。"""
    r = creq.get(str(apiconfig.get("news", "base_url", "https://zhibo.sina.com.cn/api/zhibo/feed")),
                 params={"page": 1, "page_size": max(20, limit), "zhibo_id": 152},
                 headers={"User-Agent": UA,
                          "Referer": apiconfig.get("news", "referer", "https://finance.sina.com.cn/")},
                 impersonate="chrome", timeout=FEED_TIMEOUT)
    items = []
    for it in r.json()["result"]["data"]["feed"]["list"]:
        text = re.sub(r"\s+", " ", (it.get("rich_text") or "").strip())
        if not text:
            continue
        title = re.split(r"。|\n", text)[0][:80]
        items.append({"title": title, "url": (it.get("docurl") or "").strip(),
                      "source": "新浪财经 7x24",
                      "published": (it.get("create_time") or "").strip()})
        if len(items) >= limit:
            break
    return items


def _sina_global_items(limit):
    """新浪全球财经滚动（国际/全球新闻，含英法德俄相关事件的中文报道）。"""
    r = creq.get(str(apiconfig.get("sina", "roll_url", "https://feed.mix.sina.com.cn/api/roll/get")),
                 params={"pageid": 153, "lid": 2516, "num": max(20, limit)},
                 headers={"User-Agent": UA, "Referer": str(apiconfig.get("news", "referer", "https://finance.sina.com.cn/"))},
                 impersonate="chrome", timeout=FEED_TIMEOUT)
    items = []
    for it in (r.json().get("result") or {}).get("data") or []:
        title = re.sub(r"\s+", " ", (it.get("title") or "").strip())
        if not title:
            continue
        ts = it.get("ctime") or ""
        try:
            pub = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
        except (ValueError, TypeError):
            pub = str(ts)
        items.append({"title": title[:120], "url": (it.get("url") or "").strip(),
                      "source": "新浪全球财经", "published": pub})
        if len(items) >= limit:
            break
    return items


def _sina724_page(page, page_size=100):
    """新浪 7x24 单页快讯（翻页用）。返回 [{title,url,source,published}, ...]。"""
    r = creq.get(str(apiconfig.get("news", "base_url", "https://zhibo.sina.com.cn/api/zhibo/feed")),
                 params={"page": page, "page_size": page_size, "zhibo_id": 152},
                 headers={"User-Agent": UA,
                          "Referer": apiconfig.get("news", "referer", "https://finance.sina.com.cn/")},
                 impersonate="chrome", timeout=FEED_TIMEOUT)
    items = []
    for it in r.json()["result"]["data"]["feed"]["list"]:
        text = re.sub(r"\s+", " ", (it.get("rich_text") or "").strip())
        if not text:
            continue
        title = re.split(r"。|\n", text)[0][:80]
        items.append({"title": title, "url": (it.get("docurl") or "").strip(),
                      "source": "新浪财经 7x24",
                      "published": (it.get("create_time") or "").strip()})
    return items


def fetch_sina724_window(days=5, max_pages=120):
    """新浪 7x24 翻页抓取近 days 天快讯（按需加载用）。

    每页 100 条；接口约保留 6 天（page>~100 起返回重复最早数据），
    故最多翻到最早时间 < now-days 或 max_pages 为止。返回 items 列表
    （title/url/source/published），由调用方经 store_articles 入库。
    """
    now = timeutil.now_local()
    # 目标最早时间（本地 'YYYY-MM-DD HH:MM:SS'）
    from datetime import datetime, timedelta
    earliest = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out = []
    seen_ts = set()
    for page in range(1, max_pages + 1):
        try:
            items = _sina724_page(page)
        except Exception as e:
            log.warning("新浪 7x24 第 %d 页抓取失败: %s", page, e)
            break
        if not items:
            break
        # 去重（按 published，同页内的重复跳；跨页重复说明到底了）
        new = 0
        for it in items:
            ts = it["published"]
            if ts in seen_ts:
                continue
            seen_ts.add(ts)
            out.append(it)
            new += 1
        if not new:
            break
        page_earliest = min(it["published"] for it in items)
        if page_earliest < earliest:
            break
    log.info("新浪 7x24 近 %d 天翻页抓取完成：%d 篇（%d 页）", days, len(out), page)
    return out


def _wscn_items(limit):
    """华尔街见闻 全球直播快讯（JSON 非 RSS）；解析在 macro_data.wscn_items
    （与宏观层共用同一 curl_cffi/UA 基建），这里仅做 kw_hit 之前的条目搬运。"""
    try:
        import macro_data
        return macro_data.wscn_items(limit)
    except ImportError:
        return []


def _rss_items(url, limit):
    # 先用 curl_cffi 带 UA 拉正文，再交给 feedparser 解析：
    # 直接 feedparser.parse(url) 会用裸 urllib（无 UA，常被 403）且
    # 对异常响应静默产出 0 条，无法区分「真没新闻」和「请求失败」。
    r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                 timeout=FEED_TIMEOUT)
    d = feedparser.parse(r.content)
    if getattr(d, "bozo", False) and not d.entries:
        raise ValueError("rss 解析失败 bozo=%r" % getattr(d, "bozo", ""))
    feed_src = (d.feed.get("title") or "")[:60]
    items = []
    for e in d.entries:
        title = (e.get("title") or "").strip()
        if not title:
            continue
        items.append({"title": title, "url": (e.get("link") or "").strip(),
                       "source": feed_src,
                       "published": (e.get("published") or e.get("updated") or "").strip()})
        if len(items) >= limit:
            break
    return items


def fetch_feeds():
    """聚合所有配置的源（黄金 + 美股 + A 股），单源失败不影响其他源。"""
    all_items = []
    for spec in FEEDS:
        name, kind, limit = spec["name"], spec["kind"], spec.get("max", _feed_max())
        try:
            raw = (_sina724_items(limit) if kind == "sina724"
                   else _wscn_items(limit) if kind == "wscn"
                   else _sina_global_items(limit) if kind == "sina_global"
                   else _rss_items(spec["url"], limit))
            # A 软过滤：保留全部条目，仅打 kw_hit 标记（不再因词表未命中而丢弃）
            for it in raw:
                it["kw_hit"] = 1 if _hit(it["title"]) else 0
            n_hit = sum(1 for it in raw if it["kw_hit"])
            log.info("%s: 总 %d 篇，命中 %d 篇（其余仍入库，待 LLM 判定）",
                     name, len(raw), n_hit)
            all_items.extend(raw)
            source_health.record("news:" + name, True)
        except Exception as e:
            log.warning("%s 采集失败: %s", name, e)
            source_health.record("news:" + name, False, str(e)[:200])
            alerts.add_alert("news_engine", "%s 采集失败（源限流/封禁/超时）：" % name + str(e)[:60],
                             "warn")
    return all_items


def fetch_news():
    """返回 [{title,url,source,published}, ...]；失败返回 []。"""
    if open_news is not None:
        try:
            arts = open_news.search(KEYWORD, time_limit="d", max_results=60)
            if arts:
                log.info("open_news.search 取到 %d 篇", len(arts))
                return arts
            log.info("open_news.search 返回空（Google News 受限于该 IP），回退多源 RSS 聚合")
        except Exception as e:
            log.warning("open_news.search 失败: %s", e)
    try:
        return fetch_feeds()
    except Exception as e:
        log.warning("多源聚合失败: %s", e)
    return []


# ---------- 查询（供 WebUI，全文不限量） ----------

# 搜索同义扩展：新闻标题常用简称（智驾），把用户习惯说法映射到标题实际用词。
_SEARCH_SYNONYMS = {
    "智能驾驶": "智驾",
    "智能辅助驾驶": "智驾",
    "智能领航辅助": "智驾",
}
# 数词+量词前缀（如「五家」「三家」）在标题检索中无区分度，去前缀。
_NUM_PREFIX_RE = re.compile(r"^[一二三四五六七八九十百千万两0-9]+(家|个|类)")
# 无空格粘连词（如「车企收费」）在尾词处拆成「前缀 + 动作词」两组 AND。
_SPLIT_TAIL = ("收费", "涨价", "降价", "上市", "发布", "宣布", "获批", "量产", "回购", "大涨", "大跌")


def _part_groups(part):
    """返回单个词片段的同义组列表（可能因尾词拆分为多组）。"""
    for tail in _SPLIT_TAIL:
        if len(part) > len(tail) and part.endswith(tail):
            pre = part[:-len(tail)]
            if len(pre) >= 2:
                return _part_groups(pre) + [[tail]]
    # 归一：原词 + 去数词前缀 + 同义子串替换（同组内 OR）。
    g = [part]
    stripped = _NUM_PREFIX_RE.sub("", part)
    if stripped and stripped not in g:
        g.append(stripped)
    for src, tgt in _SEARCH_SYNONYMS.items():
        if src in part:
            alt = part.replace(src, tgt)
            if alt not in g:
                g.append(alt)
    return [g]


def _search_groups(keyword):
    """把关键词拆词并做同义/数词归一，返回同义组列表（组内 OR、组间 AND）。"""
    raw = (keyword or "").strip()
    if not raw:
        return []
    groups = []
    for part in re.split(r"[\s,，、;；/|]+", raw):
        part = part.strip()
        if part:
            groups.extend(_part_groups(part))
    # 同义组去重（如「智驾 智能驾驶」拆出两个同组，合并）。
    dedup, seen = [], set()
    for g in groups:
        key = frozenset(g)
        if key not in seen:
            seen.add(key)
            dedup.append(g)
    return dedup


def search_news(keyword, limit=1000):
    """全文搜索新闻标题（LIKE，查全表不设低限）。关键词拆词+同义扩展，
    同义组内 OR、组间 AND；返回与 load_news 同结构的行。"""
    conn = get_conn()
    try:
        groups = _search_groups(keyword)
        if not groups:
            return []
        clauses = " AND ".join(
            "(" + " OR ".join(["title LIKE ?"] * len(g)) + ")" for g in groups)
        params = ["%" + t + "%" for g in groups for t in g] + [int(limit)]
        return conn.execute(
            "SELECT title, url, source, timestamp, tone_score FROM news "
            "WHERE " + clauses + " ORDER BY timestamp DESC, id DESC LIMIT ?",
            params).fetchall()
    finally:
        conn.close()


def latest_news(limit=400):
    """最新新闻（默认取较大量，避免漏掉近期内容）。"""
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT title, url, source, timestamp, tone_score "
            "FROM news ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()


# ---------- tone（gdelt-client） ----------

def _gdelt_tone():
    if GdeltClient is None or Filters is None:
        log.info("gdelt_client 不可用，本轮 tone 置空")
        return None
    gd = GdeltClient()
    tl = gd.timeline_search("timelinetone",
                            Filters(keyword=GDELT_KEYWORD, timespan="1h"))
    if tl is None or tl.empty:
        log.warning("gdelt timelinetone 返回空")
        return None
    val_col = [c for c in tl.columns if c.lower() != "datetime"][0]
    vals = pd.to_numeric(tl[val_col], errors="coerce").dropna()
    return float(vals.mean()) if len(vals) else None


def fetch_tone():
    result = {"tone": None}

    def target():
        try:
            result["tone"] = _gdelt_tone()
        except Exception as e:
            log.warning("gdelt tone 失败: %s", e)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout=GDELT_TIMEOUT)
    if t.is_alive():
        log.warning("gdelt tone 超时(%ss)，本轮 tone 置空", GDELT_TIMEOUT)
    return result["tone"]


# ---------- 入库 ----------

def store_articles(conn, articles, tone):
    """入库新闻并记录批次 tone 快照。

    tone 是 GDELT 对「整批关键词」近 1 小时的平均情绪，属于批次级信号：
    写入 tone_snapshots 一行，而不是覆盖每篇新闻的 tone_score——
    逐行覆盖会让 analyzer 的 fetch_pending（tone IS NULL）永远取不到
    待分析新闻，且给每篇展示同一情绪值，误导用户。
    """
    inserted = 0
    now = timeutil.now_local()
    for a in articles:
        title = (a.get("title") or "").strip()
        url = (a.get("url") or "").strip()
        if not title:
            continue
        url_hash = hashlib.md5(url.encode()).hexdigest() if url else None
        title_hash = hashlib.md5(title.encode()).hexdigest()
        source = (a.get("source") or "").strip()
        ts = timeutil.norm_local(
            a.get("published") or a.get("timestamp")) or now
        # kw_hit：fetch_feeds 已打标；open_news 路径未打标，此处统一按词表补算
        kw = a.get("kw_hit")
        if kw is None:
            kw = 1 if _hit(title) else 0
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO news "
                "(title,url,source,timestamp,tone_score,url_hash,title_hash,"
                "created_at,kw_hit) VALUES (?,?,?,?,?,?,?,?,?)",
                (title, url, source, ts, None, url_hash, title_hash, now,
                 int(kw)))
            inserted += cur.rowcount
        except Exception as e:
            log.warning("插入失败: %s", e)
    if tone is not None or articles:
        conn.execute(
            "INSERT INTO tone_snapshots (tone, articles, created_at) "
            "VALUES (?,?,?)", (tone, len(articles), now))
    conn.commit()
    return inserted


def ensure_recent_days(days=5, min_count=200):
    """确保库里近 days 天有足够新闻（按需加载：不足则新浪 7x24 翻页补足）。

    返回 {"had": 库中近 days 天条数, "fetched": 本次翻页抓取条数,
          "inserted": 实际入库新增条数}。
    """
    from datetime import datetime, timedelta
    earliest = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    try:
        migrate_legacy_times(conn)
        had = conn.execute(
            "SELECT COUNT(*) FROM news WHERE timestamp >= ?", (earliest,)).fetchone()[0]
        if had >= min_count:
            return {"had": had, "fetched": 0, "inserted": 0}
        items = fetch_sina724_window(days=days)
        inserted = store_articles(conn, items, None)
        return {"had": had, "fetched": len(items), "inserted": inserted}
    finally:
        conn.close()


# ---------- 主循环 ----------

def run_cycle():
    conn = get_conn()
    migrate_legacy_times(conn)
    tone = fetch_tone()
    articles = fetch_news()
    n = store_articles(conn, articles, tone)
    log.info("本轮完成: 新闻 %d 篇，新增 %d 条，tone=%s",
             len(articles), n,
             "%.3f" % tone if tone is not None else "空")
    conn.close()


def main():
    log.info("news_engine 启动，关键词=%r，每 %s 秒一轮", KEYWORD, _interval())
    while True:
        try:
            run_cycle()
        except Exception as e:
            log.error("本轮异常（继续）: %s", e)
            alerts.add_alert("news_engine",
                           "本轮异常（可能限流/IP 封禁），已跳过继续：" + alerts.hint(e), "warn")
        time.sleep(_interval())


if __name__ == "__main__":
    main()
