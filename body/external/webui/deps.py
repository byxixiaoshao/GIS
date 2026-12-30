"""Webapp 数据层：用进程内 TTL 缓存包住引擎只读函数，避免每次请求都打网络/重查库。

复用 monitor 根目录的引擎模块（stock_engine/fund_engine/market_data/news_engine/ui）。
FastAPI 只读 SQLite，与 Streamlit 并行安全（SQLite 多读）。
"""
import json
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
# 注意：不把 body/external 插入 sys.path（body/external/mcp 会遮蔽真正 mcp 库，
# 导致 `from mcp.server.fastmcp import FastMCP` 失败）。顶层导入用 body.* 绝对路径
# 或 _WEBAPP_DIR（webui）即可，无需 body/external 在 path。

# 宏观/地缘：金融宏观模块在工作区根的 finance_macro/。monitor/ 可能被当作包导入
# （包名 monitor），此时 __file__ 在包内，需要往上多回溯一级才到工作区根。
_here = os.path.dirname(os.path.abspath(__file__))
_forbidden_root = os.path.dirname(_here)
if os.path.basename(_forbidden_root) == "body":
    _WS = os.path.dirname(_forbidden_root)
else:
    # body 化：_forbidden_root=body/external（webui 上两级），需再上两级才到 workspace。
    _WS = os.path.dirname(os.path.dirname(_forbidden_root))
_FM_DIR = os.path.join(_WS, "finance_macro")
for _p in (_FM_DIR,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from body.external.webui import server_config

# scheduler.py 与 deps.py 同目录（monitor/webapp/）；pytest 以 `from webapp import deps`
# 导入时 webapp 目录不一定在 sys.path，故先确保本目录在 path（同 _ROOT 做法）。
_WEBAPP_DIR = _here
if _WEBAPP_DIR not in sys.path:
    sys.path.insert(0, _WEBAPP_DIR)

from body.external.webui.scheduler import Scheduler, Task, TASK_ONE_SHOT, TASK_PERIODIC

# 周期捕获：6 个慢源 + 高压轨债务结算统一由中央调度器驱动。
# 慢源间隔复用原 cache.capture_interval_sec（默认 1800）；债务结算 ≤1h（幂等）。
_CAPTURE_INTERVAL_SEC = int(server_config.get("cache.capture_interval_sec", 1800))
_SETTLE_INTERVAL_SEC = 3600
# warmall 首轮预热窗口：兼容旧 _capture_loop 的 sleep(90)，避免同源重复抓取。
_WARM_INITIAL_DELAY = 90.0
# freshness_gate 硬陈旧阈值倍数：缓存年龄 > slow_ttl * 该倍数 视为硬陈旧
# （fail-closed 标记供交易判断消费——陈旧数据不得用于交易判断；不改变 SWR 返回）。
_FRESHNESS_MAX_TTL_MULT = 6

# ---- 缓存：快照/新闻/事件 20s；market 行情为日线，单独用长 TTL，避免每 20s 重打一次慢网络 ----
_cache = TTLCache(maxsize=256, ttl=20)
# 慢源（market 现打网络，13s/次）用 10 分钟 TTL；改为 stale-while-revalidate：
# TTL 内命中，过期立即返回旧值并后台线程刷新（页面永不阻塞网络，且数据常青）。
_slow = {}
_slow_lock = threading.RLock()
_SLOW_TTL = 600

# ---- 慢源磁盘缓存（重启不丢/离线可用）：data/cache.db，内存+磁盘双写 ----
_CACHE_DB = os.path.join(_WS, "data", "cache.db")
_disk_lock = threading.Lock()


def _disk_conn():
    """打开慢源磁盘缓存（WAL），确保表存在。"""
    conn = sqlite3.connect(_CACHE_DB, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS slow_cache(
        key TEXT PRIMARY KEY, ts REAL, data TEXT)""")
    return conn


def _json_default(o):
    """json 兜底：numpy 标量/数组可序列化；其余抛 TypeError（写盘失败静默）。"""
    try:
        import numpy as np
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            return float(o)
        if isinstance(o, np.ndarray):
            return o.tolist()
    except Exception:
        pass
    raise TypeError("not json serializable")


def _disk_load(k_str):
    """从磁盘恢复缓存条目（重启后首查，避免重抓/离线可用）；失败返回 None。"""
    try:
        with _disk_lock:
            conn = _disk_conn()
            try:
                row = conn.execute(
                    "SELECT ts,data FROM slow_cache WHERE key=?", (k_str,)).fetchone()
            finally:
                conn.close()
        if not row:
            return None
        ts, data = float(row[0]), json.loads(row[1])
        return {"ts": ts, "data": data, "refreshing": False, "last_good": True,
                "last_attempt": ts, "retry_at": 0, "refresh_status": "ok",
                "refresh_error": None}
    except Exception:
        return None


def _disk_store(k_str, ts, data):
    """写磁盘（静默失败：不影响内存缓存/请求路径）。"""
    try:
        payload = json.dumps(data, default=_json_default)
        with _disk_lock:
            conn = _disk_conn()
            try:
                conn.execute(
                    "INSERT INTO slow_cache(key,ts,data) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET ts=excluded.ts,data=excluded.data",
                    (k_str, ts, payload))
                conn.commit()
            finally:
                conn.close()
    except Exception:
        pass


def _usable_slow_result(value):
    """blocked/显式 error 不可覆盖最近有效慢源快照。"""
    return value is not None and not (isinstance(value, dict) and
                (value.get("status") not in (None, "ok", "partial", "degraded")
                 or value.get("error")))


def _stale_result(ent):
    """返回最近有效值并暴露刷新失败/缓存年龄，不伪装为新鲜数据。"""
    value = ent.get("data")
    if not isinstance(value, dict):
        return value
    out = dict(value)
    out["cache_meta"] = {"stale": True,
                         "age_sec": max(0, int(time.time() - ent.get("ts", time.time()))),
                         "refresh_status": ent.get("refresh_status", "stale"),
                         "refresh_error": ent.get("refresh_error")}
    return out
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
    """SWR：保留 last-good，失败退避 30s；缓存年龄从成功写入时间算起。
    内存 miss（含重启）时从磁盘缓存恢复，避免重抓/离线可用。"""
    k = (key, args, tuple(sorted(kwargs.items())))
    k_str = repr(k)
    now = time.time()
    launch = False
    with _slow_lock:
        ent = _slow.get(k)
        if ent is None:
            # 重启后内存空：尝试磁盘恢复（保留 last-good，避免重抓/离线可用）
            ent = _disk_load(k_str)
            if ent is not None:
                _slow[k] = ent
        if ent is not None:
            fresh = now - ent["ts"] < server_config.get("cache.slow_ttl_sec", _SLOW_TTL)
            failed = ent.get("refresh_status") in ("blocked", "error")
            # freshness_gate 陈旧门禁：缓存年龄超 slow_ttl*mult → 硬陈旧标记
            # （fail-closed，供交易判断消费——陈旧数据不得用于交易判断）。
            # 不改变 SWR 返回（仍返回 last-good），只加标记 + 告警（fail-open 记录）。
            _slow_ttl = server_config.get("cache.slow_ttl_sec", _SLOW_TTL)
            if (now - ent["ts"]) > _slow_ttl * _FRESHNESS_MAX_TTL_MULT and not ent.get("stale_hard"):
                ent["stale_hard"] = True
                log.warning("慢源数据硬陈旧（>%ds 未刷新）: %s", _slow_ttl * _FRESHNESS_MAX_TTL_MULT, k)
            if fresh and not failed:
                return ent["data"]
            if not ent.get("refreshing") and now >= ent.get("retry_at", 0):
                ent["refreshing"] = True
                launch = True
            value = _stale_result(ent) if ent.get("last_good", True) else ent["data"]
        else:
            value = None
    if ent is not None:
        if launch:
            threading.Thread(target=_refresh_slow, args=(k, fn, args, kwargs),
                             daemon=True).start()
        return value
    try:
        value = fn(*args, **kwargs)
    except Exception as exc:
        _prime(k, {"status": "error", "reason": type(exc).__name__})
        raise
    _prime(k, value)
    return value


def _refresh_slow(k, fn, args, kwargs):
    """慢源后台刷新：失败不改 last-good/ts，与周期捕获共享写入契约。"""
    try:
        _prime(k, fn(*args, **kwargs))
    except Exception as exc:
        log.warning("慢源后台刷新失败 %s: %s", k, type(exc).__name__)
        _prime(k, {"status": "error", "reason": type(exc).__name__})


def invalidate():
    """手动刷新时清空缓存。"""
    _cache.clear()
    with _slow_lock:
        _slow.clear()


# ---- 引擎快照（缓存包装） ----
def market_snapshot(chart_points=60):
    """市场快照（含历史，供首页/走势页）走慢源长 TTL 缓存。"""
    from body.core.crawler.market_data import get_snapshot
    return cached_slow("market", get_snapshot, chart_points)


def dated_history():
    """带日期的历史序列（金价走势页用），走慢源长 TTL 缓存。"""
    from body.core.crawler.market_data import get_dated_history
    return cached_slow("dated", get_dated_history)


def gold_intraday(klt=5):
    """伦敦金分时（分钟级，东财源自带 60s 缓存）。金价走势页分时视图。"""
    from body.core.crawler.market_data import gold_intraday as _fetch
    return cached("gold_intraday", _fetch, klt)


def source_warnings():
    """当前不可达的数据源列表（供顶部黄牌告警）。短 TTL 缓存。"""
    from body.external.webui import source_health
    return cached_slow("source_warnings", source_health.snapshot)


def stock_snapshot():
    """股票/ETF 最新快照（短 TTL 缓存）。"""
    from body.core.data_engine.stock_engine import get_snapshot
    return cached("stock", get_snapshot)


def fund_snapshot():
    """基金最新快照（短 TTL 缓存）。"""
    from body.core.data_engine.fund_engine import get_snapshot
    return cached("fund", get_snapshot)


def load_news(limit=3000, hours=None):
    """hours=N 时只读最近 N 小时（data_helpers.load_news 内按本地时间过滤）。"""
    from body.external.webui.data_helpers import load_news
    return cached("news", load_news, limit, hours)


def news_count(hours=24):
    """最近 N 小时新闻总数（首页统计条用，避免为取计数拉 400 行）。"""
    from body.external.webui.data_helpers import news_count
    return cached("news_count", news_count, hours)


def load_events(limit=500):
    """高影响事件（短 TTL 缓存）。"""
    from body.external.webui.data_helpers import load_events
    return cached("events", load_events, limit)


def load_events_full(limit=500):
    """高影响事件 + 影响区间/相关性/可信度（D 展示）。前 6 列与 load_events 一致。"""
    from body.external.webui.data_helpers import load_events_full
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
    """按关键词搜索新闻（缓存搜索结果，供全量历史搜索）。"""
    from body.intel.news.engine import search_news
    return cached_search("news_search", search_news, keyword, limit)


# ---- 宏观政策（读 tools.db 的 policies 表）----

def load_policies(limit=2000):
    """从 policy.db 读取全部政策（时间倒序）。返回 list[dict]。"""
    from body.core.data_engine.tools_api import get_conn
    conn = get_conn("policy")
    try:
        try:
            rows = conn.execute(
                "SELECT id, title, source, publish_time, region, content, url, meeting "
                "FROM policies ORDER BY publish_time DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
        except sqlite3.OperationalError:
            # 旧表无 meeting 列（未跑新版 fetch_policies）→ 回退不含 meeting
            rows = conn.execute(
                "SELECT id, title, source, publish_time, region, content, url "
                "FROM policies ORDER BY publish_time DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
        out = [dict(r) for r in rows]
        for r in out:
            r.setdefault("meeting", 0)
        return out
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
    from body.core.data_engine import tools_api
    return cached_slow("tech_sector", tools_api.get_tech_sector_data)


def tech_news(limit=10):
    """科技新闻（Hacker News 入库 + 库内科技分类）。SWR 10 分钟。"""
    from body.core.data_engine import tools_api
    return cached_slow("tech_news_%d" % int(limit), tools_api.get_tech_news, int(limit))


def macro_calendar(days=7, impact="high"):
    """宏观数据日历（ForexFactory 本周 + macro_events），SWR 10 分钟。"""
    import body.core.data_engine.core_engine as core_engine
    return cached_slow("macro_cal_%d_%s" % (int(days), impact),
                       core_engine.fetch_macro_calendar, int(days), impact or "high")


def credit_liquidity():
    """信用/流动性深度（FRED CSV：HY OAS + SOFR + 美债曲线），SWR 10 分钟。"""
    import body.core.data_engine.core_engine as core_engine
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
    import body.core.data_engine.core_engine as core_engine
    return cached_slow("tech_frontier_%d_%d_%d_%d" % (papers, repos, chip_papers, chip_news),
                       core_engine.fetch_tech_frontier, papers, repos, chip_papers, chip_news)


def ai_models():
    """AI 前沿模型榜（OpenCompass CompassBench），SWR 10 分钟。"""
    import body.core.data_engine.core_engine as core_engine
    return cached_slow("ai_models", core_engine.fetch_ai_models)


def forex():
    """核心汇率对实时行情（美元指数 + 中美 + 欧/日/英/澳/加/瑞等主要货币）。

    返回 dict（tools_api.get_forex_data 反序列化），含 pairs/impact_note。
    网络慢源，复用 cached_slow 长 TTL 缓存。
    """
    import json
    from body.core.data_engine.tools_api import get_forex_data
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
    from body.core.data_engine.core_engine import FX_MAX_DAYS, fx_history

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
        from body.core.data_engine.core_engine import fx_currencies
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
    from body.core.data_engine.core_engine import calculate_geopolitical_risk
    from body.core.data_engine.tools_api import get_global_markets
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
    from body.core.data_engine.tools_api import get_global_liquidity
    return _load_json("liquidity", get_global_liquidity, slow=True)


def event_tag_counts(hours=24):
    """事件雷达：近 N 小时入库新闻分类/地域计数。本地快源短 TTL。"""
    from body.core.data_engine.tools_api import get_event_tag_counts
    return _load_json("event_radar", get_event_tag_counts, slow=False, hours=hours)


def macro_indicators(region="all"):
    """分区域宏观指标（政策频次 + 美国利率代理）。US 代理现打网络，用慢源长 TTL。"""
    from body.core.data_engine.tools_api import get_macro_indicators
    return _load_json("macro_ind", get_macro_indicators, slow=True, region=region)


def geo_risk(hours=24):
    """地缘风险指数（只扫本地 news.db，不拉商品/汇率）。轻量版 macro_geo。"""
    from body.core.data_engine.core_engine import calculate_geopolitical_risk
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
        from body.core.data_engine.stock_engine import get_snapshot, get_history
        meta = next((s for s in get_snapshot() if s["symbol"] == code), None)
        hist = get_history(code, bars=1000)
        return ([r[0] for r in hist], [r[1] for r in hist], meta or {})
    else:
        from body.core.data_engine.fund_engine import get_snapshot, get_nav_history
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


# ---- 慢源后台预热：AI 模型榜/科技前沿/科技行情/科技新闻/宏观日历/汇率 ----
# 首次访问空缓存会同步抓网络（OpenCompass/arxiv/GitHub/ForexFactory/东财汇率），
# 启动即后台预热填充 cached_slow，页面首访直接命中、不等网络，只读服务端数据。
def _warm_all():
    """慢源并行预热：每个源独立线程。落库源（ai_models/tech_frontier/tech_sector）
    从 DB 快照瞬时返回；其余（tech_news/macro_calendar/forex）并行抓网络，
    总时长≈最慢单个源而非串行和。"""
    from concurrent.futures import ThreadPoolExecutor
    plan = (
        ("ai_models", ai_models),
        ("tech_frontier", tech_frontier),
        ("tech_sector", tech_sector),
        ("tech_news", lambda: tech_news(10)),
        ("macro_calendar", lambda: macro_calendar(7, "high")),
        ("forex", forex),
    )

    def _run(_name, _fn):
        """预热单个慢源：成功记 info，异常仅告警（fail-open，不阻塞启动）。"""
        try:
            _fn()
            log.info("慢源预热完成: %s", _name)
        except Exception as e:
            log.warning("慢源预热失败: %s: %s", _name, e)

    with ThreadPoolExecutor(max_workers=len(plan)) as ex:
        for _name, _fn in plan:
            ex.submit(_run, _name, _fn)


# ---- 服务端周期捕获：AI 模型榜/科技前沿/科技行情/科技新闻/宏观日历/汇率 ----
# 照 _background_refresh_loop 的周期任务模式：无人访问也主动抓取，抓到后回填 cached_slow
# 缓存条目，页面永远只读服务端已就绪数据（预热管首轮，周期管持续新鲜）。
def _prime(k, data):
    """统一缓存写入；失败仅更新尝试状态，不刷新有效数据的年龄。
    成功值同时写磁盘（重启不丢/离线可用）；失败不落盘（保留 last-good）。"""
    now = time.time()
    ok = False
    with _slow_lock:
        if _usable_slow_result(data):
            _slow[k] = {"ts": now, "data": data, "refreshing": False,
                        "last_good": True, "last_attempt": now, "retry_at": 0,
                        "refresh_status": "ok", "refresh_error": None}
            ok = True
        else:
            failure = data if isinstance(data, dict) else {"status": "blocked", "reason": "no_result"}
            ent = _slow.setdefault(k, {"ts": 0, "data": failure, "last_good": False})
            if not ent.get("last_good", True):
                ent["data"] = failure
            ent.update(refreshing=False, last_attempt=now, retry_at=now + 30,
                       refresh_status="error" if failure.get("status") == "error" else "blocked",
                       refresh_error=str(failure.get("reason") or failure.get("error") or "refresh_blocked")[:200])
    # 出锁后写磁盘（静默失败；仅成功值落盘，保留 last-good）
    if ok:
        _disk_store(repr(k), now, data)
    return ok


def _capture_single(key, args, fn, interval_sec=_CAPTURE_INTERVAL_SEC):
    """单个慢源周期回填：未过期/刷新中/退避窗口内跳过；否则后台 _refresh_slow。

    与原 _capture_loop 内层逻辑一致：
    - refreshing 或 retry_at 内跳过（页面 SWR 已刷新/失败退避中）；
    - 近 interval*0.6 内刚由页面 SWR 刷新过跳过（不重复抓）；
    - 其余置 refreshing 并后台刷新（写入契约与页面共享 _prime）。
    """
    now = time.time()
    k = (key, args, ())
    with _slow_lock:
        ent = _slow.get(k)
        if ent is not None:
            if ent.get("refreshing") or now < ent.get("retry_at", 0):
                return
            if now - ent["ts"] < interval_sec * 0.6:
                return  # 刚由页面 SWR 刷新过，不重复抓
            ent["refreshing"] = True
    _refresh_slow(k, fn, (), {})


def _settle_once():
    """高压轨债务/利息定时结算（≤1h 一次；_settle_interest 幂等，重复安全）。"""
    try:
        from body.strategy.sim_trade import trade_engine as _te
        _r = _te.settle_all_active()
        if _r.get("settled"):
            log.info("高压轨债务结算: %s", _r)
    except Exception as e:
        log.warning("高压轨债务结算失败: %s", e)


# wake 轮询间隔（服务端化：到期 time 任务自动 fire，不再靠 AI 跑 wake_fire 脚本）
_WAKE_POLL_SEC = 60


def _wake_poll():
    """服务端化 wake：轮询到期 time 任务并自动标记 fired（不靠 AI 跑脚本）。

    仅标记 fired（instruction 是 AI 指令，调度器不执行——AI 查 wake_due(fired) 处理）；
    幂等：fire_wake 已 fired/cancelled 不重复触发；condition 任务保留 relaunch_wake
    （AI 脚本求值，条件语义复杂，不强行服务端化）。
    """
    try:
        from body.strategy.sim_trade import trade_engine as _te
        for w in _te.due_wakes():
            r = _te.fire_wake(w["id"])
            log.info("wake 到期自动触发: id=%s title=%s -> %s",
                     w["id"], w.get("title"), r.get("status"))
    except Exception as e:
        log.warning("wake 轮询失败: %s", e)


def _build_scheduler() -> Scheduler:
    """构建中央调度器：注册周期慢源任务 + 债务结算 + 启动预热 one-shot。

    与原 _capture_loop 的 plan 一一对应（key/args/fn 不变，行为向后兼容），
    仅执行载体从 while+sleep 换成调度器 periodic。
    """
    import body.core.data_engine.core_engine as core_engine
    from body.core.data_engine import tools_api
    sched = Scheduler()
    plan = (
        ("ai_models", (), lambda: core_engine.fetch_ai_models(refresh=True)),
        ("tech_frontier_15_10_8_8", (15, 10, 8, 8),
         lambda: core_engine.fetch_tech_frontier(refresh=True)),
        ("tech_sector", (), lambda: tools_api.get_tech_sector_data()),
        ("tech_news_10", (10,), lambda: tools_api.get_tech_news(10)),
        ("macro_cal_7_high", (7, "high"),
         lambda: core_engine.fetch_macro_calendar(7, "high")),
        ("forex", (), lambda: tools_api.get_forex_data()),
    )
    for key, args, fn in plan:
        sched.register(Task(
            id="capture_%s" % key, name="慢源: %s" % key,
            type=TASK_PERIODIC, fn=(lambda k=key, a=args, f=fn: _capture_single(k, a, f)),
            config={"interval_sec": _CAPTURE_INTERVAL_SEC},
            initial_delay=_WARM_INITIAL_DELAY,
        ))
    sched.register(Task(
        id="settle_all_active", name="高压轨债务结算", type=TASK_PERIODIC,
        fn=_settle_once, config={"interval_sec": _SETTLE_INTERVAL_SEC},
        initial_delay=_WARM_INITIAL_DELAY,
    ))
    # 服务端化 wake：到期 time 任务自动 fire（不靠 AI 跑 wake_fire 脚本）
    sched.register(Task(
        id="wake_poll", name="wake 到期轮询", type=TASK_PERIODIC,
        fn=_wake_poll, config={"interval_sec": _WAKE_POLL_SEC},
        initial_delay=0.0,
    ))
    # 启动预热（one-shot）：warmall 并行预热 6 源；warm_credit 预热信用数据。
    # 与周期任务共享 _slow 写入契约（同 key），先完成则周期任务首轮被 0.6 间隔跳过。
    sched.register(Task(
        id="warm_all", name="慢源启动预热", type=TASK_ONE_SHOT, fn=_warm_all))
    sched.register(Task(
        id="warm_credit", name="信用数据启动预热", type=TASK_ONE_SHOT, fn=_warm_credit))
    return sched


# 周期捕获统一由中央调度器驱动（替代 _capture_loop 的 while+sleep）：
# 不重复跑（running 锁）、重启补跑（last_run 落盘）、失败重试（指数退避）、
# jitter（防雷群）。6 慢源 + 债务结算 periodic；warmall/warm_credit one-shot 立即预热。
_scheduler = _build_scheduler()
threading.Thread(target=_scheduler.start, name="deps-scheduler", daemon=True).start()
