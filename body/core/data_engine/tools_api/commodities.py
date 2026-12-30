import datetime
import json
import logging
import time
from body.external.webui import activity
from curl_cffi import requests as creq
from body.utils import net
from body.utils import apiconfig
from body.core.data_engine import stock_engine as se
from .db import get_conn, _SINA_URL, log

_COMMODITY_TTL = 180
_commodity_cache = {"ts": 0.0, "data": None}

_COMMODITY_SINA = {
    "crude_oil": {"symbol": "CL=F", "sina": "hf_CL", "name": "纽约原油", "cat": "能源"},
    "brent": {"symbol": "BZ=F", "sina": "hf_OIL", "name": "布伦特原油", "cat": "能源"},
    "natgas": {"symbol": "NG=F", "sina": "hf_NG", "name": "美国天然气", "cat": "能源"},
    "gold": {"symbol": "GC=F", "sina": "hf_GC", "name": "纽约黄金", "cat": "金属"},
    "gold_spot": {"symbol": "XAUUSD=X", "sina": "hf_XAU", "name": "伦敦金现", "cat": "金属"},
    "silver": {"symbol": "SI=F", "sina": "hf_SI", "name": "纽约白银", "cat": "金属"},
    "copper": {"symbol": "HG=F", "sina": "hf_HG", "name": "COMEX铜", "cat": "金属", "sina_factor": 0.01},
    "corn": {"symbol": "ZC=F", "sina": "hf_C", "name": "美国玉米", "cat": "农产品"},
    "wheat": {"symbol": "ZW=F", "sina": "hf_W", "name": "美国小麦", "cat": "农产品"},
    "soybean": {"symbol": "ZS=F", "sina": "hf_S", "name": "美国大豆", "cat": "农产品"},
    "soymeal": {"symbol": "ZM=F", "sina": "hf_SM", "name": "美国豆粕", "cat": "农产品"},
    "soyoil": {"symbol": "ZL=F", "sina": "hf_BO", "name": "美国豆油", "cat": "农产品"},
    "rapeseed": {"symbol": "RS=F", "sina": "hf_RS", "name": "加拿大油菜籽", "cat": "农产品"},
    "cotton": {"symbol": "CT=F", "sina": "hf_CT", "name": "美国棉花", "cat": "农产品"},
    "bitcoin": {"symbol": "BTC-USD", "sina": "hf_BTC", "name": "比特币期货", "cat": "另类"},
}


@activity.task("商品实时")
def _fetch_commodities_all():
    """拉取全部商品实时价并入库，返回 JSON 字符串（无缓存）。"""
    out = {}
    for key, meta in _COMMODITY_SINA.items():
        item = _fetch_one_commodity(meta)
        item["key"] = key
        item["cat"] = meta["cat"]
        out[key] = item
    _store_commodities(out)
    return json.dumps(out, ensure_ascii=False)


def _refresh_commodities():
    """后台刷新商品缓存：stale-while-revalidate 的刷新端，保持数据新鲜。"""
    try:
        _commodity_cache["data"] = _fetch_commodities_all()
        _commodity_cache["ts"] = time.time()
    except Exception as e:
        log.warning("商品后台刷新失败: %s", e)
    finally:
        _commodity_cache["refreshing"] = False


def get_commodities():
    """get_commodities（实现迁 monitor/domains/commodities/tools.py，功能域拆分）。"""
    from body.intel.commodities.tools import get_commodities as _f
    return _f()



def _store_commodities(items):
    """把当日商品收盘写入 commodities 表（累积历史，供近 N 日涨跌/联动对照）。

    返回入库条数（int，fail-closed：无有效价 → 0，不入库）。原调用方忽略返回值，
    语义不变；新增返回值供 CommoditiesModule.store_data 报告入库数。
    """
    today = datetime.date.today().isoformat()
    n = 0
    try:
        conn = get_conn("commodities")
        try:
            for key, it in items.items():
                if it.get("price") is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO commodities (code, date, close, name) VALUES (?,?,?,?)",
                        (key, today, it["price"], it.get("name", "")))
                    n += 1
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("商品入库失败: %s", e)
    return n


# 新浪外盘期货全量日 K（GlobalFuturesService）：品种前缀 → 代码映射。
# 比特币无新浪外盘历史（无对应），回退本地 commodities 表累积。
_SINA_GLOBAL_SYMBOL = {
    "crude_oil": "CL", "brent": "OIL", "natgas": "NG",
    "gold": "GC", "gold_spot": "XAU", "silver": "SI", "copper": "HG",
    "corn": "C", "wheat": "W",
}
_SINA_GLOBAL_HIST = {}  # code -> {"ts": float, "data": [(date, close)]}
_SINA_GLOBAL_HIST_TTL = 6 * 3600


def _sina_global_hist(code):
    """新浪外盘期货全量日 K，返回 [(date, close)]；无对应/失败返回 []。带 6h 缓存。"""
    sym = _SINA_GLOBAL_SYMBOL.get(code)
    if not sym:
        return []
    now = time.time()
    ent = _SINA_GLOBAL_HIST.get(code)
    if ent and now - ent["ts"] < _SINA_GLOBAL_HIST_TTL:
        return ent["data"]
    try:
        url = (str(apiconfig.get("sina", "futures_daily_url",
                "https://stock.finance.sina.com.cn/futures/api/jsonp.php/")) +
               "var%20_=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=" + sym)
        r = creq.get(url, timeout=15)
        t = r.text
        i = t.find("([")
        j = t.rfind("])")
        if i < 0 or j <= i:
            return []
        arr = json.loads(t[i + 1:j + 1])
        data = [(x["date"], float(x["close"])) for x in arr if x.get("close")]
        _SINA_GLOBAL_HIST[code] = {"ts": now, "data": data}
        return data
    except Exception as e:
        log.warning("新浪商品历史 %s 失败: %s", code, e)
        return []


def _commodity_realtime_price(code):
    """从 get_commodities 缓存取实时价，用于历史等比对齐（单位统一）。

    合理性校验（fail-closed）：最新价应落在当日 [low, high] 区间（带 0.5% 容差），
    且相对昨结算跳变 < 5%；异常价返回 None（不用于交易计算，不伪造）。
    修复：新浪外盘 hf_ 接口偶发返回自相矛盾价（如 GC=F 3689.768 < 当日低 3707），
    此前直接用于持仓 pnl → 误显示亏损；现拦截异常价（price_ok=False，不据此强平）。
    """
    try:
        from body.core.data_engine import tools_api as _ta
        d = json.loads(_ta.get_commodities())
        it = d.get(code) or {}
        p = it.get("price")
        if p is None:
            return None
        p = float(p)
        if p <= 0:
            return None
        hi, lo, prev = it.get("high"), it.get("low"), it.get("prev")
        if hi and lo:
            hi, lo = float(hi), float(lo)
            if hi > 0 and lo > 0:
                tol = 0.001 * p
                if not (lo - tol <= p <= hi + tol):
                    log.warning("商品 %s 价异常: %.3f 不在当日 [%.3f, %.3f]（昨结 %s）→ 拒用",
                                code, p, lo, hi, prev)
                    return None
        if prev:
            prev = float(prev)
            if prev > 0 and abs(p - prev) / prev > 0.05:
                log.warning("商品 %s 价异常: %.3f vs 昨结 %.3f（偏差 %.2f%%）→ 拒用",
                            code, p, prev, abs(p - prev) / prev * 100)
                return None
        return p
    except Exception:
        return None


def get_commodities_history(code, days=30):
    """get_commodities_history（实现迁 monitor/domains/commodities/tools.py，功能域拆分）。"""
    from body.intel.commodities.tools import get_commodities_history as _f
    return _f(code=code, days=days)


# yfinance 熔断状态（限流后退避）。原为 tools_api 模块级常量；
# 功能域拆分时被遗漏，此处恢复以保 _yf_available/_yf_note_failure 可用。
_YF_FAIL_UNTIL = 0.0
_YF_RETRY_AFTER = 600


def _yf_available():
    return time.time() >= _YF_FAIL_UNTIL


def _mark_yf_failed():
    global _YF_FAIL_UNTIL
    _YF_FAIL_UNTIL = time.time() + _YF_RETRY_AFTER


def _fetch_one_commodity(meta):
    """取单个商品：先 yfinance（限流失败期直连新浪），失败则回退新浪。返回 dict 或 {error}。"""
    sym, sina, name = meta["symbol"], meta["sina"], meta["name"]
    global _YF_FAIL_UNTIL
    if _yf_available():
        try:
            import yfinance as yf
            fi = yf.Ticker(sym).fast_info
            price = float(fi["last_price"])
            prev = float(fi["previous_close"])
            if price and prev:
                def _fi(k):
                    try:
                        return fi[k]
                    except Exception:
                        return None
                hi, lo = _fi("day_high"), _fi("day_low")
                _YF_FAIL_UNTIL = 0.0  # 成功：限流已过，恢复正常首选
                return {"symbol": sym, "name": name, "price": round(price, 3),
                        "prev": round(prev, 3),
                        "change": round(price - prev, 3),
                        "change_pct": round((price - prev) / prev * 100, 2),
                        "high": round(hi, 3) if hi else None,
                        "low": round(lo, 3) if lo else None,
                        "source": "yfinance"}
        except Exception as e:
            log.info("商品 %s yfinance 失败，回退新浪: %s", sym, type(e).__name__)
            _mark_yf_failed()
    return _fetch_commodity_sina(meta)


# T37①：同标的 TTL 内短路（本进程或 MCP 刚取的价直接复用，不重复打新浪）
_SINA_QUOTE_TTL = 60


def _sina_request(url, timeout=10):
    """新浪实时价请求封装：走统一 HTTP 层（net，自动 HTTP/HTTPS 双等级回退）。

    net.get 已处理 429 识别/退避/健康登记；429 时抛 net.HttpTooManyRequests，
    由上层既有 except 走最近缓存回退，不让「429 降级」静默到进不了健康看板。
    """
    try:
        return net.get(url, headers=se.HEADERS, timeout=timeout, source_key="sina_realtime")
    except net.HttpTooManyRequests as e:
        log.warning("新浪实时价限流(429): %s", url)
        raise


def _fetch_commodity_sina(meta):
    """新浪外盘期货回退：hq_str_hf_XX="最新,,买,卖,高,低,时间,昨结算,..."。
    sina_factor：单位换算（如 COMEX 铜新浪报美分/磅，展示需美元/磅 ÷100）。"""
    sina, sym, name = meta["sina"], meta["symbol"], meta["name"]
    factor = meta.get("sina_factor", 1.0)
    try:
        r = _sina_request(_SINA_URL + sina)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, prev = float(p[0]), float(p[7])
        hi = float(p[4]) if len(p) > 4 and p[4] else None
        lo = float(p[5]) if len(p) > 5 and p[5] else None
        t = p[6] if len(p) > 6 else ""
        return {"symbol": sym, "name": name,
                "price": round(price * factor, 3),
                "prev": round(prev * factor, 3),
                "change": round((price - prev) * factor, 3) if prev else None,
                "change_pct": round((price - prev) / prev * 100, 2) if prev else 0.0,
                "high": round(hi * factor, 3) if hi else None,
                "low": round(lo * factor, 3) if lo else None,
                "time": t, "source": "sina"}
    except Exception as e:
        log.warning("商品 %s 新浪回退也失败: %s", name, e)
        return {"symbol": sym, "name": name, "price": None,
                "change_pct": None, "error": "fetch_failed"}


# ================= 全球股市与汇率（全球宏观监控网络） =================

# 全球核心指数 + 港股核心标的（yfinance 代码 → 展示名；sina 为限流回退代码）
