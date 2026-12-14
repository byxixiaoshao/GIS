"""Webapp 数据层：用进程内 TTL 缓存包住引擎只读函数，避免每次请求都打网络/重查库。

复用 monitor 根目录的引擎模块（stock_engine/fund_engine/market_data/news_engine/ui）。
FastAPI 只读 SQLite，与 Streamlit 并行安全（SQLite 多读）。
"""
import logging
import os
import sys
import sqlite3
import threading
import time
from cachetools import TTLCache

log = logging.getLogger("webapp.deps")

# 让 webapp 能 import monitor 根目录的引擎模块
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 宏观/地缘：金融宏观模块在工作区根的 finance_macro/。monitor/ 可能被当作包导入
# （包名 monitor），此时 __file__ 在包内，需要往上多回溯一级才到工作区根。
_here = os.path.dirname(os.path.abspath(__file__))
_forbidden_root = os.path.dirname(_here)
if os.path.basename(_forbidden_root) == "monitor":
    _WS = os.path.dirname(_forbidden_root)
else:
    _WS = _forbidden_root
_FM_DIR = os.path.join(_WS, "finance_macro")
for _p in (_FM_DIR,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server_config

# ---- 缓存：快照/新闻/事件 20s；market 行情为日线，单独用长 TTL，避免每 20s 重打一次慢网络 ----
_cache = TTLCache(maxsize=256, ttl=20)
# 慢源（market 现打网络，13s/次）用 10 分钟 TTL；改为 stale-while-revalidate：
# TTL 内命中，过期立即返回旧值并后台线程刷新（页面永不阻塞网络，且数据常青）。
_slow = {}
_SLOW_TTL = 600
# 关键词搜索是全表 LIKE，较重；60s 短 TTL 挡住输入联想式的连击
_search = TTLCache(maxsize=64, ttl=60)


def cached_search(key, fn, *args, **kwargs):
    """搜索专用短 TTL 缓存（结果随库更新而变，TTL 不能长）。"""
    k = (key, args, tuple(sorted(kwargs.items())))
    v = _search.get(k)
    if v is None:
        v = fn(*args, **kwargs)
        _search[k] = v
    return v


def cached(key, fn, *args, **kwargs):
    """简单 TTL 缓存：命中直接返回，未命中调用 fn 并写入。"""
    k = (key, args, tuple(sorted(kwargs.items())))
    v = _cache.get(k)
    if v is None:
        v = fn(*args, **kwargs)
        _cache[k] = v
    return v


def cached_slow(key, fn, *args, **kwargs):
    """慢源专用长 TTL 缓存（日线行情不需要频繁刷新），stale-while-revalidate：

    TTL 内直接返回缓存；过期立即返回旧值并后台线程刷新（不阻塞请求）。
    """
    k = (key, args, tuple(sorted(kwargs.items())))
    now = time.time()
    ent = _slow.get(k)
    if ent is not None:
        if now - ent["ts"] < server_config.get("cache.slow_ttl_sec", _SLOW_TTL):
            return ent["data"]
        if not ent.get("refreshing"):
            ent["refreshing"] = True
            threading.Thread(target=_refresh_slow, args=(k, fn, args, kwargs),
                             daemon=True).start()
        return ent["data"]
    v = fn(*args, **kwargs)
    _slow[k] = {"ts": now, "data": v, "refreshing": False}
    return v


def _refresh_slow(k, fn, args, kwargs):
    """慢源后台刷新：拉新值回填缓存，失败保留旧值。"""
    try:
        v = fn(*args, **kwargs)
        _slow[k] = {"ts": time.time(), "data": v, "refreshing": False}
    except Exception as e:
        log.warning("慢源后台刷新失败 %s: %s", k, e)
        ent = _slow.get(k)
        if ent:
            ent["refreshing"] = False


def invalidate():
    """手动刷新时清空缓存。"""
    _cache.clear()
    _slow.clear()


# ---- 引擎快照（缓存包装） ----
def market_snapshot(chart_points=60):
    from market_data import get_snapshot
    return cached_slow("market", get_snapshot, chart_points)


def dated_history():
    """带日期的历史序列（金价走势页用），走慢源长 TTL 缓存。"""
    from market_data import get_dated_history
    return cached_slow("dated", get_dated_history)


def gold_intraday(klt=5):
    """伦敦金分时（分钟级，东财源自带 60s 缓存）。金价走势页分时视图。"""
    from market_data import gold_intraday as _fetch
    return cached("gold_intraday", _fetch, klt)


def source_warnings():
    """当前不可达的数据源列表（供顶部黄牌告警）。短 TTL 缓存。"""
    from source_health import snapshot
    return cached_slow("source_warnings", snapshot)


def stock_snapshot():
    from stock_engine import get_snapshot
    return cached("stock", get_snapshot)


def fund_snapshot():
    from fund_engine import get_snapshot
    return cached("fund", get_snapshot)


def load_news(limit=3000, hours=None):
    """hours=N 时只读最近 N 小时（data_helpers.load_news 内按本地时间过滤）。"""
    from data_helpers import load_news
    return cached("news", load_news, limit, hours)


def news_count(hours=24):
    """最近 N 小时新闻总数（首页统计条用，避免为取计数拉 400 行）。"""
    from data_helpers import news_count
    return cached("news_count", news_count, hours)


def load_events(limit=500):
    from data_helpers import load_events
    return cached("events", load_events, limit)


def load_events_full(limit=500):
    """高影响事件 + 影响区间/相关性/可信度（D 展示）。前 6 列与 load_events 一致。"""
    from data_helpers import load_events_full
    return cached("events_full", load_events_full, limit)


# D：影响区间筛选项（value = impact_horizon 枚举）
HORIZON_FILTERS = [
    ("全部", "全部区间"),
    ("day_0", "当日"),
    ("day_1_3", "次日~3日"),
    ("week_1", "1周"),
    ("month_1", "1月"),
    ("quarter_1", "1季"),
]


def horizon_match(row_horizon, wanted):
    """影响区间筛选：row_horizon 为 NULL（老事件）仅匹配「全部」。"""
    return wanted in ("全部", "") or row_horizon == wanted


def relevance_tier(rel):
    """相关性 → 高/中/低（rel 为 NULL 的老事件归入「低」）。"""
    if rel is None:
        return "低"
    return "高" if rel >= 4 else ("中" if rel >= 3 else "低")


def news_search(keyword, limit=2000):
    from news_engine import search_news
    return cached_search("news_search", search_news, keyword, limit)


# ---- 宏观政策（读 tools.db 的 policies 表）----

def load_policies(limit=2000):
    """从 tools.db 读取全部政策（时间倒序）。返回 list[dict]。"""
    from tools_api import DB_PATH as TOOLS_DB
    conn = sqlite3.connect(TOOLS_DB)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, title, source, publish_time, region, content, url "
            "FROM policies ORDER BY publish_time DESC, id DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        # 表不存在（未运行 fetch_policies.py）时返回空
        return []
    finally:
        conn.close()


def policy_sources(policies):
    """提取政策来源去重列表（供筛选下拉）。"""
    return sorted({p["source"] for p in policies if p.get("source")})


# ---- 汇率（多国货币实时行情，独立大板块）----

def tech_sector():
    """科技产业行情（NVDA/MSFT/AAPL + SOXX/BOTZ，yfinance→新浪回退）。SWR 10 分钟。"""
    import tools_api
    return cached_slow("tech_sector", tools_api.get_tech_sector_data)


def tech_news(limit=10):
    """科技新闻（Hacker News 入库 + 库内科技分类）。SWR 10 分钟。"""
    import tools_api
    return cached_slow("tech_news_%d" % int(limit), tools_api.get_tech_news, int(limit))


def macro_calendar(days=7, impact="high"):
    """宏观数据日历（ForexFactory 本周 + macro_events），SWR 10 分钟。"""
    import core_engine
    return cached_slow("macro_cal_%d_%s" % (int(days), impact),
                       core_engine.fetch_macro_calendar, int(days), impact or "high")


def credit_liquidity():
    """信用/流动性深度（FRED CSV：HY OAS + SOFR + 美债曲线），SWR 10 分钟。"""
    import core_engine
    return cached_slow("credit_liquidity", core_engine.fetch_credit_liquidity)


def _warm_credit():
    """后台预热信用数据（首次 FRED 冷算约 26s，预热后页面不阻塞）。"""
    try:
        credit_liquidity()
    except Exception:
        pass


threading.Thread(target=_warm_credit, daemon=True).start()


def tech_frontier(papers=15, repos=10, chip_papers=8, chip_news=8):
    """科技前沿（arxiv AI/芯片论文 + GitHub 热门仓库 + 芯片动态）。SWR 10 分钟。"""
    import core_engine
    return cached_slow("tech_frontier_%d_%d_%d_%d" % (papers, repos, chip_papers, chip_news),
                       core_engine.fetch_tech_frontier, papers, repos, chip_papers, chip_news)


def ai_models():
    """AI 前沿模型榜（OpenCompass CompassBench），SWR 10 分钟。"""
    import core_engine
    return cached_slow("ai_models", core_engine.fetch_ai_models)


def forex():
    """核心汇率对实时行情（美元指数 + 中美 + 欧/日/英/澳/加/瑞等主要货币）。

    返回 dict（tools_api.get_forex_data 反序列化），含 pairs/impact_note。
    网络慢源，复用 cached_slow 长 TTL 缓存。
    """
    import json
    from tools_api import get_forex_data
    raw = cached_slow("forex", get_forex_data)
    try:
        d = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        d = {}
    return d if isinstance(d, dict) else {}


def fx_pair_chart(base="USD", quote="CNY", days=0):
    """任意货币对的历史汇率图表规格（WebUI /fx 页面用）。

    数据来自 core_engine.fx_history（东财日频 K 线 + USDX 三角换算 + fx.db 缓存），
    days=0 表示全部可用历史（上限 FX_MAX_DAYS=3000 天，约 11 年）。
    返回 {"spec": 图表 JSON, "pair", "rate", "change_pct", "from", "to", "points", "error"}。
    """
    key = ("fx_chart", str(base).upper(), str(quote).upper(), int(days or 0))
    hit = _cache.get(key)
    if hit is not None:
        return hit
    from core_engine import FX_MAX_DAYS, fx_history

    days = int(days or 0) or FX_MAX_DAYS
    days = max(1, min(days, FX_MAX_DAYS))
    spec = {"base": str(base or "").upper(), "quote": str(quote or "").upper()}
    try:
        hist = fx_history(spec["base"], spec["quote"], days)
    except Exception as e:
        log.warning("汇率历史查询失败 %s: %s", key[1:], e)
        hist = []
    if hist:
        first, last = hist[0][1], hist[-1][1]
        spec.update({
            "xType": "time", "height": 400, "title": spec["base"] + "/" + spec["quote"],
            "series": [{"name": spec["base"] + "/" + spec["quote"], "type": "line",
                        "data": [[d, round(v, 6)] for d, v in hist]}],
            "from": hist[0][0], "to": hist[-1][0], "points": len(hist),
            "rate": round(last, 6), "first": round(first, 6),
            "change_pct": round((last - first) / first * 100, 2) if first else 0.0,
            "high": round(max(v for _, v in hist), 6),
            "low": round(min(v for _, v in hist), 6),
        })
    else:
        spec["error"] = "该币种对暂无历史数据（需有 USDXxx 美元基准序列）"
    out = {"spec": spec, "max_days": FX_MAX_DAYS,
           "currencies": fx_currency_list()}
    _cache[key] = out
    return out


def fx_currency_list():
    """全量货币清单（WebUI 币种下拉用）：{"usable":[...], "all":[...], "pairs":{...}, "names":{...}}。

    币种中文名由 core_engine.fx_currencies 给出（远端列表不可达时用内置映射兜底）。
    """
    key = "fx_currency_list"
    hit = _slow.get(key)
    if hit is not None:
        return hit
    try:
        from core_engine import fx_currencies
        d = fx_currencies()
    except Exception as e:
        log.warning("货币清单查询失败: %s", e)
        d = {"usable": [], "all": [], "pairs": {}}
    d.setdefault("names", {"USD": "美元", "CNY": "人民币"})
    _slow[key] = d
    return d


# ---- 宏观 / 地缘政治（大宗商品 + 地缘风险指数 + 近期驱动新闻）----

def macro_geo(hours=24):
    """返回 {'global_markets', 'geo_risk', 'hours'}。

    大宗商品/汇率已从宏观页移除（有独立的 /commodities 与 /fx 分页），这里只取
    全球指数/港股（网络慢源，cached_slow TTL 缓存）与地缘风险指数（扫 news.db）。
    geo_risk['hits_detail'] 已由 core_engine 脱敏。
    """
    from core_engine import calculate_geopolitical_risk
    from tools_api import get_global_markets
    import json

    raw = cached_slow("global_markets", get_global_markets)
    try:
        gmk = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        gmk = {}
    return {
        "global_markets": gmk if isinstance(gmk, dict) else {},
        # 地缘风险指数扫 news.db（快），但 macro-geo-refresh 每 60s 自动请求一次，
        # 不缓存的话每次都全表扫关键词；按 hours 分键进慢源 TTL。
        "geo_risk": cached_slow("geo_risk", calculate_geopolitical_risk, hours=hours) or {},
        "hours": hours,
    }


# ---- 多因子雷达：全球流动性 / 事件雷达 / 宏观指标 / 市场广度 ----

def _load_json(key, fn, slow=True, *args, **kwargs):
    """调 tools_api 工具（返回 JSON 字符串）并反序列化为 dict；网络慢源用长 TTL。"""
    import json
    raw = cached_slow(key, fn, *args, **kwargs) if slow else cached(key, fn, *args, **kwargs)
    try:
        return json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return {}


def global_liquidity():
    """全球流动性代理（美元/美债收益率/比特币/黄金期货 + 风险偏好）。慢源长 TTL。"""
    from tools_api import get_global_liquidity
    return _load_json("liquidity", get_global_liquidity, slow=True)


def event_tag_counts(hours=24):
    """事件雷达：近 N 小时入库新闻分类/地域计数。本地快源短 TTL。"""
    from tools_api import get_event_tag_counts
    return _load_json("event_radar", get_event_tag_counts, slow=False, hours=hours)


def macro_indicators(region="all"):
    """分区域宏观指标（政策频次 + 美国利率代理）。US 代理现打网络，用慢源长 TTL。"""
    from tools_api import get_macro_indicators
    return _load_json("macro_ind", get_macro_indicators, slow=True, region=region)


def geo_risk(hours=24):
    """地缘风险指数（只扫本地 news.db，不拉商品/汇率）。轻量版 macro_geo。"""
    from core_engine import calculate_geopolitical_risk
    return cached("geo_risk", calculate_geopolitical_risk, hours) or {}


def market_breadth():
    """市场广度：按 market 统计涨/跌/平家数（基于 stock_engine 快照的 change_pct）。

    返回 {"by_market":{市场:{advancers,decliners,flat,total}}, "total":n,
    "advancers":n, "decliners":n}。只读本地快照，无网络。
    """
    snap = stock_snapshot()
    by_market = {}
    ta = td = tf = 0
    for s in snap:
        mkt = s.get("market") or "其他"
        chg = s.get("change_pct")
        st = by_market.setdefault(mkt, {"advancers": 0, "decliners": 0,
                                        "flat": 0, "total": 0})
        if chg is None:
            st["flat"] += 1
            tf += 1
        elif chg > 0:
            st["advancers"] += 1
            ta += 1
        elif chg < 0:
            st["decliners"] += 1
            td += 1
        else:
            st["flat"] += 1
            tf += 1
        st["total"] += 1
    return {"by_market": by_market, "total": len(snap),
            "advancers": ta, "decliners": td, "flat": tf}


# ---- 分页助手 ----
PAGE_SIZE = 20


def paginate(rows, page, page_size=PAGE_SIZE):
    """返回 (页内切片, 总页数, 当前页, 总条数)。page 从 1 起。"""
    total = len(rows)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, pages))
    start = (page - 1) * page_size
    return rows[start:start + page_size], pages, page, total


def page_window(page, pages, span=2):
    """生成页码窗口：首尾 + 当前页 ±span，间隔用 None 占位（渲染成 …）。"""
    if pages <= 1:
        return [1]
    nums = set()
    nums.update([1, pages])
    for p in range(page - span, page + span + 1):
        if 1 <= p <= pages:
            nums.add(p)
    ordered = sorted(nums)
    out = []
    prev = 0
    for p in ordered:
        if prev and p - prev > 1:
            out.append(None)  # 省略号
        out.append(p)
        prev = p
    return out


# 美股/中概英文别名（新闻多为英文报道，仅中文名/代码匹配不到）
EN_ALIASES = {
    "NVDA": ["NVIDIA", "nvidia"], "AAPL": ["Apple"], "MSFT": ["Microsoft"],
    "GOOGL": ["Google", "Alphabet"], "AMZN": ["Amazon"], "META": ["Meta", "Facebook"],
    "TSLA": ["Tesla"], "AVGO": ["Broadcom"], "AMD": ["AMD", "Advanced Micro"],
    "MU": ["Micron"], "ORCL": ["Oracle"], "CRM": ["Salesforce"],
    "JPM": ["JPMorgan", "JP Morgan"], "V": ["Visa"], "MA": ["Mastercard"],
    "BAC": ["Bank of America"], "GS": ["Goldman"], "UNH": ["UnitedHealth"],
    "JNJ": ["Johnson & Johnson", "Johnson"], "LLY": ["Eli Lilly", "Lilly"],
    "ABBV": ["AbbVie"], "WMT": ["Walmart"], "COST": ["Costco"],
    "KO": ["Coca-Cola", "Coca Cola"], "MCD": ["McDonald"], "XOM": ["Exxon"],
    "BA": ["Boeing"], "CAT": ["Caterpillar"], "GE": ["General Electric"],
    "BABA": ["Alibaba"], "PDD": ["Pinduoduo", "PDD"], "JD": ["JD.com", "JD"],
    "NIO": ["NIO"], "SPY": ["S&P 500", "SPY"], "QQQ": ["Nasdaq 100", "QQQ"],
    "DIA": ["Dow", "DIA"], "IWM": ["Russell 2000", "IWM"],
}


# ---- 标的详情（复用 stock/fund engine） ----
def instrument_history(kind, code):
    """返回 (dates, closes, meta)。kind: 'stock' 或 'fund'。"""
    if kind == "stock":
        from stock_engine import get_snapshot, get_history
        meta = next((s for s in get_snapshot() if s["symbol"] == code), None)
        hist = get_history(code, bars=1000)
        return ([r[0] for r in hist], [r[1] for r in hist], meta or {})
    else:
        from fund_engine import get_snapshot, get_nav_history
        meta = next((f for f in get_snapshot() if f["code"] == code), None)
        nav = get_nav_history(code)
        return ([r[0] for r in nav], [r[1] for r in nav], meta or {})


def related_news(kind, code, meta, limit=500):
    """按名称 + 代码 + 英文别名检索相关新闻（去重按 url）。"""
    terms = set()
    name = (meta.get("name") or "").strip()
    if name:
        base = name
        for suf in ("A", "C", "ETF", "联接"):
            if base.endswith(suf) and len(base) > len(suf):
                base = base[:-len(suf)]
        terms.add(base)
    if kind == "stock":
        terms.add(code.split("_")[-1].upper())
        for en in EN_ALIASES.get(code.upper(), []):
            terms.add(en)
    terms = [t for t in terms if t and len(t) >= 2]
    seen = {}
    for t in terms:
        for row in news_search(t, limit):
            seen[row[1]] = row
    return sorted(seen.values(), key=lambda r: r[3] or "", reverse=True), terms
