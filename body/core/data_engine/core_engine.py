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
import subprocess
import sys
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import feedparser
from curl_cffi import requests as creq

log = logging.getLogger("core_engine")

from body._shared import review_framework as _rf  # noqa: E402

# 兼容门面（S1 审查框架迁 _shared.review_framework）：保留旧命名别名供
# 既有调用方/测试以 core_engine.<old_name> 访问。行为零改动（委托 _rf）。
_REVIEW_TASKS = _rf._REVIEW_TASKS
_REVIEW_POOL = _rf._REVIEW_POOL
_fire_review_wake = _rf._fire_review_wake
_submit_correction_review = _rf.submit_review
_get_correction_review = _rf.get_review

# 本模块位于工作区根下一级子目录 finance_macro/，data/ 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
# body/core/data_engine/core_engine.py -> workspace 根（上四级，data_engine→core→body→workspace）
NEWS_DB = os.path.join(ROOT, "data", "news.db")

# 源健康登记（monitor/source_health.py）。core_engine 在 finance_macro/ 下，
# monitor/ 未必在 sys.path，故按路径惰性加载；登记为尽力而为，失败不影响抓取。
def _record_health(source, ok, reason=""):
    """登记源健康（尽力而为，失败不影响抓取）；monitor/ 未在 sys.path 则按路径惰性加载。"""
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "body", "external", "webui", "source_health.py")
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
    mon = os.path.join(ROOT, "body")
    if mon not in sys.path:
        sys.path.insert(0, mon)
    from body.utils import apiconfig
    return apiconfig


def _cfg_get(source, field, default=""):
    """读 api.yml [source].field（惰性加载 monitor/apiconfig.py）。

    core_engine 在 finance_macro/ 下，monitor/ 未必在 sys.path，按路径加载。
    api.yml 缺失/字段空时回落默认；仅用于源 URL 等可配置项。
    """
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "body", "utils", "apiconfig.py")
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
        _p = os.path.join(ROOT, "body", "utils", "apiconfig.py")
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
    """客观抓取财经新闻标题（实现迁 monitor/domains/news/collect.py，S2 新闻域试点）。"""
    from body.intel.news.collect import fetch_news as _f
    return _f(keywords=keywords, max_per_source=max_per_source)


# ================= 政策域 =================

def fetch_policy_events(keywords=None, hours=None, max_per_source=None):
    """fetch_policy_events（实现迁 monitor/domains/policy/collect.py，功能域拆分）。"""
    from body.intel.policy.collect import fetch_policy_events as _f
    return _f(keywords=keywords, hours=hours, max_per_source=max_per_source)



def fetch_global_news(max_per_source=15):
    """全球新闻（实现迁 monitor/domains/news/collect.py，S2 新闻域试点）。"""
    from body.intel.news.collect import fetch_global_news as _f
    return _f(max_per_source=max_per_source)


# ================= 股市域 =================

_market_clock_mod = None


def _get_market_clock():
    """懒加载 monitor/market_clock（缓存模块引用，供 _session_marker 用）。"""
    global _market_clock_mod
    if _market_clock_mod is None:
        try:
            import importlib.util as _ilu
            _p = os.path.join(ROOT, "body", "core", "crawler", "market_clock.py")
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
        db = os.path.join(ROOT, "data", "shared.db")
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
        import importlib as _il2
        _NET_MOD = _il2.import_module("body.utils.net")
    return _NET_MOD


def fetch_stock(us=None, cn=None, hk=None):
    """fetch_stock（实现迁 monitor/domains/stock/collect.py，功能域拆分）。"""
    from body.intel.stock.collect import fetch_stock as _f
    return _f(us=us, cn=cn, hk=hk)



# ================= 黄金域 =================

def fetch_gold(spot_symbol="XAU", etf="sh518880"):
    """客观抓取黄金现货+ETF（实现迁 monitor/domains/gold/collect.py，S3 黄金域）。"""
    from body.intel.gold.collect import fetch_gold as _f
    return _f(spot_symbol=spot_symbol, etf=etf)


# ================= 商品域 =================

# T68 大宗：tools_api 在 monitor/ 下，按路径惰性加载（与 _fx_commodity_series 同款），
# 加载失败返回 None → fail-closed 不估算。加载后缓存，避免重复 exec_module。
_TOOLS_API_CACHE = {"mod": None, "tried": False}
_MACRO_DATA_CACHE = {"mod": None, "tried": False}
_AGRI_DATA_CACHE = {"mod": None, "tried": False}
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
        _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
        if not os.path.exists(_tp):
            log.warning("tools_api.py 不存在: %s", _tp)
            return None
        _mon = os.path.join(ROOT, "body")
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
        _mp = os.path.join(ROOT, "body", "core", "data_engine", "macro_data.py")
        if not os.path.exists(_mp):
            log.warning("macro_data.py 不存在: %s", _mp)
            return None
        _mon = os.path.join(ROOT, "body")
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


_AGRI_KEYS = ("soybean", "corn", "wheat", "soymeal", "soyoil", "cotton", "rapeseed")


def _load_agri_data():
    """惰性加载 monitor/agriculture_data.py；失败返回 None。"""
    if _AGRI_DATA_CACHE["mod"] is not None:
        return _AGRI_DATA_CACHE["mod"]
    if _AGRI_DATA_CACHE["tried"]:
        return None
    _AGRI_DATA_CACHE["tried"] = True
    try:
        import importlib.util as _ilu
        import sys as _sys
        _ap = os.path.join(ROOT, "body", "core", "crawler", "agriculture_data.py")
        if not os.path.exists(_ap):
            log.warning("agriculture_data.py 不存在: %s", _ap)
            return None
        _mon = os.path.join(ROOT, "body")
        if _mon not in _sys.path:
            _sys.path.insert(0, _mon)
        _spec = _ilu.spec_from_file_location("_agri_data_comm", _ap)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        # 门面 agriculture_data.py 在模块级用 sys.modules[__name__] = _e 替换为域 engine
        # （S5 域拆分），_mod 仍是原门面桩（无 nass_releases 等属性）。
        # 重新读取 sys.modules 拿到替换后的域 engine（含全部采集函数）。
        _real = _sys.modules.get("_agri_data_comm")
        if _real is not None and _real is not _mod:
            _mod = _real
        _AGRI_DATA_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("agriculture_data 加载失败: %s", e)
        return None


def _agri_food_pressure(items):
    """食品价格压力：农产品篮子当日涨跌聚合（纯实时真值，无日K zscore）。

    成分缺失不计入（missing 列出）；全部缺失 → blocked（不估算）。
    """
    chg, miss = [], []
    for k in _AGRI_KEYS:
        it = items.get(k) or {}
        if it.get("price") is not None and it.get("change_pct") is not None:
            chg.append(float(it["change_pct"]))
        else:
            miss.append(k)
    if not chg:
        return {"status": "blocked", "reason": "农产品篮子无任何成分行情（数据缺失，不估算）",
                "missing": miss}
    mean_pct = round(sum(chg) / len(chg), 2)
    up = sum(1 for c in chg if c > 0)
    down = sum(1 for c in chg if c < 0)
    if mean_pct >= 0.5:
        state = "tight"
    elif mean_pct <= -0.5:
        state = "loose"
    else:
        state = "neutral"
    return {"status": "ok", "mean_change_pct": mean_pct, "state": state,
            "up": up, "down": down, "flat": len(chg) - up - down,
            "n": len(chg), "missing": miss}


def _round_or_none(v, nd=3):
    try:
        if v is None:
            return None
        return round(float(v), nd)
    except Exception:
        return None


def fetch_commodities(symbols="", days=0):
    """fetch_commodities（实现迁 monitor/domains/commodities/collect.py，功能域拆分）。"""
    from body.intel.commodities.collect import fetch_commodities as _f
    return _f(symbols=symbols, days=days)



def fetch_agriculture(limit=10, since_hours=48, symbols=""):
    """农业情报聚合（实现迁 monitor/domains/agriculture/collect.py，S5 农业域）。"""
    from body.intel.agriculture.collect import fetch_agriculture as _f
    return _f(limit=limit, since_hours=since_hours, symbols=symbols)



def fetch_ai_tech(limit=10):
    """fetch_ai_tech（实现迁 monitor/domains/ai/collect.py，功能域拆分）。"""
    from body.intel.ai.collect import fetch_ai_tech as _f
    return _f(limit=limit)



def fetch_macro_calendar(days=7, impact="", limit=60, refresh=False):
    """fetch_macro_calendar（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_macro_calendar as _f
    return _f(days=days, impact=impact, limit=limit, refresh=refresh)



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
    """fetch_credit_liquidity（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_credit_liquidity as _f
    return _f()



def _snap_key(name):
    return "snap_" + name


def _load_snapshot(name, max_age=None):
    """从 tools.db cache 表读情报快照（snap_ 前缀）。返回 {"value","ts"} 或 None。

    重启后内存缓存清空，用最近一次落库快照立即可用（stale-while-revalidate），
    避免预热窗口 fail-closed blocked；无快照返回 None（由调用方决定是否走网络）。
    """
    try:
        db = os.path.join(ROOT, "data", "shared.db")
        conn = sqlite3.connect(db, timeout=5)
        try:
            row = conn.execute("SELECT value, ts FROM cache WHERE key=?",
                               (_snap_key(name),)).fetchone()
            if not row:
                return None
            v = json.loads(row[0])
            ts = float(row[1] or 0)
            if max_age and (time.time() - ts) > max_age:
                return None
            return {"value": v, "ts": ts}
        finally:
            conn.close()
    except Exception:
        return None


def _save_snapshot(name, value):
    """写情报快照到 tools.db cache 表（尽力而为，绝不抛异常）。"""
    try:
        db = os.path.join(ROOT, "data", "shared.db")
        conn = sqlite3.connect(db, timeout=10)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache "
                         "(key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         (_snap_key(name), json.dumps(value, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


_BG = set()
_BG_LOCK = threading.Lock()


def _bg_once(name, target):
    """后台线程安全启动，同名任务去重（避免每次调用都起线程重复抓网络）。"""
    with _BG_LOCK:
        if name in _BG:
            return
        _BG.add(name)

    def _run():
        try:
            target()
        except Exception:
            pass
        finally:
            with _BG_LOCK:
                _BG.discard(name)

    threading.Thread(target=_run, daemon=True).start()


_AI_MODELS_CACHE = {"ts": 0.0, "data": None}
_TECH_CACHE = {"ts": 0.0, "data": None}
_SNAP_TTL = 7 * 86400  # 情报快照最长可用 7 天（服务重启后 DB 加载兜底，不伪造）
_SIM_TASK_DB = os.path.join(ROOT, "data", "trade.db")  # 模拟盘异步任务存储
_SIM_TASK_SCHEMA_LOCK = threading.Lock()
_SIM_TASK_SCHEMA_READY = set()
_SIM_STEP_LOCK = threading.Lock()
_SIM_STEP_ACTIVE = None
_SIM_STEP_OWNER = uuid.uuid4().hex
_SIM_STEP_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sim-round")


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
# AA 榜单镜像：garo-pro/aa-leaderboards 每日用官方 AA Data API（free tier）抓取后落到
# raw.githubusercontent.com（artificialanalysis.ai 直连在本容器不可达）。
_AA_SNAPSHOT_URL = "https://raw.githubusercontent.com/garo-pro/aa-leaderboards/main/internal/llms.json"
# LMArena Elo 镜像：ridgebench.com 每日聚合 LM Arena（openlm.ai/chatbot-arena）快照 CSV。
_LMARENA_LEDGER_URL = "https://ridgebench.com/api/ledger.csv"
# LLM-Stats：api.llm-stats.com / llm-stats.com 无公开榜单 API（Cloudflare Turnstile），暂不可达
_LLM_STATS_URLS = [
    "https://llm-stats.com/api/leaderboard",
    "https://api.llm-stats.com/api/v1/leaderboard",
]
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
    txt = _ugi_fetch_text()
    if txt is None:
        return None
    out = _ugi_parse_rows(txt)
    if out is None:
        return None
    return _ugi_dedup(out)


def _ugi_fetch_text():
    """抓取 UGI-Leaderboard CSV 文本（首个可达镜像）；失败/无 200 → None。"""
    txt = None
    for u in _UGI_URLS:
        try:
            r = creq.get(u, timeout=40, impersonate="chrome")
            if r.status_code == 200:
                txt = r.text.lstrip(chr(0xfeff))
                break
        except Exception:
            continue
    return txt


def _ugi_parse_rows(txt):
    """解析 UGI CSV 文本 → 条目列表；格式无效/为空 → None。"""
    import csv as _csv
    import io as _io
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
        entry = _ugi_row_to_entry(row)
        if entry is not None:
            out.append(entry)
    if not out:
        return None
    return out


def _ugi_row_to_entry(row):
    """单行 → 条目 dict；UGI 缺失或模型名为空 → None。"""
    def f(i):
        try:
            return float(row[i])
        except Exception:
            return None

    ugi = f(12)
    if ugi is None:
        return None
    model = (row[0] or "").strip()
    if not model:
        return None
    return {"model": model,
            "org": model.split("/")[0] if "/" in model else "",
            "release": row[2].strip(), "test": row[3].strip(),
            "params": f(6), "ugi": ugi,
            "writing": f(11), "natint": f(20),
            "thinking": row[48].strip() if len(row) > 48 else "",
            "url": row[1].strip()}


def _ugi_dedup(out):
    """按测试日期倒序 + UGI 降序排序，同基础模型 reasoning 模板去重。"""
    import datetime as _dt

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

def _fetch_aa():
    """Artificial Analysis LLM 榜单（官方 Data API free tier 的每日快照）。

    garo-pro/aa-leaderboards 每日用官方 AA Data API 抓取并落到 raw.githubusercontent.com
    （artificialanalysis.ai 直连在本容器不可达，走公开快照）。800 模型，仅保留含
    Intelligence Index 分值的（187），按指数降序。失败 → None（调用方降级）。
    """
    try:
        r = creq.get(_AA_SNAPSHOT_URL, timeout=60, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    models = d.get("models") or []
    out = []
    for m in models:
        ev = m.get("evaluations") or {}
        v = ev.get("artificial_analysis_intelligence_index")
        if v is None:
            continue
        out.append({"model": m.get("name") or "",
                    "org": (m.get("creator") or {}).get("name") or "",
                    "ai_index": v, "date": m.get("release_date") or ""})
    if not out:
        return None
    out.sort(key=lambda x: x["ai_index"] or 0, reverse=True)
    return out


def _fetch_lmarena():
    """LMArena（Chatbot Arena）Elo 榜（openlm.ai 聚合快照 CSV）。

    ridgebench.com/api/ledger.csv：rank/name/lab + AA 指数 + Arena Elo（LM Arena 源
    openlm.ai/chatbot-arena，每日更新）。lmarena.ai 直连在本容器不可达，走公开快照。
    只取有 Arena Elo 的行，按 Elo 降序。失败 → None（调用方降级）。
    """
    import csv as _csv
    import io as _io
    import re as _re
    try:
        r = creq.get(_LMARENA_LEDGER_URL, timeout=40, impersonate="chrome")
        if r.status_code != 200:
            return None
        text = r.text
    except Exception:
        return None
    m = _re.search(r"last_updated=(\S+)", text)
    as_of = (m.group(1)[:10] if m else "")
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    try:
        rows = list(_csv.DictReader(_io.StringIO("\n".join(lines))))
    except Exception:
        return None
    out = []
    for row in rows:
        elo = row.get("arena") or ""
        if not elo:
            continue
        try:
            elo_v = float(elo)
        except Exception:
            continue
        out.append({"model": row.get("name") or "", "org": row.get("lab") or "",
                     "elo": int(elo_v), "rank": row.get("rank") or "", "date": as_of})
    if not out:
        return None
    out.sort(key=lambda x: x["elo"] or 0, reverse=True)
    return out


def _fetch_llm_stats():
    """LLM-Stats 榜单。api.llm-stats.com / llm-stats.com 无公开榜单 API
    （Cloudflare Turnstile 人机验证），尝试后返回 None（调用方降级保留）。"""
    for u in _LLM_STATS_URLS:
        try:
            r = creq.get(u, timeout=15, impersonate="chrome")
            if r.status_code == 200:
                # 仅当确实返回可解析的榜单 JSON 才算可用，否则继续视为不可达
                d = r.json()
                if isinstance(d, dict) and (d.get("models") or d.get("data") or d.get("items")):
                    return d
        except Exception:
            continue
    return None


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
            m.get("test") if src_id == "hf_ugi" else (m.get("created") or m.get("date"))), strong(m)), reverse=True)
    return sorted(models, key=strong, reverse=True)


def _apply_sort(out, sort):
    """对已抓取结果按 sort 排序（不改缓存原始数据）。"""
    if sort not in ("strong", "latest"):
        sort = "strong"
    out2 = dict(out)
    out2["sources"] = [dict(s, models=_sort_models(s["id"], s["models"], sort)) for s in out["sources"]]
    return out2


def fetch_ai_models(refresh=False, sort="strong"):
    """fetch_ai_models（实现迁 monitor/domains/ai/collect.py，功能域拆分）。"""
    from body.intel.ai.collect import fetch_ai_models as _f
    return _f(refresh=refresh, sort=sort)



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
    # SRC-2：与 domains.ai.collect（_ITHOME_RSS line 118 / _CHIP_KW line 119）同步；
    # core_engine 原引用未定义的 _ITHOME_RSS/_CHIP_KW → NameError → chip_news=[]（降级"芯片动态"）。
    # 函数内定义避免循环 import（collect.py import core_engine）。
    _ITHOME_RSS = "https://www.ithome.com/rss/"
    _CHIP_KW = r"芯片|半导体|制程|EUV|光刻|晶圆|晶片|NVIDIA|英伟达|AMD|台积电|TSMC|处理器|算力|GPU|HBM|封装|晶圆厂"
    items = []
    try:
        # SRC-2：网络瞬时超时/抖动容忍（重试 2 次 + 退避），避免 chip_news 偶发空降级。
        _resp = None
        for _a in range(3):
            try:
                _resp = creq.get(_ITHOME_RSS, timeout=25, impersonate="chrome")
                if _resp.status_code == 200:
                    break
            except Exception:
                if _a < 2:
                    import time as _t
                    _t.sleep(0.8)
        if _resp is not None and _resp.status_code == 200:
            for it in _re.findall(r'<item>(.*?)</item>', _resp.text, _re.S)[:80]:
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
    """fetch_tech_frontier（实现迁 monitor/domains/ai/collect.py，功能域拆分）。"""
    from body.intel.ai.collect import fetch_tech_frontier as _f
    return _f(refresh=refresh, papers=papers, repos=repos, chip_papers=chip_papers, chip_news=chip_news)



# ================= 基金域 =================

def fetch_fund(etf=None, offsite=None):
    """fetch_fund（实现迁 monitor/domains/fund/collect.py，功能域拆分）。"""
    from body.intel.fund.collect import fetch_fund as _f
    return _f(etf=etf, offsite=offsite)



def _sim_task_conn():
    """Open the trade DB used for durable sim-round task status/results."""
    os.makedirs(os.path.dirname(_SIM_TASK_DB), exist_ok=True)
    conn = sqlite3.connect(_SIM_TASK_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_sim_task_store():
    """Persist task state and mark tasks from dead MCP processes interrupted."""
    db_key = os.path.abspath(_SIM_TASK_DB)
    if db_key in _SIM_TASK_SCHEMA_READY:
        return
    with _SIM_TASK_SCHEMA_LOCK:
        if db_key in _SIM_TASK_SCHEMA_READY:
            return
        conn = _sim_task_conn()
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS sim_round_tasks (
                task_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                owner_pid INTEGER NOT NULL,
                mode TEXT NOT NULL,
                instruction TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
            columns = {r[1] for r in conn.execute("PRAGMA table_info(sim_round_tasks)")}
            if "owner_pid" not in columns:
                conn.execute("ALTER TABLE sim_round_tasks ADD COLUMN owner_pid INTEGER NOT NULL DEFAULT 0")
            # 多个服务进程可共享 trade.db。只将确实不存在的 owner PID 对应任务
            # 标为 interrupted，避免新进程误判另一个仍在工作的服务任务。
            owners = conn.execute("""SELECT DISTINCT owner_id,owner_pid FROM sim_round_tasks
                                    WHERE status IN ('pending','running')""").fetchall()
            dead_owners = []
            for owner_id, owner_pid in owners:
                try:
                    os.kill(int(owner_pid), 0)
                except (OSError, TypeError, ValueError):
                    if owner_id != _SIM_STEP_OWNER:
                        dead_owners.append(owner_id)
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for owner_id in dead_owners:
                conn.execute("""UPDATE sim_round_tasks
                                SET status='interrupted',
                                    error='MCP process exited before task completion',
                                    updated_at=?
                                WHERE status IN ('pending','running') AND owner_id=?""",
                             (now, owner_id))
            conn.commit()
            _SIM_TASK_SCHEMA_READY.add(db_key)
        finally:
            conn.close()


def _submit_sim_round_step(instruction, mode):
    """异步运行完整确定性决策链，避免 MCP 客户端 120s 超时丢失结果。

    同一 MCP 进程同时只允许一轮执行；重复提交在运行中返回现有 task_id，
    防止客户端超时重试造成重复决策/交易。任务结果驻留内存供轮询读取。
    """
    global _SIM_STEP_ACTIVE
    _ensure_sim_task_store()
    with _SIM_STEP_LOCK:
        if _SIM_STEP_ACTIVE:
            active = _sim_round_status(_SIM_STEP_ACTIVE)
            if active.get("status") in ("pending", "running"):
                return {"status": "pending", "task_id": _SIM_STEP_ACTIVE,
                        "deduplicated": True}
        conn = _sim_task_conn()
        try:
            # Cross-process/API retry dedup: reuse any task whose owner PID is still alive.
            active = conn.execute("""SELECT task_id,owner_pid FROM sim_round_tasks
                                    WHERE status IN ('pending','running')
                                    ORDER BY created_at LIMIT 1""").fetchone()
            if active:
                try:
                    os.kill(int(active["owner_pid"]), 0)
                except (OSError, TypeError, ValueError):
                    active = None
                if active:
                    return {"status": "pending", "task_id": active["task_id"],
                            "deduplicated": True}
            task_id = "sim_" + uuid.uuid4().hex[:12]
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # owner_pid 先以 0 占位，worker 启动后回填真实 pid（见下）。
            conn.execute("""INSERT INTO sim_round_tasks
                (task_id,owner_id,owner_pid,mode,instruction,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (task_id, _SIM_STEP_OWNER, 0, mode, str(instruction or ""),
                 "pending", now, now))
            conn.commit()
        finally:
            conn.close()
        _SIM_STEP_ACTIVE = task_id
    return _sim_spawn_worker(task_id, mode, instruction)


def _sim_spawn_worker(task_id, mode, instruction):
    """决策链在独立子进程执行（start_new_session=True 脱离本进程会话/进程组）：
    使 MCP 主进程因宿主断开 stdin（stdio EOF）而退出时不连带杀死进行中的决策，
    根治 sim 任务被标 interrupted 的问题。结果仍写 trade.db，_sim_round_status
    从 DB 读取，重启后的新进程同样能查到。
    """
    worker = os.path.join(ROOT, "finance_macro", "workers", "sim_round_worker.py")
    log_path = os.path.join(ROOT, "logs", "sim_round_worker.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
    except Exception:
        log_path = os.devnull
    try:
        proc = subprocess.Popen(
            [sys.executable, worker, task_id, _SIM_STEP_OWNER, mode,
             str(instruction or ""), _SIM_TASK_DB],
            stdout=subprocess.DEVNULL,
            stderr=open(log_path, "a", buffering=1),
            start_new_session=True, cwd=ROOT)
    except Exception as exc:
        log.warning("sim_round worker 启动失败 task=%s: %s", task_id, exc)
        return {"status": "error", "task_id": task_id,
                "error": "worker_spawn_failed: %s" % type(exc).__name__}
    conn = _sim_task_conn()
    try:
        conn.execute("UPDATE sim_round_tasks SET owner_pid=?,updated_at=? "
                     "WHERE task_id=? AND owner_id=?",
                     (proc.pid, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      task_id, _SIM_STEP_OWNER))
        conn.commit()
    finally:
        conn.close()
    return {"status": "pending", "task_id": task_id, "deduplicated": False}

def _sim_round_status(task_id):
    """查模拟任务状态（status/task_id/created/updated/result/error）；未知 task_id → blocked。"""
    if not task_id:
        return {"status": "blocked", "reason": "unknown_task"}
    _ensure_sim_task_store()
    conn = _sim_task_conn()
    try:
        row = conn.execute("SELECT * FROM sim_round_tasks WHERE task_id=?",
                           (str(task_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"status": "blocked", "reason": "unknown_task"}
    out = {"status": row["status"], "task_id": row["task_id"],
           "created_at": row["created_at"], "updated_at": row["updated_at"]}
    if row["status"] == "done":
        try:
            out["result"] = json.loads(row["result_json"] or "null")
        except Exception:
            out.update({"status": "error", "error": "invalid_persisted_result"})
    if row["error"]:
        out["error"] = row["error"]
    return out


def _load_trade_engine():
    """加载 monitor/trade_engine 域引擎；文件不存在 → None（调用方转 blocked）。"""
    import importlib.util as _ilu
    import sys as _sys
    _tp = os.path.join(ROOT, "body", "strategy", "sim_trade", "trade_engine.py")
    if not os.path.exists(_tp):
        return None
    _mon_dir = os.path.join(ROOT, "body", "strategy", "sim_trade")
    if _mon_dir not in _sys.path:
        _sys.path.insert(0, _mon_dir)  # trade_engine / sim_round_step(确定性编排) 的 plain import
    _spec = _ilu.spec_from_file_location("_trade_engine", _tp)
    _te = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_te)
    # 门面 trade_engine.py 在模块级用 sys.modules[__name__] = _e 替换为域 engine
    # （S6 域拆分），_te 仍是原门面桩（无 get_active_account 等属性）。
    # 重新读取 sys.modules 拿到替换后的域 engine（含全部交易函数）。
    _real_te = _sys.modules.get("_trade_engine")
    if _real_te is not None and _real_te is not _te:
        _te = _real_te
    return _te


def _trade_active_or_new(_te, mode, leverage, ptr):
    """取 mode 对应轨活跃账户，无则 start_round 新建；返回 (account_id, err)。"""
    # T17：按 mode 定向取对应轨活跃账户（不再忽略 mode 取全局最近账户，避免双轨误开仓）
    acc = _te.get_active_account(mode)
    if acc:
        return acc["id"], None
    r = _te.start_round(mode or "high_pressure", leverage=leverage,
                        profit_target_ratio=ptr)
    if r.get("status") != "ok":
        return None, r
    return r["account_id"], None


def _trade_wake_condition(_te, kw):
    """wake_condition：注册条件唤醒任务并生成轮询脚本提示（逐字搬移）。"""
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
    from body.external.webui.wake_engine import wake_poll_script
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


def _trade_apply_cost(_te, kw):
    """apply_cost：统一扣款入口（高压轨；仅测试/诊断用，typed code 确定性计算）。"""
    acc = _te.get_active_account(kw.get("mode"))
    if not acc:
        return {"status": "blocked", "reason": "no_active_account"}
    flags = kw.get("flags") or []
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except Exception:
            return {"status": "blocked", "reason": "invalid_flags"}
    return _te.apply_cost(acc["id"], float(kw.get("amount") or 0.0),
                          flags=flags, kind=kw.get("kind") or "penalty",
                          reason=kw.get("reason") or "apply_cost")


def _trade_correction_review(kw):
    """correction_review/correction_review_submit：异步审查入队（只读不落地交易）。"""
    ctx = _rf.build_review_ctx(kw)
    if "_invalid" in ctx:
        return ctx["_invalid"]
    tid = _rf.submit_review(ctx)
    return {"status": "pending", "task_id": tid,
            "note": "审查已入队（后台 LLM，只读不落地交易）；轮询 correction_review_status(task_id)"}


def fetch_trade(op, **kw):
    """模拟盘交易（双轨制，确定性非 LLM）：复用 monitor/trade_engine.py，不新建实现。

    op ∈ open/close/summary/detail/sim_round_step/wake_soon/wake_fire/wake_list/wake_due/wake_cancel，与 WebUI /sim-trade、agent_tree 决策层同一来源。
    fail-closed：无活跃账户 no_active_account；取价失败 no_quote；乘数缺失 unknown_contract。
    全程模拟盘，仅供验证预测胜率，不构成投资建议。
    """
    _te = _load_trade_engine()
    if _te is None:
        return {"status": "blocked", "reason": "monitor/trade_engine.py 不存在"}

    try:
        if op == "open":
            aid, err = _trade_active_or_new(_te, kw.get("mode"), kw.get("leverage"),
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
            return _submit_sim_round_step(kw.get("instruction"),
                                          kw.get("mode") or "high_pressure")
        if op == "sim_round_status":
            return _sim_round_status(kw.get("task_id"))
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
            return _trade_wake_condition(_te, kw)
        if op == "wake_relaunch":
            return _te.relaunch_wake(kw.get("task_id"))
        if op == "unfreeze":
            # 人工解冻（需复盘 JSON，typed code 校验；非法 → blocked）
            acc = _te.get_active_account(kw.get("mode"))
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.unfreeze_account(acc["id"], kw.get("review_json"))
        if op == "debt":
            # 只读：高压轨债务/冻结快照
            acc = _te.get_active_account(kw.get("mode"))
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.get_account_debt(acc["id"])
        if op == "apply_cost":
            return _trade_apply_cost(_te, kw)
        if op in ("correction_review", "correction_review_submit"):
            return _trade_correction_review(kw)
        if op == "correction_review_status":
            return _rf.get_review(kw.get("task_id"))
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
        _p = os.path.join(ROOT, "body", "core", "crawler", "relationship.py")
        if not os.path.exists(_p):
            return {"status": "error", "reason": "monitor/relationship.py 不存在"}
        _mon_dir = os.path.join(ROOT, "body")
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
        _tp = os.path.join(ROOT, "body", "strategy", "sim_trade", "trade_engine.py")
        _mon_dir = os.path.join(ROOT, "body", "strategy", "sim_trade")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _spec = _ilu.spec_from_file_location("_trade_engine", _tp)
        _TE_MOD = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_TE_MOD)
        # 门面 trade_engine.py 用 sys.modules[__name__] = _e 替换为域 engine；
        # _TE_MOD 仍是原门面桩，需取替换后的真实 engine。
        _real_te = _sys.modules.get("_trade_engine")
        if _real_te is not None and _real_te is not _TE_MOD:
            _TE_MOD = _real_te
    return _TE_MOD


def fetch_monte_carlo(asset="GC=F", days=7, simulations=10000, current_price=None,
                      event_shock=None, render_chart=0, use_fedwatch=0,
                      target_price=None, drift_model="gbm",
                      mean_price=None, reversion_speed=0.1, reversion_band=None,
                      vol_method="sample", window=120, vol_model="hist",
                      jump=None, vol_style="scale"):
    """Monte Carlo 概率推演（实现迁 finance_macro/_shared/quant/monte_carlo.py，S5 共享量化层）。"""
    from body._shared.quant.monte_carlo import fetch_monte_carlo as _f
    return _f(asset=asset, days=days, simulations=simulations, current_price=current_price,
              event_shock=event_shock, render_chart=render_chart, use_fedwatch=use_fedwatch,
              target_price=target_price, drift_model=drift_model, mean_price=mean_price,
              reversion_speed=reversion_speed, reversion_band=reversion_band,
              vol_method=vol_method, window=window, vol_model=vol_model,
              jump=jump, vol_style=vol_style)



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
    """打开 fx.db，建 fx_daily/fx_meta 表；返回 sqlite3.Row 连接。"""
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
    hit, value = _fx_em_list_cached()
    if hit:
        return value
    pairs = _fx_em_list_fetch()
    _fx_em_list_store(pairs)
    _FX_MEM["pairs"] = pairs
    return pairs


def _fx_em_list_cached():
    """返回 (hit, value)：内存/DB 今日缓存命中返回 True；否则 miss。"""
    if "pairs" in _FX_MEM:
        return True, _FX_MEM["pairs"]
    conn = _fx_conn()
    try:
        row = conn.execute("SELECT value, updated FROM fx_meta WHERE key='pairs'").fetchone()
        if row and row["updated"] and row["updated"] >= _fx_today():
            _FX_MEM["pairs"] = json.loads(row["value"])
            _record_health("东财-外汇货币对", True)
            return True, _FX_MEM["pairs"]
        # 今日已确认不可达 → 不再打网络，直接用内置清单
        row = conn.execute("SELECT updated FROM fx_meta WHERE key='pairs_failed'").fetchone()
        if row and row["updated"] and row["updated"] >= _fx_today():
            _FX_MEM["pairs"] = {}
            return True, {}
    finally:
        conn.close()
    return False, None


def _fx_em_list_fetch():
    """网络抓取东财外汇板块货币对（最多 4 轮退避重试）；返回 pairs dict。"""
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
    return pairs


def _fx_em_list_store(pairs):
    """写回 fx_meta（成功 pairs / 失败 pairs_failed）+ 源健康登记。"""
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
        _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
        if not os.path.exists(_tp):
            return []
        _mon_dir = os.path.join(ROOT, "body")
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
        _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
        if not os.path.exists(_tp):
            return {"status": "error", "reason": "monitor/tools_api.py 不存在"}
        _mon_dir = os.path.join(ROOT, "body")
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
    """fetch_employment（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_employment as _f
    return _f(country=country, spark_points=spark_points)



def fetch_macro_cycle(economies=None, with_curves=False, render_chart=False):
    """fetch_macro_cycle（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_macro_cycle as _f
    return _f(economies=economies, with_curves=with_curves, render_chart=render_chart)




# ---- 统一 core_engine 模块身份（S7）----
# core_engine 可能以顶层 `core_engine` 或包路径 `finance_macro.core_engine` 被加载
# （finance_macro 目录在 sys.path 时顶层 import 与包 import 会各建一份模块对象，
# 导致域模块与测试/调用方各持一份全局状态、monkeypatch 无法命中）。
# 无论哪种名字先加载，都把两个名字指向同一模块对象，行为零改动。
import sys as _sys
_mod = _sys.modules[__name__]
_sys.modules.setdefault("core_engine", _mod)
_sys.modules.setdefault("finance_macro.core_engine", _mod)
