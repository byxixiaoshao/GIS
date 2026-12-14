#!/usr/bin/env python3
"""core_engine.py — 统一数据层：各域（新闻/股市/黄金/基金/政策）独立查询参数 + 抓取。

设计原则：
  - 数据层只做**客观抓取**，不做任何推测或评价；解读交给 sub_agents 的
    AI 层（默认关闭，由 --ai-summary 显式开启）。
  - 每个域有独立的查询参数（DEFAULT_QUERIES），可被 CLI 覆盖。
  - 每个源失败仅记录并跳过，不影响其他源。

政策源说明（本容器实测）：
  官方平台（用户要求：政策只来自官方，剔除新闻聚合源）：
    海外：美联储 press_monetary、ECB press、BOJ whatsnew、欧委会 Presscorner RSS 均可直连。
        路透社(经 Google News)、半岛电视台、RSSHub-中国政府网 在本网络被墙(超时)；
        美联储 press_all / BOJ press 为 404，已改用同站可达源。
    国内：央行新闻发布/公开市场操作、财政部政策发布官网为服务端渲染 HTML，
        实测可直连解析（<a href=.../YYYYMMDD/index.html title=...>），故直接用官方源；
        央行官网此前误判为 JS 壳不可直连，实际可达（见 _govcn_items）。
        发改委(54B 限流/空)、金监局(Angular 模板)、中国政府网政策库(403/JS) 不可直连，
        暂不接入。

"""
import datetime
import json
import logging
import os
import re
import sqlite3
import time
import threading

import feedparser
from curl_cffi import requests as creq

log = logging.getLogger("core_engine")

# 本模块位于工作区根下一级子目录 finance_macro/，data/ 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NEWS_DB = os.path.join(ROOT, "data", "news.db")

# 源健康登记（monitor/source_health.py）。core_engine 在 finance_macro/ 下，
# monitor/ 未必在 sys.path，故按路径惰性加载；登记为尽力而为，失败不影响抓取。
def _record_health(source, ok, reason=""):
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "monitor", "source_health.py")
        if not os.path.exists(_p):
            return
        _spec = _ilu.spec_from_file_location("_source_health", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _mod.record(source, ok, reason)
    except Exception:
        pass

def _apiconfig():
    """惰性加载 monitor/apiconfig（接口 URL 统一走 api.yml，MCP 子进程只把 finance_macro/ 加入 sys.path）。"""
    import sys
    mon = os.path.join(ROOT, "monitor")
    if mon not in sys.path:
        sys.path.insert(0, mon)
    import apiconfig
    return apiconfig


def _cfg_get(source, field, default=""):
    """读 api.yml [source].field（惰性加载 monitor/apiconfig.py）。

    core_engine 在 finance_macro/ 下，monitor/ 未必在 sys.path，按路径加载。
    api.yml 缺失/字段空时回落默认；仅用于源 URL 等可配置项。
    """
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "monitor", "apiconfig.py")
        if not os.path.exists(_p):
            return default
        _spec = _ilu.spec_from_file_location("_apiconfig", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        return _mod.get(source, field, default)
    except Exception:
        return default


def _cfg_feeds(source, field):
    """读 api.yml [source].field 为 list[dict]（源清单覆盖）；非 list 返回 None。"""
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "monitor", "apiconfig.py")
        if not os.path.exists(_p):
            return None
        _spec = _ilu.spec_from_file_location("_apiconfig", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        cfg = _mod._load().get(source)
        v = cfg.get(field) if isinstance(cfg, dict) else None
        return v if isinstance(v, list) else None
    except Exception:
        return None


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
HDR = {"User-Agent": UA, "Referer": _cfg_get("sina", "referer", "https://finance.sina.com.cn/")}
TIMEOUT = 20

# ---------------- 各域默认查询参数 ----------------

DEFAULT_QUERIES = {
    # 新闻：关键词 + 单源上限（空格分隔多词，任一命中即可；不要用 OR——
    # 旧写法按分隔符切词后会产生字面量 "or" 词，导致含 or 的标题全放行）
    "news": {
        "keywords": ("gold Fed inflation Nvidia Powell tariff war China"),
        "max_per_source": 8,
    },
    # 股市：美股 + A股 + 港股代码（美股用新浪 gb_，A股用新浪 sh/sz，港股用新浪 rt_hk）
    "stock": {
        "us": ["nvda", "aapl", "msft", "tsla", "amzn", "googl", "meta", "amd"],
        "cn": ["sh600519", "sz300750", "sh601318"],
        "hk": ["00700", "09988", "HSI"],
    },
    # 黄金：现货 + 国内黄金ETF 代理
    "gold": {"spot_symbol": "XAU", "etf": "sh518880"},
    # 基金：ETF(场内) + 场外代码
    "fund": {
        "etf": ["sh510300", "sh513100", "sh518880"],
        "offsite": ["000001", "110011", "161725"],
    },
    # 政策：关键词 + 回溯小时数 + 单源上限
    "policy": {
        "keywords_en": ["rate", "tax", "tariff", "stimulus", "regulation",
                        "ban", "subsidy", "hike", "cut", "inflation", "policy",
                        "statement", "decision", "fomc", "fiscal", "monetary",
                        "trade", "sanction", "guidance", "powell"],
        "keywords_cn": ["降准", "降息", "加息", "利率", "LPR", "关税", "税率",
                        "补贴", "监管", "禁令", "刺激", "国务院", "央行",
                        "证监会", "货币政策", "财政", "准备金", "公开市场",
                        "政策", "发改委", "财政部"],
        "hours": 24,
        "max_per_source": 12,
    },
}

# 场外基金 code→name 映射：东财 lsjz 净值接口不返回 name，故本地维护。
FUND_NAMES = {
    "000001": "华夏成长混合",
    "110011": "易方达优质精选",
    "161725": "招商中证白酒",
}

# 地域自动打标关键词（入库时按标题/摘要内容推断，不写死 US/CN）。
# region 采用全球监控网络地域码：US/CN/EU/JP/HK/ME(MiddleEast)/OT。
# 顺序即优先级：HK/ME 等易被大区掩盖的先判，JP/EU 在 CN 之前——
# 「欧洲央行/日本央行」含「央行」子串，若 CN 先判会被误标中国。
REGION_KEYWORDS = {
    "HK": ["香港", "港股", "恒生", "港交所", "hong kong", "hang seng", "hkex"],
    "KR": ["韩国", "韩元", "首尔", "韩国央行", "bank of korea", "korea", "korean",
           "seoul"],
    "UK": ["英国", "英格兰", "英国央行", "英格兰银行", "bank of england", "britain",
           "london", "british", "sterling", "英镑", "uk "],
    "ME": ["以色列", "加沙", "哈马斯", "伊朗", "中东", "沙特", "迪拜", "黎巴嫩",
           "耶路撒冷", "巴勒斯坦", "海湾", "真主党", "israel", "gaza", "hamas",
           "iran", "tehran", "middle east", "saudi", "riyadh", "dubai", "uae",
           "hezbollah", "lebanon", "jerusalem", "tel aviv", "palestin",
           "persian gulf", "opec"],
    "JP": ["日本", "日经", "日元", "日本央行", "植田", "东京", "boj", "bank of japan",
           "japan", "japanese", "tokyo", "yen", "ueda"],
    "EU": ["欧洲央行", "欧央行", "ecb", "拉加德", "lagarde", "欧元", "欧元区", "德国",
           "法国", "富时", "dax", "europe", "european", "euro ",
           "germany", "german", "france", "french",
           "frankfurt", "paris", "bundestag", "brussels"],
    "US": ["美联储", "fomc", "鲍威尔", "powell", "美股", "纳斯达克", "道琼斯", "标普",
           "美国", "华尔街", "白宫", "财政部", "united states", "u.s.", "us ",
           "washington", "federal reserve", "fed ", "wall street", "congress"],
    "CN": ["中国", "央行", "国务院", "证监会", "人民币", "沪深", "a股", "上证", "深圳",
           "北京", "lpr", "mlf", "上海", "china", "chinese", "beijing", "shanghai",
           "yuan", "renminbi", "pboc"],
}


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


# 政策源（本容器实测可达；region 由 detect_region 按内容打标，home 为同站兜底地域）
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
]

# 海外新闻 RSS（全球/中东/欧洲覆盖；本容器实测可达）。
# 路透社(经 Google News)、半岛电视台、BBC、卫报在本网络被墙，已用 RT/JPost/NPR 替代。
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


# ================= 新闻域 =================

def fetch_news(keywords=None, max_per_source=8):
    """客观抓取财经新闻标题，返回 [{title,url,source,published}]。"""
    keywords = keywords or DEFAULT_QUERIES["news"]["keywords"]
    max_per_source = max_per_source or DEFAULT_QUERIES["news"]["max_per_source"]
    # 切词后剔除 "or"/"and" 等逻辑词：外部传入 "a OR b" 语法时防字面量匹配
    terms = [t.strip().lower() for t in re.split(r"[ ,|]+", str(keywords)) if t.strip()]
    terms = [t for t in terms if t not in ("or", "and", "not")]
    # RSS 源：api.yml [news].mcp_feeds 覆盖（sina724 固定保留）；留空用内置默认
    feeds = [("sina724", "新浪财经7x24", None)]
    _mcp = _cfg_feeds("news", "mcp_feeds")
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
    items = []
    for kind, name, url in feeds:
        try:
            raw = (_sina724_items(max_per_source) if kind == "sina724"
                   else _rss_items(url, max_per_source))
            kept = [i for i in raw if _hit(i["title"], terms)]
            log.info("news %s: 取 %d 命中 %d", name, len(raw), len(kept))
            _record_health(name, True)
            items.extend(kept)
        except Exception as e:
            log.warning("news %s 失败: %s", name, e)
            _record_health(name, False, e)
    return items


# ================= 政策域 =================

def fetch_policy_events(keywords=None, hours=None, max_per_source=None):
    """客观抓取过去 N 小时的全球宏观政策事件，返回 [{title,url,source,published,region}]。

    覆盖官方政策源：海外央行/官方（Fed/ECB/BOJ/欧委会 Presscorner RSS）
    + 国内部委官网（央行新闻发布/公开市场操作/财政部政策发布，服务端渲染 HTML）。
    不含新闻聚合源（新浪/金十/CNBC 等），确保政策来自官方平台。
    region 不写死 US/CN：先按标题内容 detect_region 打标，无命中再用源站 home 兑底。
    每源 try-except，单个失败仅记日志不中断。
    keywords: 可选，覆盖默认政策关键词（列表或逗号分隔字符串）。
    """
    q = DEFAULT_QUERIES["policy"]
    hours = hours or q["hours"]
    max_per_source = max_per_source or q["max_per_source"]
    # 官方源默认全收（不按新闻关键词过滤）；仅当调用方显式传 keywords 时按词过滤
    filter_official = keywords is not None
    if keywords is None:
        terms = set(q["keywords_en"]) | set(q["keywords_cn"])
    elif isinstance(keywords, str):
        terms = {t.strip().lower() for t in keywords.split(",") if t.strip()}
    else:
        terms = {str(t).strip().lower() for t in keywords}

    cutoff = datetime.datetime.now() - datetime.timedelta(hours=hours)
    items = []
    for spec in POLICY_SOURCES:
        import time as _t
        # 官方部委对连续请求限流（尤其 mof.gov.cn 同一批多 govcn 源连发会空列表），
        # 故每个源抓取前串行节流。ingest 是后台慢任务，额外开销可接受。
        _t.sleep(1.2)
        try:
            kind = spec["kind"]
            if kind == "rss":
                raw = _rss_items(spec["url"], max_per_source * 2)
                # _rss_items 的 source 取 feed.title（如 "FRB: Press Release - ..."），
                # 统一改回配置里的中文名，保证政策页来源筛选/展示口径一致
                for i in raw:
                    i["source"] = spec["name"]
            elif kind == "govcn":
                raw = _govcn_items(spec["url"], spec["name"],
                                   referer=spec.get("referer"),
                                   limit=max_per_source * 2)
            elif kind == "sina724":
                raw = _sina724_items(max_per_source * 2)
            elif kind == "jin10":
                raw = _jin10_items(max_per_source * 2)
            elif kind == "us_treasury":
                raw = _us_treasury_items(max_per_source * 2)
            else:
                raw = []
            # 官方源（rss/govcn/us_treasury）默认全收：央行/部委/央行官网发布本身可信，
            # 不按新闻关键词过滤（会漏掉「会见/金融稳定报告」等官方动态）；
            # 仅去重 + 时间过滤。显式传 keywords 时官方源也按词过滤。
            # 非官方聚合源（sina724/jin10 已不在 policy）才按关键词。
            if kind in ("rss", "govcn", "us_treasury") and not filter_official:
                kept = raw
            else:
                kept = [i for i in raw if _hit(i["title"], terms)]
            for i in kept:
                # 先按内容自动打标，无命中再用源站 home 兑底（央行源 home 可信）
                r = detect_region(i["title"])
                i["region"] = r if r != "OT" else spec.get("home", "OT")
            log.info("policy %s: 取 %d 命中 %d", spec["name"], len(raw), len(kept))
            _record_health(spec["name"], True)
            items.extend(kept[:max_per_source])
        except Exception as e:
            log.warning("policy %s 失败: %s", spec["name"], e)
            _record_health(spec["name"], False, e)

    # 跨源标题去重（同一事件多源转载会以略不同标题重复出现，F6）：
    # 标题去空白/标点后归一比对，保留首见源
    def _norm_title(t):
        return re.sub(r"[\s\u3000、，。：:：,.\-—\"'「」()（）]+", "", (t or "").lower())
    seen, uniq = set(), []
    for it in items:
        key = _norm_title(it.get("title"))
        if not key or key in seen:
            continue
        seen.add(key)
        uniq.append(it)

    # 按时间过滤到过去 N 小时（无有效日期的保留并标注）
    recent, no_date = [], []
    for it in uniq:
        dt = _parse_dt(it.get("published", ""))
        if dt is None:
            no_date.append(it)
        elif dt >= cutoff:
            recent.append(it)
    log.info("policy: 去重后 %d 条，近 %dh 内 %d 条，无日期保留 %d 条",
             len(uniq), hours, len(recent), len(no_date))
    return recent + no_date


def fetch_global_news(max_per_source=15):
    """全球新闻：海外 RSS（覆盖全球/中东/欧洲）+ 国内全球快讯（新浪7x24/金十）。

    返回 [{title,url,source,published,region}]。region 由 detect_region 按标题内容
    自动打标（US/CN/EU/JP/HK/ME/OT），不写死中美。每源 try-except 不中断。
    与 fetch_news 的区别：fetch_news 按关键词过滤美股/AI 等窄主题；本函数广域取全球头条。
    """
    items = []
    for spec in GLOBAL_NEWS_FEEDS:
        try:
            raw = _rss_items(spec["url"], max_per_source)
            for i in raw:
                i["region"] = detect_region(i["title"])
            log.info("global_news %s: 取 %d", spec["name"], len(raw))
            _record_health(spec["name"], True)
            items.extend(raw)
        except Exception as e:
            log.warning("global_news %s 失败: %s", spec["name"], e)
            _record_health(spec["name"], False, e)
    # 国内全球快讯（本身含全球事件，不做中美过滤，按内容打 region）
    for kind, name, fetcher in (("sina724", "新浪财经7x24", _sina724_items),
                                ("jin10", "金十快讯", _jin10_items)):
        try:
            raw = fetcher(max_per_source)
            for i in raw:
                i["region"] = detect_region(i["title"])
            log.info("global_news %s: 取 %d", name, len(raw))
            _record_health(name, True)
            items.extend(raw)
        except Exception as e:
            log.warning("global_news %s 失败: %s", name, e)
            _record_health(name, False, e)
    return items


# ================= 股市域 =================

_market_clock_mod = None


def _get_market_clock():
    """懒加载 monitor/market_clock（缓存模块引用，供 _session_marker 用）。"""
    global _market_clock_mod
    if _market_clock_mod is None:
        try:
            import importlib.util as _ilu
            _p = os.path.join(ROOT, "monitor", "market_clock.py")
            if os.path.exists(_p):
                _spec = _ilu.spec_from_file_location("_market_clock", _p)
                _market_clock_mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_market_clock_mod)
        except Exception as e:
            log.warning("market_clock 加载失败: %s", e)
            _market_clock_mod = False
    return _market_clock_mod or None


def _session_marker(symbol):
    """数据诚实性：标的当前会话状态。返回 {session,label,is_stale,market,market_label}。

    is_stale=True 表示当前价为收盘/昨收（非实时），供调用方标注——休市仍能取数，
    但须诚实告知这是最近收盘而非实时价。market_clock 不可用时回退 unknown（不伪造）。
    """
    try:
        _mc = _get_market_clock()
        if _mc is not None:
            s = _mc.get_session(symbol)
            return {"session": s.get("session"), "label": s.get("label"),
                    "is_stale": not bool(s.get("is_open")),
                    "market": s.get("market"), "market_label": s.get("market_label")}
    except Exception as e:
        log.warning("session 标记失败 %s: %s", symbol, e)
    return {"session": "unknown", "label": "未知", "is_stale": None,
            "market": None, "market_label": None}


def _write_px_cache(key, value):
    """写 tools_api 的 cache 表（px_* 键）——T37②：MCP 取到价即落 cache，供直连进程
    在 TTL 内读缓存（修 T19 只修一半，让跨进程共享真正成立）。尽力而为，绝不抛异常。"""
    try:
        import json as _j
        import sqlite3 as _sq
        import time as _t
        db = os.path.join(ROOT, "data", "tools.db")
        conn = _sq.connect(db, timeout=10)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         (key, _j.dumps(value, ensure_ascii=False), _t.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.debug("px_cache 写失败 %s: %s", key, e)


def _sina_date_of(key, p):
    """从新浪 hq_str 原始字段取数据时点（'YYYY-MM-DD'），取不到返回 None（不伪造）。

    key 为带前缀请求代码：gb_(美股 p[3]='YYYY-MM-DD HH:MM:SS')、sh|sz(A股 p[30]=日期)、
    hf_(商品期货 p[12]=日期)、rt_hk(港股无日期字段 -> None)。
    """
    k = (key or "").lower()
    try:
        if k.startswith("gb_"):
            d = (p[3] or "").strip()
            return d[:10] if len(d) >= 10 else None
        if k.startswith(("sh", "sz")):
            d = (p[30] or "").strip() if len(p) > 30 else ""
            return d or None
        if k.startswith("hf_"):
            d = (p[12] or "").strip() if len(p) > 12 else ""
            return d or None
    except (IndexError, TypeError):
        return None
    return None


_NET_MOD = None


def _net():
    """惰性加载 monitor/net（统一 HTTP 层，双等级回退），避免顶部 import 失败。"""
    global _NET_MOD
    if _NET_MOD is None:
        import sys as _s
        _m = os.path.join(ROOT, "monitor")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        _NET_MOD = __import__("net")
    return _NET_MOD


def fetch_stock(us=None, cn=None, hk=None):
    """客观抓取股票/ETF 实时报价，返回 [{symbol,name,price,change_pct}]。

    us: 美股代码（gb_ 前缀）；cn: A股/ETF（sh/sz 前缀）；hk: 港股代码（T10，rt_hk 前缀，
    新浪返回 p[6]=最新价/p[8]=涨跌幅，与美股/A股格式不同，单独请求避免污染批量解析）。
    """
    us = us if us is not None else DEFAULT_QUERIES["stock"]["us"]
    cn = cn if cn is not None else DEFAULT_QUERIES["stock"]["cn"]
    hk = hk if hk is not None else DEFAULT_QUERIES["stock"]["hk"]
    codes = [f"gb_{s}" for s in us] + list(cn)
    try:
        r = _net().get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + ",".join(codes),
                       headers=HDR, timeout=TIMEOUT, source_key="stock-sina")
        r.encoding = "gbk"
    except Exception as e:
        _record_health("stock-sina", False, e)
        raise
    out = []
    for line in r.text.strip().split("\n"):
        if '"' not in line:
            continue
        key = line.split("hq_str_")[-1].split("=")[0]
        p = line.split('"')[1].split(",")
        try:
            if key.startswith("gb_"):
                name, price, pct = p[0], float(p[1]), float(p[2])
            else:
                name, price = p[0], float(p[3])
                prev = float(p[2])
                pct = (price - prev) / prev * 100 if prev else 0.0
            out.append({"symbol": key.replace("gb_", "").upper(), "name": name,
                        "price": price, "change_pct": pct,
                        **_session_marker(key.replace("gb_", "").upper()),
                        "as_of": _sina_date_of(key, p)})
            if key.startswith("gb_"):
                _write_px_cache("px_us_" + key.replace("gb_", "").upper(),
                                {"price": price, "name": name})
            else:
                _write_px_cache("px_cn_" + key,
                                {"price": price, "prev": prev, "name": name})
        except (ValueError, IndexError):
            continue
    # T10 港股：rt_hkXXXXX 单独请求（格式不同）。代码可裸 5 位（自动补 hk）。
    if hk:
        hk_codes = [c if str(c).startswith("hk") else "hk" + str(c) for c in hk]
        try:
            rh = _net().get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + ",".join(hk_codes),
                            headers=HDR, timeout=TIMEOUT, source_key="stock-sina-hk")
            rh.encoding = "gbk"
            for line in rh.text.strip().split("\n"):
                if '"' not in line:
                    continue
                p = line.split('"')[1].split(",")
                try:
                    # rt_hk: [0]=EN,[1]=中文名,[2]=昨收,[6]=最新,[8]=涨跌幅
                    # T31：新浪港股 key 实为 hk00700 / hkHSI（也可能是 rt_hk 前缀），
                    # 两种都剥掉后再加 .HK，否则指数会多出前缀
                    _key = line.split("hq_str_")[-1].split("=")[0]
                    _code = _key[2:] if _key.startswith("hk") else _key.replace("rt_hk", "", 1)
                    _sym = _code + ".HK"
                    out.append({"symbol": _sym,
                                "name": p[1] or p[0], "price": float(p[6]), "change_pct": float(p[8]),
                                **_session_marker(_sym),
                                "as_of": _sina_date_of(line.split("hq_str_")[-1].split("=")[0], p)})
                    _write_px_cache("px_hk_hk" + _sym.split(".")[0].zfill(5),
                                    {"price": float(p[6]), "prev": float(p[2]),
                                     "name": p[1] or p[0]})
                except (ValueError, IndexError):
                    continue
        except Exception as e:
            log.warning("港股报价失败: %s", e)
            _record_health("stock-sina-hk", False, e)
    return out


# ================= 黄金域 =================

def fetch_gold(spot_symbol="XAU", etf="sh518880"):
    """客观抓取黄金现货 + 国内黄金ETF，返回 {spot, etf}。

    现货主源为新浪 hf_XAU（伦敦金现货，免 key、境内可达），失败才回退 gold-api。"""
    res = {"spot": None, "etf": None}
    try:
        r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + "hf_" + spot_symbol,
                     headers=HDR,
                     impersonate="chrome", timeout=TIMEOUT)
        r.encoding = "gbk"
        _ps = r.text.split('"')[1].split(",")
        res["spot"] = {"symbol": spot_symbol,
                       "price": float(_ps[0]),
                       "source": "sina",
                       "as_of": _sina_date_of("hf_" + spot_symbol, _ps)}
        _record_health("gold-spot-sina", True)
    except Exception as e:
        log.warning("gold spot 新浪失败: %s", e)
        _record_health("gold-spot-sina", False, e)
        try:
            r = creq.get(_apiconfig().get("gold", "spot_base", "https://api.gold-api.com/price/") + spot_symbol,
                         impersonate="chrome", timeout=TIMEOUT)
            res["spot"] = {"symbol": spot_symbol,
                           "price": float(json.loads(r.text)["price"]),
                           "source": "gold-api"}
            _record_health("gold-api", True)
        except Exception as e2:
            log.warning("gold spot gold-api 失败: %s", e2)
            _record_health("gold-api", False, e2)
            # T5 第三源：新浪 COMEX 黄金期货 hf_GC（同一可靠端点，不同合约，增冗余）
            try:
                r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + "hf_GC",
                             headers=HDR,
                             impersonate="chrome", timeout=TIMEOUT)
                r.encoding = "gbk"
                res["spot"] = {"symbol": "GC", "price": float(r.text.split('"')[1].split(",")[0]),
                               "source": "sina-comex", "note": "COMEX 期货，非伦敦现货，仅供参考"}
                _record_health("gold-spot-sina-comex", True)
            except Exception as e3:
                log.warning("gold spot COMEX 失败: %s", e3)
                _record_health("gold-spot-sina-comex", False, e3)
    if res["spot"]:
        res["spot"].update(_session_marker(spot_symbol))
    try:
        r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + etf,
                     headers=HDR,
                     impersonate="chrome", timeout=TIMEOUT)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, prev = float(p[3]), float(p[2])
        res["etf"] = {"code": etf, "name": p[0], "price": price,
                      "change_pct": (price - prev) / prev * 100 if prev else 0.0,
                      **_session_marker(etf),
                      "as_of": _sina_date_of(etf, p)}
        _record_health("gold-etf-sina", True)
    except Exception as e:
        log.warning("gold etf 失败: %s", e)
        _record_health("gold-etf-sina", False, e)
    return res


# ================= 商品域 =================

# T68 大宗：tools_api 在 monitor/ 下，按路径惰性加载（与 _fx_commodity_series 同款），
# 加载失败返回 None → fail-closed 不估算。加载后缓存，避免重复 exec_module。
_TOOLS_API_CACHE = {"mod": None, "tried": False}
_MACRO_DATA_CACHE = {"mod": None, "tried": False}
_MACRO_CAL_LAST = {"ts": 0.0}


def _load_tools_api():
    """惰性加载 monitor/tools_api.py（模块对象）；失败返回 None。"""
    if _TOOLS_API_CACHE["mod"] is not None:
        return _TOOLS_API_CACHE["mod"]
    if _TOOLS_API_CACHE["tried"]:
        return None
    _TOOLS_API_CACHE["tried"] = True
    try:
        import importlib.util as _ilu
        import sys as _sys
        _tp = os.path.join(ROOT, "monitor", "tools_api.py")
        if not os.path.exists(_tp):
            log.warning("tools_api.py 不存在: %s", _tp)
            return None
        _mon = os.path.join(ROOT, "monitor")
        if _mon not in _sys.path:
            _sys.path.insert(0, _mon)  # tools_api 内部 plain import（activity/monte_carlo）
        _spec = _ilu.spec_from_file_location("_tools_api_comm", _tp)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _TOOLS_API_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("tools_api 加载失败: %s", e)
        return None


def _load_macro_data():
    """惰性加载 monitor/macro_data.py（模块对象）；失败返回 None。"""
    if _MACRO_DATA_CACHE["mod"] is not None:
        return _MACRO_DATA_CACHE["mod"]
    if _MACRO_DATA_CACHE["tried"]:
        return None
    _MACRO_DATA_CACHE["tried"] = True
    try:
        import importlib.util as _ilu
        import sys as _sys
        _mp = os.path.join(ROOT, "monitor", "macro_data.py")
        if not os.path.exists(_mp):
            log.warning("macro_data.py 不存在: %s", _mp)
            return None
        _mon = os.path.join(ROOT, "monitor")
        if _mon not in _sys.path:
            _sys.path.insert(0, _mon)
        _spec = _ilu.spec_from_file_location("_macro_data_comm", _mp)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _MACRO_DATA_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("macro_data 加载失败: %s", e)
        return None


def _round_or_none(v, nd=3):
    try:
        if v is None:
            return None
        return round(float(v), nd)
    except Exception:
        return None


def fetch_commodities(symbols="", days=0):
    """大宗商品行情（复用 monitor/tools_api 已有商品能力，MCP commodities 工具的数据层）。

    品种键（tools_api._COMMODITY_SINA）：crude_oil/brent/natgas/gold/gold_spot/silver/
    copper/corn/wheat/bitcoin；symbols 逗号分隔过滤，留空=全部。
    days>0 时对每个品种附近 N 日历史（新浪外盘日K，逐个请求较慢）。
    ratios：gold_silver（金银比，单位一致）/gold_oil/copper_oil（惯例直接比价的相对强度）；
    任一价缺失 → null，不估算（fail-closed）。价格缺失的品种列在 unavailable。
    """
    _ta = _load_tools_api()
    if _ta is None:
        return {"status": "blocked", "reason": "tools_api 加载失败，取价不可用（fail-closed）"}
    req = [k.strip().lower() for k in str(symbols or "").split(",") if k.strip()]
    try:
        raw = json.loads(_ta.get_commodities())
    except Exception as e:
        log.warning("get_commodities 失败: %s", e)
        return {"status": "blocked", "reason": "商品实时行情取不到: %s" % e}
    if not isinstance(raw, dict) or not raw:
        return {"status": "blocked", "reason": "get_commodities 返回空，不伪造"}
    unknown = sorted(set(req) - set(raw.keys()))
    keys = [k for k in req if k in raw] if req else list(raw.keys())
    if not keys:
        return {"status": "blocked", "reason": "无有效品种（unknown=%s）" % ",".join(unknown or ["-"]),
                "unknown_symbols": unknown}
    days = max(0, min(int(days or 0), 500))
    # days>0：历史为逐品种请求（新浪外盘日K）较慢，并发取；clamp 上限避免超大窗口
    hist_map = {}
    if days and keys:
        from concurrent.futures import ThreadPoolExecutor

        def _h(k):
            try:
                return k, [(d, float(c)) for d, c in (_ta.get_commodities_history(k, days=days) or [])
                          if c is not None][-days:]
            except Exception as e:
                log.warning("商品历史 %s 失败: %s", k, e)
                return k, []

        with ThreadPoolExecutor(max_workers=min(5, len(keys))) as ex:
            hist_map = dict(ex.map(_h, keys))
    items = {}
    for k in keys:
        it = dict(raw.get(k) or {})
        it["key"] = k
        if it.get("time"):
            it["as_of"] = it["time"]
        if days:
            it["history"] = hist_map.get(k, [])
        items[k] = it
    def _price(k):
        return _round_or_none((items.get(k) or {}).get("price"))
    def _ratio(name, num, den, note):
        a, b = _price(num), _price(den)
        if not a or not b:
            return {"numerator": num, "denominator": den, "value": None, "note": note + "（数据缺失，不估算）"}
        return {"numerator": num, "denominator": den, "value": round(a / b, 3), "note": note}
    ratios = {
        "gold_silver": _ratio("gold_silver", "gold", "silver",
                              "金银比=GC=F/SI=F，两者同为美元/金衡盎司，单位一致可直接比"),
        "gold_oil": _ratio("gold_oil", "gold", "crude_oil",
                           "金油比=GC=F/CL=F（美元/盎司 ÷ 美元/桶），惯例相对强度指标，非严格量纲可比"),
        "copper_oil": _ratio("copper_oil", "copper", "crude_oil",
                             "铜油比=HG=F/CL=F（美元/磅 ÷ 美元/桶），惯例相对强度指标，非严格量纲可比"),
    }
    ok = [k for k in keys if _price(k) is not None]
    return {"keys": keys, "ok": sorted(ok), "items": items, "ratios": ratios,
            "unavailable": sorted(set(keys) - set(ok)),
            "unknown_symbols": unknown,
            "as_of_note": "价格为主源实时/最近成交（周末休市为最近收盘价）；休市旧价不做交易依据"}


def fetch_ai_tech(limit=10):
    """AI/科技叙事（确定性客观抓取，非 LLM）：科技产业行情（NVDA/MSFT/AAPL/SOXX/BOTZ）
    + 科技新闻（Hacker News 入库）。复用 monitor/tools_api；单部分失败降级 null 不伪造。
    """
    _ta = _load_tools_api()
    if _ta is None:
        return {"status": "blocked", "reason": "tools_api 加载失败"}
    try:
        sector = _ta.get_tech_sector_data()
    except Exception as e:
        sector = None
        log.warning("科技行情失败: %s", e)
    try:
        news = _ta.get_tech_news(limit=limit)
    except Exception as e:
        news = None
        log.warning("科技新闻失败: %s", e)
    if sector is None and news is None:
        return {"status": "blocked", "reason": "科技数据全取不到（fail-closed）"}
    return {"status": "ok", "sector": sector, "news": news,
            "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def fetch_macro_calendar(days=7, impact="", limit=60, refresh=False):
    """宏观数据日历（ForexFactory 本周 + macro_events 落库，确定性非 LLM）。

    days: 未来天数（1-31）；impact: 高影响过滤（high/medium/low，空=全部）；
    limit 上限 100。events=[{time,currency,impact,title,forecast,previous}]；
    forecast 在公布后为实际值（FF 惯例）。空/不可达 → blocked（fail-closed）。
    """
    _md = _load_macro_data()
    if _md is None:
        return {"status": "blocked", "reason": "macro_data 加载失败"}
    try:
        if refresh or (time.time() - _MACRO_CAL_LAST["ts"] > 3600):
            _md.ingest_macro_calendar()  # 只抓 FF 本周日历（FRED/VIX 慢，不在此链）
            _MACRO_CAL_LAST["ts"] = time.time()
    except Exception as e:
        log.warning("宏观日历 ingest 失败: %s", e)
    try:
        _days = max(1, min(int(days or 7), 31))
        d = _md.get_macro_calendar(days=_days,
                                   impact=(str(impact or "").strip() or None),
                                   limit=max(1, min(int(limit or 60), 100)))
        events = d.get("events") or []
        if not events:
            return {"status": "blocked", "reason": "宏观日历为空（FF 不可达/未入库）",
                    "days": _days, "events": []}
        return {"status": "ok", "days": _days, "impact": impact or "all",
                "count": len(events), "events": events,
                "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    except Exception as e:
        return {"status": "blocked", "reason": str(e)[:120]}


_CREDIT_FRED_SIDS = ["BAMLH0A0HYM2", "SOFR", "DGS10", "DGS30", "DGS3MO", "DGS2"]
_CREDIT_CACHE = {"ts": 0.0, "data": None}


def _fred_csv_tail(sid, n=1300):
    """FRED 免 key CSV 最近 n 行 [(date, value)]；限流 600ms 间隔 + 重试。失败返回 []。"""
    url = str(_apiconfig().get("macro", "fred_csv",
                               "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}")).format(sid=sid)
    for _attempt in range(2):
        try:
            r = creq.get(url, timeout=15, impersonate="chrome")
            vals = []
            for row in r.text.strip().split("\n")[1:]:
                parts = row.split(",")
                if len(parts) >= 2 and parts[1] not in ("", "."):
                    try:
                        vals.append((parts[0], float(parts[1])))
                    except ValueError:
                        pass
            if vals:
                return vals[-n:]  # CSV 旧→新，取尾部最近 n 行
        except Exception:
            pass
        time.sleep(0.7)
    return []


def fetch_credit_liquidity():
    """信用/流动性深度（FRED 免 key CSV，确定性非 LLM）。

    HY OAS BAMLH0A0HYM2（20 日变化 / 5 年分位 / state tight|neutral|wide）+ SOFR
    + 美债曲线利差（10Y-3M / 10Y-2Y / 30Y-10Y）。5 分钟 TTL 缓存；
    HY 利差取不到 → blocked（fail-closed，不估算）。
    """
    now = time.time()
    if _CREDIT_CACHE["data"] is not None and (now - _CREDIT_CACHE["ts"]) < 300:
        return _CREDIT_CACHE["data"]
    series = {}
    for sid in _CREDIT_FRED_SIDS:
        series[sid] = _fred_csv_tail(sid)
        time.sleep(0.55)
    hy = series.get("BAMLH0A0HYM2") or []
    if not hy:
        return {"status": "blocked", "reason": "HY 利差取不到（fail-closed）"}
    hy_val = hy[-1][1]
    hy_20d = round(hy_val - hy[-21][1], 2) if len(hy) > 21 else None
    hist = [v for _, v in hy][-1250:]
    pct = round(sum(1 for v in hist if v <= hy_val) / len(hist) * 100, 1) if hist else None
    if hy_val > 4.0 or (hy_20d is not None and hy_20d > 0.4):
        state = "wide"
    elif hy_val < 2.5:
        state = "tight"
    else:
        state = "neutral"

    def _last(s):
        return s[-1][1] if s else None

    d10, d30, d3, d2 = (_last(series.get(k)) for k in ("DGS10", "DGS30", "DGS3MO", "DGS2"))

    def _spread(a, b):
        return round(a - b, 2) if (a is not None and b is not None) else None

    sofr = series.get("SOFR")
    sofr_val = _last(sofr)
    out = {"status": "ok", "as_of": hy[-1][0],
           "hy_oas": {"value": round(hy_val, 2), "change_20d": hy_20d,
                       "pct_5y": pct, "state": state},
           "sofr": {"value": round(sofr_val, 2) if sofr_val is not None else None},
           "curve": {"dgs10": d10, "dgs30": d30, "dgs3mo": d3, "dgs2": d2,
                     "spread_10y_3m": _spread(d10, d3), "spread_10y_2y": _spread(d10, d2),
                     "spread_30y_10y": _spread(d30, d10)},
           "source": "fred_csv"}
    _CREDIT_CACHE.update({"ts": now, "data": out})
    return out


_AI_MODELS_CACHE = {"ts": 0.0, "data": None}


_OPENAI_RSS = "https://openai.com/news/rss.xml"
_MODEL_NEWS_CACHE = {"ts": 0.0, "data": None}


def _fetch_model_news(refresh=False):
    """官方最新模型/产品发布动态（OpenAI News RSS，确定性非 LLM）。

    抓取 OpenAI 官方 News 的近期条目（GPT/Introducing/模型发布相关），12h 缓存；
    失败 → 空列表（调用方降级，不编造）。
    """
    import re as _re
    now = time.time()
    if not refresh and _MODEL_NEWS_CACHE["data"] is not None and (now - _MODEL_NEWS_CACHE["ts"]) < 43200:
        return _MODEL_NEWS_CACHE["data"]
    items = []
    try:
        r = creq.get(_OPENAI_RSS, timeout=20, impersonate="chrome")
        if r.status_code == 200:
            x = r.text
            for it in _re.findall(r'<item>(.*?)</item>', x, _re.S)[:25]:
                t = _re.search(r'<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', it, _re.S)
                d = _re.search(r'<pubDate>(.*?)</pubDate>', it, _re.S)
                lnk = _re.search(r'<link>(.*?)</link>', it, _re.S)
                ti = (t.group(1).strip() if t else "")
                if ti and _re.search(r'GPT|Introducing|model|Model|发布', ti):
                    items.append({"title": ti, "date": (d.group(1)[:16] if d else ""),
                                  "url": (lnk.group(1).strip() if lnk else "")})
    except Exception:
        pass
    _MODEL_NEWS_CACHE.update({"ts": now, "data": items})
    return items[:12]


_OPENROUTER_MODELS = "https://openrouter.ai/api/v1/models"
# HF 源：huggingface.co 直连优先，不可达回退 hf-mirror.com（同一 UGI-Leaderboard space）
_UGI_URLS = [
    "https://huggingface.co/spaces/DontPlanToEnd/UGI-Leaderboard/resolve/main/ugi-leaderboard-data.csv",
    "https://hf-mirror.com/spaces/DontPlanToEnd/UGI-Leaderboard/resolve/main/ugi-leaderboard-data.csv",
]


def _fetch_openrouter_benchmarks():
    """OpenRouter 模型目录内嵌的最新评测（LMArena 设计竞技场 elo + Artificial Analysis 指数）。

    /api/v1/models 返回 466 模型，275 含 benchmarks（OpenRouter 每日同步，最新）；
    失败 → None（调用方降级）。
    """
    try:
        r = creq.get(_OPENROUTER_MODELS, timeout=25, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    seen = {}
    for m in (d.get("data") or []):
        mid = m.get("id") or ""
        base = mid.split(":")[0]  # 去 batch/nitro 等变体
        if base in seen:
            continue
        b = m.get("benchmarks") or {}
        aa = b.get("artificial_analysis") or {}
        da = b.get("design_arena") or []
        elo = win_rate = rank = cat = ""
        if da:
            best = max(da, key=lambda x: x.get("elo") or 0)
            elo = best.get("elo")
            win_rate = best.get("win_rate")
            rank = best.get("rank")
            cat = (best.get("arena") or "") + "·" + (best.get("category") or "")
        ai = aa.get("intelligence_index")
        if ai is None and not da:
            continue  # 无任何评测分
        name = m.get("name") or mid
        disp = name.split(": ", 1)[-1] if ": " in name else name
        c = m.get("created")
        created = datetime.datetime.utcfromtimestamp(c).strftime("%Y-%m-%d") if isinstance(c, int) else ""
        seen[base] = {"model": disp, "org": mid.split("/")[0],
                      "elo": elo, "win_rate": win_rate, "rank": rank,
                      "category": cat, "ai_index": ai,
                      "created": created}
    rows = [v for v in seen.values() if v["ai_index"] is not None or v["elo"] != ""]
    rows.sort(key=lambda x: (x["ai_index"] is not None, x["ai_index"] or 0,
                             x["elo"] or 0), reverse=True)
    return rows


def _fetch_ugi():
    """HF 镜像 UGI-Leaderboard（通用智能指数，确定性非 LLM）。

    1420 行，Test Date 更新到当日；UGI 总分/写作/自然智能/参数/发布日期。
    按测试日期倒序 + UGI 降序，同模型多 template 去重，取前 40；失败 → None。
    """
    import csv as _csv
    import io as _io
    import datetime as _dt
    txt = None
    for u in _UGI_URLS:
        try:
            r = creq.get(u, timeout=40, impersonate="chrome")
            if r.status_code == 200:
                txt = r.text.lstrip(chr(0xfeff))
                break
        except Exception:
            continue
    if txt is None:
        return None
    try:
        rows = list(_csv.reader(_io.StringIO(txt)))
    except Exception:
        return None
    if not rows or len(rows[0]) < 25:
        return None
    out = []
    for row in rows[1:]:
        if len(row) < 25:
            continue

        def f(i):
            try:
                return float(row[i])
            except Exception:
                return None

        ugi = f(12)
        if ugi is None:
            continue
        model = (row[0] or "").strip()
        if not model:
            continue
        out.append({"model": model,
                    "org": model.split("/")[0] if "/" in model else "",
                    "release": row[2].strip(), "test": row[3].strip(),
                    "params": f(6), "ugi": ugi,
                    "writing": f(11), "natint": f(20),
                    "thinking": row[48].strip() if len(row) > 48 else "",
                    "url": row[1].strip()})
    if not out:
        return None

    def _k(x):
        try:
            d = _dt.datetime.strptime(x["test"], "%m/%d/%Y").toordinal()
        except Exception:
            d = 0
        return (d, x["ugi"] or 0)

    out.sort(key=_k, reverse=True)
    import re as _re
    seen = set()
    uniq = []
    for x in out:
        # 同一基础模型有多个 reasoning 模板变体，只留最新测试的一条
        base = _re.sub(r"\s*\(reasoning=.*?\)$", "", x["model"])
        if base in seen:
            continue
        seen.add(base)
        uniq.append(x)
    return uniq


def _date_key(s):
    """日期字符串转可比较整数：M/D/YYYY 或 YYYY-MM-DD → YYYYMMDD。"""
    s = (s or "").strip()
    if "/" in s:
        p = s.split("/")
        if len(p) == 3:
            try:
                return int(p[2]) * 10000 + int(p[0]) * 100 + int(p[1])
            except Exception:
                return 0
    try:
        return int(s.replace("-", "")) if s else 0
    except Exception:
        return 0


def _sort_models(src_id, models, sort):
    """按最强（分数）或最新（日期）排序。"""

    def strong(m):
        if src_id == "hf_ugi":
            return m.get("ugi") or 0
        # 有 AA 智能指数的优先，其次按 Elo（量纲不同，不能直接混比）
        if m.get("ai_index") is not None:
            return (1, m["ai_index"])
        return (0, m.get("elo") or 0)

    if sort == "latest":
        return sorted(models, key=lambda m: (_date_key(
            m.get("test") if src_id == "hf_ugi" else m.get("created")), strong(m)), reverse=True)
    return sorted(models, key=strong, reverse=True)


def _apply_sort(out, sort):
    """对已抓取结果按 sort 排序（不改缓存原始数据）。"""
    if sort not in ("strong", "latest"):
        sort = "strong"
    out2 = dict(out)
    out2["sources"] = [dict(s, models=_sort_models(s["id"], s["models"], sort)) for s in out["sources"]]
    return out2


def fetch_ai_models(refresh=False, sort="strong"):
    """AI 前沿模型榜（只取更新的数据源，确定性非 LLM）。

    OpenRouter（LMArena 设计竞技场 Elo + Artificial Analysis 智能指数，每日同步）
    + HF 源 UGI-Leaderboard（通用智能指数，测试日期到当日；huggingface.co 直连优先，
    不可达回退 hf-mirror.com）。sort：strong（最强，按分数）/ latest（最新，按日期）。
    不限制数量（全量）；单源失败降级（其余仍返回）；全部失败 → blocked（fail-closed）。
    """
    now = time.time()
    if not refresh and _AI_MODELS_CACHE["data"] is not None and (now - _AI_MODELS_CACHE["ts"]) < 21600:
        return _apply_sort(_AI_MODELS_CACHE["data"], sort)
    sources = []
    degraded = []

    # --- OpenRouter（每日同步，最新） ---
    or_rows = _fetch_openrouter_benchmarks()
    if or_rows:
        sources.append({"id": "openrouter",
                        "name": "OpenRouter",
                        "as_of": datetime.datetime.now().strftime("%Y-%m-%d"),
                        "count": len(or_rows), "models": or_rows})
    else:
        degraded.append("OpenRouter")

    # --- HF 源 UGI-Leaderboard（直连优先，镜像回退，当日测试） ---
    ugi_rows = _fetch_ugi()
    if ugi_rows:
        tests = [x["test"] for x in ugi_rows if x.get("test")]
        sources.append({"id": "hf_ugi",
                        "name": "HF UGI",
                        "as_of": max(tests, key=_date_key) if tests else "",
                        "count": len(ugi_rows), "models": ugi_rows})
    else:
        degraded.append("HF UGI")

    if not sources:
        return {"status": "blocked", "reason": "评测源全部不可达：" + "、".join(degraded)}
    out = {"status": "ok", "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "sources": sources, "count": sum(s["count"] for s in sources),
           "degraded": degraded, "latest": _fetch_model_news()}
    _AI_MODELS_CACHE.update({"ts": now, "data": out})
    return _apply_sort(out, sort)

_ARXIV_Q = "cat:cs.AI OR cat:cs.LG OR cat:cs.CL OR cat:cs.CV"
_ARXIV_CHIP_Q = "cat:cs.AR OR cat:eess.SY"
_ITHOME_RSS = "https://www.ithome.com/rss/"
_CHIP_KW = r"芯片|半导体|制程|EUV|光刻|晶圆|晶片|NVIDIA|英伟达|AMD|台积电|TSMC|处理器|算力|GPU|HBM|封装|晶圆厂"
_TECH_CACHE = {"ts": 0.0, "data": None}


def _arxiv_papers(query, n):
    """arxiv 最新论文（按 query），失败 → []。"""
    import urllib.parse as _up
    import xml.etree.ElementTree as ET
    try:
        url = ("https://export.arxiv.org/api/query?search_query=%s&start=0&max_results=%d"
               "&sortBy=submittedDate&sortOrder=descending" % (_up.quote(query), n))
        r = creq.get(url, timeout=20, impersonate="chrome")
        if r.status_code != 200:
            return []
        root = ET.fromstring(r.text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        out = []
        for e in root.findall("a:entry", ns):
            eid = (e.findtext("a:id", "", ns) or "").rsplit("/abs/", 1)[-1]
            auths = [x.findtext("a:name", "", ns) or "" for x in e.findall("a:author", ns)]
            out.append({"title": (e.findtext("a:title", "", ns) or "").strip().replace("\n", " "),
                        "id": eid, "url": e.findtext("a:id", "", ns) or "",
                        "authors": auths[:4],
                        "published": (e.findtext("a:published", "", ns) or "")[:10],
                        "summary": (e.findtext("a:summary", "", ns) or "").strip()[:400]})
        return out
    except Exception:
        return []


def _fetch_chip_news(limit=8):
    """芯片/半导体动态（IT之家 RSS，关键词过滤），失败 → []。"""
    import re as _re
    items = []
    try:
        r = creq.get(_ITHOME_RSS, timeout=20, impersonate="chrome")
        if r.status_code == 200:
            for it in _re.findall(r'<item>(.*?)</item>', r.text, _re.S)[:80]:
                t = _re.search(r'<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', it, _re.S)
                d = _re.search(r'<pubDate>(.*?)</pubDate>', it, _re.S)
                lnk = _re.search(r'<link>(.*?)</link>', it, _re.S)
                ti = (t.group(1).strip() if t else "")
                if ti and _re.search(_CHIP_KW, ti):
                    items.append({"title": ti, "date": (d.group(1)[:16] if d else ""),
                                  "url": (lnk.group(1).strip() if lnk else "")})
    except Exception:
        pass
    return items[:limit]


def fetch_tech_frontier(refresh=False, papers=15, repos=10, chip_papers=8, chip_news=8):
    """科技前沿（确定性非 LLM）：arxiv 论文（AI + 芯片硬件分组）+ GitHub 热门仓库 + 芯片动态。

    papers/repos/chip_papers/chip_news 控制条数（上限 30/20/15/15）；任一子项失败降级
    （其余子项仍返回）；全失败 → blocked（fail-closed）。1h 缓存。
    """
    import re as _re
    now = time.time()
    if not refresh and _TECH_CACHE["data"] is not None and (now - _TECH_CACHE["ts"]) < _TECH_CACHE.get("ttl", 3600):
        return _TECH_CACHE["data"]
    papers = max(1, min(papers, 30))
    repos = max(1, min(repos, 20))
    chip_papers = max(1, min(chip_papers, 15))
    chip_news = max(1, min(chip_news, 15))
    out = {"status": "ok", "source": "arxiv + GitHub + IT之家",
           "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "papers_ai": [], "papers_chip": [], "repos": [], "chip_news": []}
    errors = []
    pa = _arxiv_papers(_ARXIV_Q, papers)
    if pa:
        out["papers_ai"] = pa
    else:
        errors.append("arxiv AI")
    pc = _arxiv_papers(_ARXIV_CHIP_Q, chip_papers)
    if pc:
        out["papers_chip"] = pc
    else:
        errors.append("arxiv 芯片")
    try:
        since = (datetime.datetime.utcnow() - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
        gurl = ("https://api.github.com/search/repositories?q=topic:ai+created:>%s"
                "&sort=stars&order=desc&per_page=%d" % (since, repos))
        r = creq.get(gurl, timeout=20, impersonate="chrome",
                     headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 200:
            for it in (r.json().get("items") or [])[:repos]:
                out["repos"].append({"repo": it.get("full_name", ""),
                    "url": it.get("html_url", ""),
                    "desc": (it.get("description") or "")[:160],
                    "stars": it.get("stargazers_count", ""),
                    "lang": it.get("language") or ""})
        else:
            errors.append("github HTTP %s" % r.status_code)
    except Exception as e:
        errors.append("github: %s" % str(e)[:80])
    cn = _fetch_chip_news(chip_news)
    if cn:
        out["chip_news"] = cn
    else:
        errors.append("芯片动态")
    if not (out["papers_ai"] or out["papers_chip"] or out["repos"] or out["chip_news"]):
        return {"status": "blocked", "reason": "科技前沿数据不可达（%s）" % "; ".join(errors[:2])}
    if errors:
        out["degraded"] = "; ".join(errors[:2])
    _TECH_CACHE.update({"ts": now, "data": out, "ttl": 300 if errors else 3600})
    return out


# ================= 基金域 =================

def fetch_fund(etf=None, offsite=None):
    """客观抓取基金（场内实时 + 场外净值），返回 {etf:[], offsite:[]}。

    场内 ETF 单次请求、逐行解析容错：一行失败只丢一只，不影响其余。
    裸 6 位代码自动补 sh/sz 前缀（5/6 开头→sh，1 开头→sz）。
    """
    etf = etf if etf is not None else DEFAULT_QUERIES["fund"]["etf"]
    offsite = offsite if offsite is not None else DEFAULT_QUERIES["fund"]["offsite"]
    res = {"etf": [], "offsite": []}

    def _sina_etf_code(code):
        c = str(code).strip().lower()
        if c[:2] in ("sh", "sz"):
            return c
        return ("sh" + c) if c[:1] in ("5", "6") else ("sz" + c)

    codes = [_sina_etf_code(c) for c in etf]
    try:
        r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + ",".join(codes), headers=HDR,
                     impersonate="chrome", timeout=TIMEOUT)
        r.encoding = "gbk"
        _record_health("fund-etf-sina", True)
    except Exception as e:
        log.warning("fund etf 批量请求失败: %s", e)
        _record_health("fund-etf-sina", False, e)
        r = None
    for line in (r.text.strip().split("\n") if r else []):
        try:
            if '"' not in line:
                continue
            p = line.split('"')[1].split(",")
            if not p[0]:
                continue  # 代码无效时新浪返回空串
            price, prev = float(p[3]), float(p[2])
            res["etf"].append({"code": line.split("hq_str_")[-1].split("=")[0],
                               "name": p[0], "price": price,
                               "change_pct": (price - prev) / prev * 100 if prev else 0.0,
                               "volume": p[8]})
        except (ValueError, IndexError) as e:
            log.warning("fund etf 单行解析失败（跳过）: %s", e)
    for code in offsite:
        try:
            r = creq.get(str(_apiconfig().get("eastmoney", "nav_url", "https://api.fund.eastmoney.com/f10/lsjz")),
                         params={"fundCode": code, "pageIndex": 1, "pageSize": 1},
                         headers={"User-Agent": UA,
                                  "Referer": str(_apiconfig().get("eastmoney", "nav_referer", "https://fundf10.eastmoney.com/"))},
                         impersonate="chrome", timeout=TIMEOUT)
            d = r.json()["Data"]["LSJZList"][0]
            jz = d.get("JZZZL")
            res["offsite"].append({"code": code,
                                   "name": FUND_NAMES.get(code, code),
                                   "nav": float(d["DWJZ"]),
                                   "change_pct": float(jz) if jz not in (None, "") else None,
                                   "nav_date": d["FSRQ"]})
            _record_health("fund-lsjz", True)
        except Exception as e:
            log.warning("fund %s 失败: %s", code, e)
            _record_health("fund-lsjz", False, e)
    return res


def fetch_trade(op, **kw):
    """模拟盘交易（双轨制，确定性非 LLM）：复用 monitor/trade_engine.py，不新建实现。

    op ∈ open/close/summary/detail/sim_round_step/wake_soon/wake_fire/wake_list/wake_due/wake_cancel，与 WebUI /sim-trade、agent_tree 决策层同一来源。
    fail-closed：无活跃账户 no_active_account；取价失败 no_quote；乘数缺失 unknown_contract。
    全程模拟盘，仅供验证预测胜率，不构成投资建议。
    """
    import importlib.util as _ilu
    import sys as _sys
    _tp = os.path.join(ROOT, "monitor", "trade_engine.py")
    if not os.path.exists(_tp):
        return {"status": "blocked", "reason": "monitor/trade_engine.py 不存在"}
    _mon_dir = os.path.join(ROOT, "monitor")
    if _mon_dir not in _sys.path:
        _sys.path.insert(0, _mon_dir)  # trade_engine / sim_round_step( ChiefAgent) 的 plain import
    _spec = _ilu.spec_from_file_location("_trade_engine", _tp)
    _te = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_te)

    def _active_or_new(mode, leverage, ptr):
        # T17：按 mode 定向取对应轨活跃账户（不再忽略 mode 取全局最近账户，避免双轨误开仓）
        acc = _te.get_active_account(mode)
        if acc:
            return acc["id"], None
        r = _te.start_round(mode or "high_pressure", leverage=leverage,
                            profit_target_ratio=ptr)
        if r.get("status") != "ok":
            return None, r
        return r["account_id"], None

    try:
        if op == "open":
            aid, err = _active_or_new(kw.get("mode"), kw.get("leverage"),
                                      kw.get("profit_target_ratio"))
            if err:
                return err
            return _te.open_position(aid, kw.get("symbol"), kw.get("side"),
                                     kw.get("qty"), leverage=kw.get("leverage"),
                                     sl_price=kw.get("sl_price"), tp_price=kw.get("tp_price"))
        if op == "close":
            acc = _te.get_active_account(kw.get("mode"))  # T18：按 mode 取轨
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.close_position(acc["id"], position_id=kw.get("position_id"),
                                      symbol=kw.get("symbol"), side=kw.get("side"),
                                      close_all=bool(kw.get("close_all")))
        if op == "summary":
            acc = _te.get_active_account(kw.get("mode"))  # T18：按 mode 取轨
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.account_summary(acc["id"])
        if op == "detail":
            acc = _te.get_active_account(kw.get("mode"))  # T18：按 mode 取轨
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.position_detail(acc["id"])
        if op == "sim_round_step":
            from agent_tree import ChiefAgent
            return ChiefAgent().run_sim_round(kw.get("instruction"),
                                              mode=kw.get("mode") or "high_pressure")
        if op == "wake_soon":
            return _te.register_wake(kw.get("instruction"), in_seconds=kw.get("in_seconds"),
                                     trigger_at=kw.get("trigger_at"), condition=kw.get("condition"),
                                     title=kw.get("title"))
        if op == "wake_fire":
            return _te.fire_wake(kw.get("task_id"))
        if op == "wake_list":
            return {"status": "ok", "tasks": _te.list_wakes(kw.get("status") or "pending")}
        if op == "wake_due":
            return {"status": "ok", "tasks": _te.due_wakes()}
        if op == "wake_cancel":
            return _te.cancel_wake(kw.get("task_id"))
        if op == "wake_condition":
            import json as _json
            cond = kw.get("condition")
            if isinstance(cond, (dict, list)):
                cond = _json.dumps(cond, ensure_ascii=False)
            pi = int(kw.get("poll_interval") or 60)
            to = int(kw.get("timeout_sec") or 0)
            ta = str(kw.get("timeout_action") or "silent")
            r = _te.register_wake(kw.get("instruction"), condition=cond,
                                  title=kw.get("title"), trigger_type="condition",
                                  poll_interval=pi, timeout_sec=to, timeout_action=ta)
            if r.get("status") != "ok":
                return r
            from wake_engine import wake_poll_script
            script = wake_poll_script(r["task_id"], cond,
                                     poll_interval=pi, timeout_sec=to, timeout_action=ta)
            r["script_path"] = script
            r["poll_command"] = "/root/monitor-venv/bin/python3 %s" % script
            r["poll_interval"] = pi
            r["timeout_sec"] = to
            r["timeout_action"] = ta
            r["launch_hint"] = ("terminal action=start、notify=true、command='%s'、title='wake-%d'"
                                "（条件满足 exit 1→fire；超时 TIMEOUT exit 0[silent] 不 fire）"
                                % (r["poll_command"], r["task_id"]))
            return r
        if op == "wake_relaunch":
            return _te.relaunch_wake(kw.get("task_id"))
        return {"status": "blocked", "reason": "unknown_op"}
    except Exception as e:
        return {"status": "blocked", "reason": str(e)[:160]}


def fetch_relationship_matrix(hours=24, watched=None):
    """关系矩阵（确定性）：复用 monitor/relationship.py 聚合（tools_api 缓存 + 规则 A/B/C）。

    不新建抓取逻辑：关系矩阵的流动性/事件/股市/黄金数据与规则判定全部委托
    monitor/relationship.py（与 CrossAssetAgent、WebUI 同一来源，避免多处漂移）。
    watched: 显式监控标的列表（{symbol,kind}）；None 时用 MCP 默认监控组合。
    """
    try:
        import importlib.util as _ilu
        import sys as _sys
        _p = os.path.join(ROOT, "monitor", "relationship.py")
        if not os.path.exists(_p):
            return {"status": "error", "reason": "monitor/relationship.py 不存在"}
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)  # relationship.py 顶层 import server_config（与其余加载点一致）
        _spec = _ilu.spec_from_file_location("_relationship", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        return _mod.relationship_matrix(hours, watched)
    except Exception as e:
        log.warning("relationship_matrix 失败: %s", e)
        return {"status": "error", "reason": str(e)}


_TE_MOD = None


def _trade_engine():
    """monitor/trade_engine 延迟导入（带模块级缓存，供 MC 存档落库）。"""
    global _TE_MOD
    if _TE_MOD is None:
        import importlib.util as _ilu
        import sys as _sys
        _tp = os.path.join(ROOT, "monitor", "trade_engine.py")
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _spec = _ilu.spec_from_file_location("_trade_engine", _tp)
        _TE_MOD = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_TE_MOD)
    return _TE_MOD


def fetch_monte_carlo(asset="GC=F", days=7, simulations=10000, current_price=None,
                      event_shock=None, render_chart=0, use_fedwatch=0,
                      target_price=None, drift_model="gbm",
                      mean_price=None, reversion_speed=0.1, reversion_band=None,
                      vol_method="sample", window=120, vol_model="hist",
                      jump=None, vol_style="scale"):
    """概率推演（Monte Carlo，确定性非 LLM）：取标的当前价 + 自身日波动率 → 概率区间。

    复用 monitor/tools_api（取价 + quant_asset_volatility）+ monitor/monte_carlo
    （GBM 全向量化模拟），与 ChiefAgent._monte_carlo_link、WebUI 同一来源，不新建抓取。
    fail-closed：数据不足/参数非法返回 blocked，绝不估算。
    event_shock: {"prob","drift_shift","vol_multiplier"}（LLM 提议的事件冲击假设）。
    target_price/drift_model/mean_price/reversion_speed/reversion_band: T3 目标价 + T4 均值回归。
    vol_method: "sample"（默认）| "ewma"（EWMA λ≈0.94），波动率估计方法。
    window: 波动率估计窗口（交易日数，默认 120）。
    vol_model: "hist"（默认）| "garch"（GARCH(1,1)，需真实日收益；失败回退 hist 不 blocked）。
    jump: {"lambda","jump_mean","jump_std"} 或 None（默认关）：泊松跳跃叠加。
    vol_style: "scale"（默认，整体缩放）| "additive"（事件超额波动加法式）。
    """
    # 0/None 均视作「未设」（与 current_price=0=自动 的哨兵约定一致，mcp 层也传 0）
    if not target_price:
        target_price = None
    if not mean_price:
        mean_price = None
    if not reversion_band:
        reversion_band = None
    try:
        import importlib.util as _ilu
        import json as _json
        import sys as _sys
        _mp = os.path.join(ROOT, "monitor", "monte_carlo.py")
        _tp = os.path.join(ROOT, "monitor", "tools_api.py")
        if not os.path.exists(_mp) or not os.path.exists(_tp):
            return {"status": "error", "reason": "monitor/monte_carlo.py 或 tools_api.py 不存在"}
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)  # tools_api.py 内部 plain import（activity/monte_carlo）
        _spec = _ilu.spec_from_file_location("_monte_carlo", _mp)
        _mc = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mc)
        _tspec = _ilu.spec_from_file_location("_tools_api", _tp)
        _tools = _ilu.module_from_spec(_tspec)
        _tspec.loader.exec_module(_tools)
    except Exception as e:
        return {"status": "error", "reason": "monte_carlo 加载失败: %s" % e}
    price = current_price
    if not price:
        try:
            if str(asset).upper() in ("GC=F", "GOLD", "XAUUSD"):
                comm = _json.loads(_tools.get_commodities())
                price = (comm.get("gold") or {}).get("price")
            else:
                s = _tools.search_asset(asset)
                if isinstance(s, str):
                    s = _json.loads(s)
                price = ((s.get("asset") or {}).get("price_or_nav"))
                # T1 回退：债基/货基/小盘 ETF 不在本地宇宙库（search_asset 查不到），
                # 走新浪 A股/ETF 实时价（休市返回最近成交价），避免稳健类资产拟算不了。
                if not price:
                    q = _tools._sina_cn_quote(asset)
                    if q:
                        price = q[0]
        except Exception as e:
            return {"status": "blocked", "reason": "取当前价失败: %s" % e}
    if not price:
        return {"status": "blocked", "reason": "当前价取不到（数据源限流/休市），不伪造"}
    try:
        vol = _json.loads(_tools.quant_asset_volatility(asset, window=window, vol_method=vol_method))
    except Exception as e:
        return {"status": "blocked", "reason": "波动率失败: %s" % e}
    if vol.get("status") != "ok":
        return {"status": "blocked", "reason": vol.get("reason", "波动率不可算")}
    # fedwatch 参与（用户确认 2026-12-10）：use_fedwatch=1 时自动取 CME 加息概率，
    # 按“市场已部分计价”调整事件冲击（prob 下限=计价概率、drift 折减剩余冲击），确定性非 LLM。
    fedwatch_info = None
    if int(use_fedwatch or 0):
        try:
            fr = _json.loads(_tools.get_cme_fedwatch_consensus())
            if fr.get("status") == "ok" and fr.get("hike_25bp_pct") is not None:
                _hike = float(fr["hike_25bp_pct"])
                _priced = min(max(_hike, 0.0), 100.0) / 100.0
                fedwatch_info = {"hike_25bp_pct": _hike, "priced": round(_priced, 4),
                                 "meeting_date": fr.get("next_meeting_date"),
                                 "source": fr.get("source")}
                _es = dict(event_shock) if isinstance(event_shock, dict) else {}
                _es["prob"] = max(float(_es.get("prob", 0) or 0), _priced)
                _es["drift_shift"] = float(_es.get("drift_shift", 0) or 0) * (1.0 - _priced)
                _es.setdefault("vol_multiplier", 1.0)
                event_shock = _es
        except Exception as e:
            fedwatch_info = {"error": "fedwatch 取数失败: %s" % e}
    # garch 需真实日收益（quant_asset_returns，Bootstrap 重采样源）；取不到则回退 hist
    returns = None
    if vol_model == "garch":
        try:
            _rr = _json.loads(_tools.quant_asset_returns(asset))
            if _rr.get("status") == "ok":
                returns = _rr.get("returns")
        except Exception as e:
            log.warning("garch returns 取数失败: %s", e)
    try:
        r = _mc.monte_carlo_price_paths(price, vol["volatility"], days=days,
                                        simulations=simulations, event_shock=event_shock,
                                        render_chart=render_chart, title=str(asset),
                                        target_price=target_price, drift_model=drift_model,
                                        mean_price=mean_price, reversion_speed=reversion_speed,
                                        reversion_band=reversion_band, returns=returns,
                                        vol_model=vol_model, jump=jump, vol_style=vol_style)
    except Exception as e:
        return {"status": "error", "reason": "模拟失败: %s" % e}
    if fedwatch_info:
        if isinstance(r, dict):
            r = dict(r)
            r["fedwatch"] = fedwatch_info
    # T32：ok 结果落库 mc_predictions，供事后回填 actual_price 与校准对比（尽力而为，不影响返回）
    try:
        if isinstance(r, dict) and r.get("probability_up") is not None:
            _trade_engine().save_mc_prediction(str(asset), days, {
                "current_price": price, "p5": r.get("worst_case_5pct"),
                "p50": r.get("median_50pct"), "p95": r.get("best_case_95pct"),
                "probability_up": r.get("probability_up")})
    except Exception as e:
        log.debug("mc_predictions 存档失败: %s", e)
    return r


# ================= 地缘政治监控 =================

# 敏感词脱敏映射：国内大模型（如 sensenova）对“战争/流血/死亡”等硬词会报 400，
# 故在把新闻标题送入 LLM 前，用 str.replace 把它们替换为中性金融术语。
# 只做替换、不改动语义走向（“冲突”类仍保留其含义），便于下游仍能判断风险。
# 中文硬敏感词：直接 str.replace 为中性金融术语（用户指定方式）。
SENSITIVE_MAP_CN = {
    "战争": "地缘摩擦", "开战": "地缘摩擦", "交战": "地缘摩擦",
    "流血": "宏观风险冲击", "死亡": "宏观风险冲击", "伤亡": "宏观风险冲击",
    "导弹": "突发事件", "空袭": "突发事件", "袭击": "突发事件",
}
# 英文硬敏感词：用词边界正则替换，避免子串误伤（如 casualt→shock 会把 casualty 变成 shocky）。
SENSITIVE_MAP_EN = {
    "war": "geopolitical friction",
    "bloodshed": "macro risk shock",
    "casualty": "macro risk shock", "casualties": "macro risk shock",
}

# 地缘风险关键词（用于指数计数，故意保留“冲突/制裁/军演”等非硬词，
# 这些词不报 400，仅用于度量风险强度）
GEOPOLITICAL_KEYWORDS_EN = ["war", "sanction", "conflict", "military"]
GEOPOLITICAL_KEYWORDS_CN = ["制裁", "冲突", "军演"]

# 地缘风险指数（率值化，2026-12 重设计）。旧版 = min(100, 命中数/15*100)：
# 新闻量从几十涨到近万后恒 100，失去区分度；且时间窗用入库时间 created_at（批量导入
# 时全库挤进同一窗口）而失效。新版：
#   - 时间窗改用发布时间 timestamp（created_at 为入库时刻，窗口会失效）；
#   - score = 100 × (0.5×命中率分量 + 0.5×log事件数分量)，同事件去重、单源贡献封顶；
#   - 饱和点随新闻量自适应，新闻量变化不再直接推动指数，保留 15 条与 71 条的区分度。
GEO_WEIGHT = {          # 地缘语义强度权重：命中多词取最大，不叠加
    "war": 1.0, "军演": 1.0, "military": 0.8,
    "sanction": 0.7, "制裁": 0.7, "conflict": 0.5, "冲突": 0.5,
}
GEO_SOURCE_CAP = 0.4    # 单源贡献不超过加权强度 40%，防单一源刷量主导指数
GEO_RATE_REF = 0.02     # 参考命中率：2% 视为「命中率」分量满
GEO_EVENT_REF = 100     # log 参考事件数（去重加权后）
GEO_W_RATE, GEO_W_EVENT = 0.5, 0.5
RISK_SCORE_SATURATION = 15   # 保留旧常量名（旧线性口径，新逻辑不再使用）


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
    """统计过去 N 小时（按**发布时间**）入库新闻中命中地缘风险关键词的事件，
    映射为 0-100 风险指数（率值化双分量）。

    分量：命中率（新闻量无关）+ log 事件数（去重加权，单源封顶 40%），
    score = 100 × (0.5×min(1, rate/2%) + 0.5×min(1, log(1+W)/log(1+100)))。
    返回 {score, hits, hours, hits_detail, total, rate, events, weight,
          score_parts, source_breakdown, window_empty}；库不可读/空窗口时 score=0
    并附 error/window_empty（不抛出，不影响上游报告生成）。
    """
    import math
    db_path = db_path or NEWS_DB
    if not os.path.exists(db_path):
        return {"score": 0, "hits": 0, "hours": hours, "hits_detail": [],
                "window_empty": True, "error": "news_db_missing"}
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            # 时间窗用发布时间 timestamp；created_at 是入库时刻，批量导入会失效
            rows = conn.execute(
                "SELECT title, timestamp, source FROM news "
                "WHERE timestamp >= datetime('now', 'localtime', ?) "
                "ORDER BY timestamp DESC",
                ("-%d hours" % int(hours),)).fetchall()
        finally:
            conn.close()
    except Exception as e:
        return {"score": 0, "hits": 0, "hours": hours, "hits_detail": [],
                "window_empty": True,
                "error": "news_db_read_failed: %s" % type(e).__name__}

    total = len(rows)
    clusters = {}       # 簇键 -> 权重（同事件多源报道取最大）
    per_source = {}     # 源 -> 加权贡献
    detail = []
    hits = 0
    for r in rows:
        t = (r["title"] or "").lower()
        w = _geo_weight(t)
        if w <= 0:
            continue
        hits += 1
        key = _geo_cluster_key(r["title"])
        if w > clusters.get(key, 0.0):
            clusters[key] = w
        src = str(r["source"] or "未知")
        per_source[src] = per_source.get(src, 0.0) + w
        if len(detail) < detail_limit:
            detail.append({
                "title": sanitize_news(r["title"] or ""),
                "time": (r["timestamp"] or "")[:19],
                "source": src,
            })
    s_raw = sum(clusters.values())
    # 单源封顶：任一源贡献不超过加权强度 40%，防单一源（如新浪 7x24）刷量主导
    cap = s_raw * GEO_SOURCE_CAP
    weight = sum(min(v, cap) for v in per_source.values())
    rate = hits / total if total else 0.0
    rate_score = min(1.0, rate / GEO_RATE_REF)
    event_score = min(1.0, math.log(1 + weight) / math.log(1 + GEO_EVENT_REF))
    score = round(100 * (GEO_W_RATE * rate_score + GEO_W_EVENT * event_score))
    # window_empty：窗口内无任何入库新闻时为 True——score=0 是「没数据」而非「风险低」
    return {"score": score, "hits": hits, "hours": int(hours),
            "window_empty": not total, "hits_detail": detail,
            "total": total, "rate": round(rate, 4), "events": len(clusters),
            "weight": round(weight, 2),
            "score_parts": {"rate": round(rate_score, 3),
                             "event": round(event_score, 3)},
            "source_breakdown": dict(sorted(per_source.items(),
                                             key=lambda kv: -kv[1])[:5])}


def _hit_geo(title_lower):
    """单条新闻标题是否命中地缘风险关键词（英文词边界容忍复数、中文子串）。"""
    for kw in GEOPOLITICAL_KEYWORDS_EN:
        if re.search(r"\b%s(?:s)?\b" % re.escape(kw), title_lower):
            return True
    for kw in GEOPOLITICAL_KEYWORDS_CN:
        if kw in title_lower:
            return True
    return False


# ================= 通用抓取工具 =================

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


def _jin10_items(limit):
    """金十快讯（国内/全球宏观政策快讯，解析 JSONP）。"""
    r = creq.get(str(_cfg_get("news", "jin10_url", "https://www.jin10.com/flash_newest.js")),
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
                    "source": "金十快讯",
                    "published": (it.get("time") or "").strip(),
                    "important": int(it.get("important") or 0)})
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


# 官网列表页里的页脚/导航噪音标题（备案号、版权等），一律不入政策库。
# 「京公网安备 11010202000016号」此前被当成新闻条目每轮入库，霸屏政策页最新列表。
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
    for m in re.finditer(
            r'<a([^>]*href="[^"]*(?:20\d{6})[^"]*"[^>]*)>(.*?)</a>', html, re.S):
        attrs = m.group(1)          # <a ...> 开标签属性（含 href / title）
        seg = m.group(2)            # 锚文本
        href = re.search(r'href="([^"]+)"', attrs)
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
        if not title or re.fullmatch(r"20\d{6}", title) or not dm:
            continue
        ds = dm.group(1)
        try:
            datetime.datetime.strptime(ds, "%Y%m%d")  # 非法日期（噪音数字串）跳过
        except ValueError:
            continue
        published = "%s-%s-%s" % (ds[:4], ds[4:6], ds[6:8])
        if not href.startswith("http"):
            if origin and href.startswith("/"):
                href = origin + href
            elif href.startswith("/"):
                href = str(_cfg_get("policy", "gov_url", "https://www.gov.cn")) + href
        out.append({"title": title[:100], "url": href.strip(),
                    "source": source_name, "published": published})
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


# ================= 外汇域（任意货币对 + 历史追溯） =================
# 数据源：东财外汇板块 m:119（145 个货币对）+ push2his 日频 K 线（lmt 上限 3000 天，
# 实测最早 2015-06，约 11 年）。东财 data API 对短时高频请求极敏感（diff 返回空 /
# Connection closed），故一律先读本地 fx.db，命中即不发请求；每币种每日最多补拉一次。
# 换算：所有货币以美元为中介（USDXxx = 1 USD = ? quote），
#   rate(base/quote) = USDXxx_quote / USDXxx_base；
#   base=USD 时取 USDXxx_quote，quote=USD 时取 1/USDXxx_base。
FX_DB = os.path.join(ROOT, "data", "fx.db")
FX_MAX_DAYS = 3000          # 东财日频 K 线单次上限（追溯硬上限，约 11 年）
FX_LIST_URL = str(_cfg_get("eastmoney", "fx_list_url", "http://push2.eastmoney.com/api/qt/clist/get"))
FX_KLINE_URL = str(_cfg_get("eastmoney", "fx_kline_url", "http://push2his.eastmoney.com/api/qt/stock/kline/get"))
FX_USD_SECID = {"CNY": "120.USDCNYC"}   # CNY 走人民币中间价（不在 m:119 板块内）

# 美元基准清单：USDXxx 均实测有日频 K 线。板块列表接口（push2 clist）在本容器
# 常被限流至不可达，故以本清单为币种全集的主源，远端列表仅作增强。
_FX_USD_CCY = ("CNY", "HKD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD",
               "SGD", "KRW", "THB", "MYR", "IDR", "PHP", "VND", "INR", "MXN",
               "BRL", "ZAR", "PLN", "CZK", "SEK", "NOK", "ILS", "TRY", "ARS",
               "CLP", "COP", "PEN", "TWD", "DOP", "EGP", "HUF", "HNL", "MOP")

# 币种中文名：远端板块列表不可达时的兜底，远端可用时以其中文名覆盖。
_FX_CCY_CN = {"USD": "美元", "CNY": "人民币", "CNH": "离岸人民币", "EUR": "欧元",
             "GBP": "英镑", "JPY": "日元", "HKD": "港币", "AUD": "澳元",
             "CAD": "加元", "CHF": "瑞郎", "NZD": "新西兰元", "SGD": "新元",
             "KRW": "韩元", "THB": "泰铢", "MYR": "令吉", "IDR": "卢比",
             "PHP": "比索", "VND": "越南盾", "INR": "印度卢比", "MXN": "比索",
             "BRL": "雷亚尔", "ZAR": "兰特", "PLN": "兹罗提", "CZK": "克朗",
             "SEK": "克朗", "NOK": "克朗", "ILS": "谢克尔", "TRY": "里拉",
             "ARS": "比索", "CLP": "比索", "COP": "比索", "PEN": "索尔",
             "TWD": "新台币", "DOP": "比索", "EGP": "镑", "HUF": "福林",
             "HNL": "雷亚尔", "MOP": "澳元"}
_FX_HEAD = {"User-Agent": UA, "Referer": str(_cfg_get("eastmoney", "quote_referer", "https://quote.eastmoney.com/"))}
_FX_MEM = {}                        # 进程内缓存：{"pairs": dict, "k:<secid>:<want>": list}
_FX_LAST_REQ = [0.0]               # 上次东财请求时间（串行节流用）
_FX_LOCK = threading.Lock()        # 远端请求全局串行，避免并发把 uvicorn 线程池占满


def _fx_usd_secid(code):
    """美元基准 secid：USDXxx 在 119 板块，CNY 走人民币中间价。"""
    code = str(code or "").strip().upper()
    return FX_USD_SECID.get(code, "119.USD" + code)


# 东财外汇代码为 <基准><报价> 连写，基准常见为这几种；报价末缀 C 为中间价标记。
_FX_BASES = ("USD", "EUR", "GBP", "HKD", "NZD", "SGD")


def _fx_quote_code(code):
    """从货币对代码提取报价币种：USDEUR→EUR，USDCNYC→CNY（C 为中间价后缀）。"""
    code = str(code or "")
    for b in _FX_BASES:
        if code.startswith(b):
            q = code[len(b):]
            return "CNY" if q == "CNYC" else q
    return ""


def _fx_conn():
    import sqlite3
    os.makedirs(os.path.dirname(FX_DB), exist_ok=True)
    c = sqlite3.connect(FX_DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE IF NOT EXISTS fx_daily ("
              "symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, "
              "PRIMARY KEY (symbol, date))")
    c.execute("CREATE TABLE IF NOT EXISTS fx_meta ("
              "key TEXT PRIMARY KEY, value TEXT, updated TEXT)")
    c.commit()
    return c


def _fx_today():
    return datetime.date.today().strftime("%Y-%m-%d")


def _fx_em_list():
    """东财外汇板块货币对 {代码: 中文名}。板块列表接口常被限流至不可达，
    失败后长退避重试（最多 4 轮：10s/20s/30s），仍失败才当日停用
    （fx_meta 记 pairs_failed），币种全集由本地 _FX_USD_CCY 兜底。带本地缓存。
    """
    if "pairs" in _FX_MEM:
        return _FX_MEM["pairs"]
    conn = _fx_conn()
    try:
        row = conn.execute("SELECT value, updated FROM fx_meta WHERE key='pairs'").fetchone()
        if row and row["updated"] and row["updated"] >= _fx_today():
            _FX_MEM["pairs"] = json.loads(row["value"])
            _record_health("东财-外汇货币对", True)
            return _FX_MEM["pairs"]
        # 今日已确认不可达 → 不再打网络，直接用内置清单
        row = conn.execute("SELECT updated FROM fx_meta WHERE key='pairs_failed'").fetchone()
        if row and row["updated"] and row["updated"] >= _fx_today():
            _FX_MEM["pairs"] = {}
            return {}
    finally:
        conn.close()
    import time as _t
    pairs = {}
    # 板块列表对短时高频请求极敏感（限流/断连），失败后长退避重试，最多 4 轮
    for attempt in range(4):
        for pn in (1, 2):
            _fx_throttle()
            try:
                r = creq.get(FX_LIST_URL, params={
                    "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                    "fid": "f3", "fs": "m:119", "fields": "f12,f14,f2"},
                    headers=_FX_HEAD, impersonate="chrome", timeout=12)
                diff = (r.json().get("data") or {}).get("diff") or []
                for row in diff:
                    code = str(row.get("f12") or "")
                    if code:
                        pairs[code] = row.get("f14") or ""
            except Exception as e:
                log.warning("东财外汇列表不可达（第%d页，第%d轮）: %s", pn, attempt + 1, e)
                break          # 当前页失败，等退避后整轮重试
            _t.sleep(3)
        if pairs:
            break
        if attempt < 3:
            backoff = (10, 20, 30)[attempt]
            log.info("东财外汇列表暂不可达，%ds 后重试（第%d/4 轮）", backoff, attempt + 2)
            _t.sleep(backoff)
    if pairs:
        conn = _fx_conn()
        try:
            conn.execute("INSERT OR REPLACE INTO fx_meta VALUES ('pairs', ?, ?)",
                         (json.dumps(pairs, ensure_ascii=False), _fx_today()))
            conn.commit()
        finally:
            conn.close()
        _record_health("东财-外汇货币对", True)
    else:
        conn = _fx_conn()
        try:
            conn.execute("INSERT OR REPLACE INTO fx_meta VALUES ('pairs_failed', '', ?)",
                         (_fx_today(),))
            conn.commit()
        finally:
            conn.close()
        _record_health("东财-外汇货币对", False, "板块列表不可达（限流），已回退内置币种清单")
    _FX_MEM["pairs"] = pairs
    return pairs


def _fx_throttle(min_gap=3.0):
    """东财 data API 对短时高频请求极敏感（空响应/直接断连），故全局串行节流。"""
    import time as _t
    wait = min_gap - (_t.time() - _FX_LAST_REQ[0])
    if wait > 0:
        _t.sleep(wait)
    _FX_LAST_REQ[0] = _t.time()


def _fx_em_klines(secid, lmt=FX_MAX_DAYS):
    """东财日频 K 线 -> [(date, open, high, low, close)]。

    远端请求全局串行（_FX_LOCK + 节流），避免并发打满东财后被断连，
    也避免并发占满 uvicorn 线程池。
    """
    import time as _t
    # K 线对短时高频请求敏感，失败后长退避重试（最多 5 轮：5/10/15/20s）
    for i in range(5):
        with _FX_LOCK:
            _fx_throttle()
            try:
                r = creq.get(FX_KLINE_URL, params={
                    "secid": secid, "klt": 101, "fqt": 0, "lmt": lmt, "end": 20500101,
                    "fields1": "f1,f2,f3,f4,f5,f6",
                    "fields2": "f51,f52,f53,f54,f55,f56,f57,f58"},
                    headers=_FX_HEAD, impersonate="chrome", timeout=15)
                d = r.json().get("data") or {}
                if d.get("name") and d.get("klines"):
                    out = []
                    for line in d["klines"]:
                        p = line.split(",")
                        try:
                            out.append((p[0], float(p[1]), float(p[2]),
                                        float(p[3]), float(p[4])))
                        except (IndexError, ValueError):
                            continue
                    return out
            except Exception as e:
                log.warning("东财 K 线 %s 第%d次失败: %s", secid, i + 1, e)
        if i < 4:
            _t.sleep((5, 10, 15, 20)[i])
    return []


def _fx_usd_series(code, days=FX_MAX_DAYS):
    """1 USD = ? code 的日频序列 [(date, rate)]。优先本地 fx.db，每币种每日最多补拉一次。"""
    secid = _fx_usd_secid(code)
    want = max(1, min(int(days or FX_MAX_DAYS), FX_MAX_DAYS))
    key = "k:%s:%d" % (secid, want)
    if _FX_MEM.get(key):
        return _FX_MEM[key]
    conn = _fx_conn()

    def _local():
        return conn.execute("SELECT date, close FROM fx_daily WHERE symbol=? "
                            "ORDER BY date", (secid,)).fetchall()

    try:
        local = [(r["date"], r["close"]) for r in _local()]
        # 库内最新日期够新且条数已满足本次天数需求时直接用缓存，不发请求。
        if local and local[-1][0] >= _fx_last_trading_day() and len(local) >= want:
            _FX_MEM[key] = local
            _record_health("东财-外汇K线", True)
            return local
        remote = _fx_em_klines(secid, want)
        if remote:
            conn.executemany(
                "INSERT OR REPLACE INTO fx_daily VALUES (?,?,?,?,?,?)",
                [(secid,) + t for t in remote])
            conn.commit()
            _record_health("东财-外汇K线", True)
            local = [(r["date"], r["close"]) for r in _local()]
        else:
            _record_health("东财-外汇K线", False, "K 线为空（限流或币种无数据）")
        if local:
            _FX_MEM[key] = local
        return local
    finally:
        conn.close()


def _fx_last_trading_day():
    """昨天的日期字符串（今日行情可能未出，故以昨日为新鲜度下限）。"""
    return (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")


# T8 fx 商品伪币种：ticker → (get_commodities 历史码, 名称)。返回该商品美元计价序列，
# 复用 tools_api.get_commodities_history（新浪外盘日 K），非真实交叉汇率。
_FX_COMMODITIES = {
    "XAU": {"code": "gold", "name": "黄金"},
    "GOLD": {"code": "gold", "name": "黄金"},
    "USO": {"code": "crude_oil", "name": "WTI 原油"},
    "OIL": {"code": "crude_oil", "name": "WTI 原油"},
    "WTI": {"code": "crude_oil", "name": "WTI 原油"},
    "BZ": {"code": "brent", "name": "布伦特原油"},
    "BRENT": {"code": "brent", "name": "布伦特原油"},
}


def _fx_commodity_series(code, days):
    """商品美元计价历史 [(date, usd_price)]（复用 tools_api.get_commodities_history）。fail-closed。"""
    try:
        import importlib.util as _ilu
        import sys as _sys
        _tp = os.path.join(ROOT, "monitor", "tools_api.py")
        if not os.path.exists(_tp):
            return []
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _spec = _ilu.spec_from_file_location("_tools_api_fx", _tp)
        _ta = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_ta)
        return [(d, float(c)) for d, c in (_ta.get_commodities_history(code, days=days) or [])
                if c is not None][-(days or 1):]
    except Exception as e:
        log.warning("fx 商品序列 %s 失败: %s", code, e)
        return []


def fx_history(base="USD", quote="CNY", days=365):
    """任意货币对历史汇率序列 [(date, rate)]，rate = 1 base = ? quote。

    以美元为中介三角换算，支持 m:119 板块内全部货币对 + CNY（人民币中间价）。
    T8：另支持商品伪币种 XAU/GOLD（黄金）、USO/OIL/WTI（WTI）、BZ/BRENT（布伦特），
    返回该商品美元计价序列（复用 get_commodities_history，标注 commodity=True，非真实交叉汇率）。
    days 受 FX_MAX_DAYS（3000 天，约 11 年）上限约束。返回按日期升序。
    """
    base = str(base or "USD").strip().upper()
    quote = str(quote or "CNY").strip().upper()
    if not base or not quote or base == quote:
        return []
    days = max(1, min(int(days or 365), FX_MAX_DAYS))
    # T8 商品伪币种：base=USD + quote∈商品 → 商品美元计价历史
    comm = _FX_COMMODITIES.get(quote)
    if comm and base == "USD":
        return _fx_commodity_series(comm["code"], days)
    if base == "USD":
        return _fx_usd_series(quote, days)[-(days or 1):] if quote != "USD" else []
    a = _fx_usd_series(base, days)
    if quote == "USD":
        return [(d, 1.0 / c) for d, c in a[-(days or 1):] if c]
    b = _fx_usd_series(quote, days)
    bmap = dict(b)
    out = []
    for d, a_rate in a[-(days or 1):]:
        b_rate = bmap.get(d)
        if a_rate and b_rate:
            out.append((d, b_rate / a_rate))
    return out


def fx_spot(base="USD", quote="CNY"):
    """当前汇率（库内最新收盘价，1 base = ? quote）。无数据返回 None。"""
    h = fx_history(base, quote, days=3)
    return h[-1][1] if h else None


def fx_currencies():
    """全量货币清单。usable=可算历史的币种（本地美元基准清单为主）；
    all=板块内出现的全部币种；pairs=货币对中文表；names=币种中文名。"""
    pairs = dict(_fx_em_list())
    pairs.setdefault("USDCNYC", "美元人民币中间价")
    usd = sorted(set(_FX_USD_CCY) |
                 {c[3:] for c in pairs if re.fullmatch(r"USD[A-Z]{3}", c)})
    usable = ["USD", "CNY"] + usd
    # 货币对代码为连写（USDEUR），不能用 \b[A-Z]{3}\b 拆，按基准前缀切分。
    all_codes = set(usable)
    for c in pairs:
        pref = next((b for b in _FX_BASES if str(c).startswith(b)), None)
        if pref:
            all_codes.add(pref)
            q = _fx_quote_code(c)
            if q:
                all_codes.add(q)
    names = dict(_FX_CCY_CN)
    for code, name in pairs.items():
        name = str(name or "")
        if code == "USDCNYC":
            names.setdefault("CNY", "人民币")
        elif re.fullmatch(r"USD[A-Z]{3}", code) and name.startswith("美元兑"):
            names.setdefault(code[3:], name[3:])
    return {"usable": usable, "all": sorted(all_codes), "pairs": pairs,
            "names": names, "max_days": FX_MAX_DAYS}


def fetch_cme_fedwatch():
    """CME FedWatch 加息概率真值（FOMC 下次会议，确定性非 LLM）。

    复用 monitor/tools_api.get_cme_fedwatch_consensus（QuikStrike 链路 + 3h SQLite 缓存 +
    多级降级宏观日历判 gap），与 PolicyAgent、WebUI 同一来源，不新建抓取。
    成功：hike_25bp_pct / hold_pct / price_in_pct（=hike）/ next_meeting_date / source；
    fail-closed：全失败返回 blocked，绝不估算。
    """
    try:
        import importlib.util as _ilu
        import json as _json
        import sys as _sys
        _tp = os.path.join(ROOT, "monitor", "tools_api.py")
        if not os.path.exists(_tp):
            return {"status": "error", "reason": "monitor/tools_api.py 不存在"}
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _tspec = _ilu.spec_from_file_location("_tools_api", _tp)
        _tools = _ilu.module_from_spec(_tspec)
        _tspec.loader.exec_module(_tools)
    except Exception as e:
        return {"status": "error", "reason": "tools_api 加载失败: %s" % e}
    try:
        r = _json.loads(_tools.get_cme_fedwatch_consensus())
    except Exception as e:
        return {"status": "blocked", "reason": "CME FedWatch 不可得: %s" % e}
    if r.get("status") != "ok":
        return {"status": "blocked", "reason": r.get("reason") or str(r.get("status"))}
    return r


def fetch_employment(country="us", spark_points=40):
    """就业指标快照（11 国/地区，客观抓取非 LLM）。

    复用 monitor/macro_data.get_employment_snapshot（不新建抓取，与 WebUI 就业面板同一来源）。
    country: us/cn/de/fr/eu/jp/gb/kr/au/ca/hk；非法值回退 us。
    返回 {status, country, count, entries}，entries 每项含 sid/name/unit/latest/date/prev/delta/spark；
    无数据 status=blocked，绝不估算。
    """
    try:
        import importlib.util as _ilu
        import sys as _sys
        _tp = os.path.join(ROOT, "monitor", "macro_data.py")
        if not os.path.exists(_tp):
            return {"status": "error", "reason": "monitor/macro_data.py 不存在"}
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _spec = _ilu.spec_from_file_location("_macro_data", _tp)
        _md = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_md)
    except Exception as e:
        return {"status": "error", "reason": "macro_data 加载失败: %s" % e}
    try:
        entries = _md.get_employment_snapshot(country=country, spark_points=spark_points)
    except Exception as e:
        return {"status": "blocked", "reason": "就业快照不可得: %s" % e}
    out = {"status": "ok" if entries else "blocked",
           "country": country,
           "count": len(entries),
           "entries": entries}
    # T7 时点不一致标注：各指标参考日不同（月度失业率 vs 周度初请），跨度过大时提示
    # 非同一时点快照，横向/纵向比较需注意时效差（避免误把不同日期当同期）。
    _dates = sorted(str(e.get("date"))[:10] for e in entries if e.get("date"))
    if _dates:
        try:
            from datetime import date as _date
            _span = (_date.fromisoformat(_dates[-1]) - _date.fromisoformat(_dates[0])).days
            out["date_range"] = {"earliest": _dates[0], "latest": _dates[-1],
                                 "span_days": _span, "distinct_dates": len(set(_dates))}
            if _span >= 30:
                out["timepoint_warning"] = ("各指标参考日跨度 %d 天（月度/周度发布节奏不同，共 %d 个不同日期），"
                                            "非同一时点快照，横向比较需注意时效差" % (_span, len(set(_dates))))
        except Exception as e:
            out["date_range"] = {"error": str(e)[:120]}
    # §3 就业分歧（#6/#11）：CCSA vs ICSA 方向分歧（typed code，CCSA 为准）；仅美国有意义
    try:
        out["employment_divergence"] = _md.get_employment_divergence(country=country)
    except Exception as e:
        out["employment_divergence"] = {"divergence": "mixed", "data_insufficient": True,
                                        "direction_note": "就业分歧计算失败: %s" % e}
    return out


def fetch_macro_cycle(economies=None, with_curves=False, render_chart=False):
    """多周期共振相位（宏观周期研究室，客观计算非 LLM）。

    复用 monitor/tools_api.quant_cycle_phase + get_cycle_curves（委托 cycle_calc typed code 计算）：
    康波/基钦/朱格拉/库兹涅茨/达利欧/普林格相位、共振强度、历史节点宏观状态。
    economies: 默认 None→tools_api CYCLE_ECON_CURRENT（含 us/eu/jp/cn）；中国 GDP 已接入东财源。
    with_curves: 附绘图曲线（GDP 同比 + 各周期滤波）。render_chart: 生成 300DPI 大图并返回路径。
    返回 {status, economies, count, phases[, curves][, chart_path]}；数据不足 status=blocked，绝不估算。
    """
    try:
        import importlib.util as _ilu
        import sys as _sys
        _tp = os.path.join(ROOT, "monitor", "tools_api.py")
        if not os.path.exists(_tp):
            return {"status": "error", "reason": "monitor/tools_api.py 不存在"}
        _mon_dir = os.path.join(ROOT, "monitor")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _spec = _ilu.spec_from_file_location("_tools_api", _tp)
        _ta = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_ta)
    except Exception as e:
        return {"status": "error", "reason": "tools_api 加载失败: %s" % e}
    try:
        import json as _json
        snap = _json.loads(_ta.quant_cycle_phase(economies=economies))
        if snap.get("status") != "ok":
            return {"status": "blocked", "reason": snap.get("reason", "周期数据不可得")}
        out = {"status": "ok", "economies": list(snap["value"].keys()),
               "count": len(snap["value"]), "phases": snap}
        if with_curves:
            try:
                out["curves"] = _json.loads(_ta.get_cycle_curves())
            except Exception as e:
                out["curves"] = {"status": "blocked", "reason": str(e)}
        if render_chart:
            try:
                import cycle_calc as _cc
                import monte_carlo as _mc
                us = (out.get("curves") or {}).get("us") or {}
                if us.get("status") == "ok":
                    out["chart_path"] = _mc.render_macro_cycle_chart(us, nodes=_cc.NODE_LIBRARY)
                else:
                    out["chart_path"] = None
            except Exception as e:
                out["chart_path"] = None
                out["chart_error"] = str(e)
        return out
    except Exception as e:
        return {"status": "blocked", "reason": "周期快照不可得: %s" % e}
