import logging
import re
from body.external.webui import activity
from body.utils import net
from body.core.data_engine import stock_engine as se
from .db import _SINA_URL, log
from .commodities import _SINA_QUOTE_TTL, _sina_request
from .fedwatch import _consensus_cache_get, _consensus_cache_set

_GLOBAL_INSTRUMENTS = {
    "indices": [
        {"symbol": "^HSI", "name": "恒生指数", "sina": "b_HSI", "fmt": "idx"},
        {"symbol": "^N225", "name": "日经225", "sina": "int_nikkei", "fmt": "idx"},
        {"symbol": "^FTSE", "name": "英国富时100", "sina": "b_FTSE", "fmt": "idx"},
        {"symbol": "^GDAXI", "name": "德国DAX", "sina": "b_DAX", "fmt": "idx"},
        {"symbol": "^FCHI", "name": "法国CAC40", "sina": "b_CAC", "fmt": "idx"},
        {"symbol": "^DJI", "name": "道琼斯", "sina": "int_dji", "fmt": "idx"},
        {"symbol": "^GSPC", "name": "标普500", "sina": "b_SPX", "fmt": "idx"},
        {"symbol": "^NDX", "name": "纳斯达克100", "sina": "b_NDX", "fmt": "idx"},
    ],
    "hk_stocks": [
        {"symbol": "1810.HK", "name": "小米集团", "sina": "hk01810", "fmt": "hk"},
        {"symbol": "3690.HK", "name": "美团", "sina": "hk03690", "fmt": "hk"},
    ],
}

# 科技产业代表标的（美股巨头 + 半导体/AI ETF）：行情统一走 yfinance 批量拉取，
# 单标的失败仅置 null，不阻塞整体（与 get_global_markets 同风格）。
_TECH_INSTRUMENTS = {
    "tech_giants": [
        {"symbol": "NVDA", "name": "英伟达"},
        {"symbol": "MSFT", "name": "微软"},
        {"symbol": "AAPL", "name": "苹果"},
    ],
    "tech_etfs": [
        {"symbol": "SOXX", "name": "半导体ETF"},
        {"symbol": "BOTZ", "name": "AI创新ETF"},
    ],
}

# 科技产业动态关键词（get_tech_news 关键词抓取路径用）
_TECH_NEWS_KEYWORDS = ["AI", "ChatGPT", "Semiconductor", "Tech breakthrough",
                       "算力", "芯片", "半导体", "人工智能"]

# 核心汇率对（yfinance 代码 → 展示名 + 单对影响备注；sina 为回退代码）
_FX_IMPACT_NOTE = (
    "汇率变动对进出口及外资流向的影响：本币贬值利好出口、抬升进口成本；"
    "美元走强通常吸引外资流向美元资产、引发非美市场（A股/港股）外资流出，"
    "并以美元计价压制黄金。")
_FOREX_PAIRS = [
    {"symbol": "DX-Y.NYB", "name": "美元指数", "sina": "DINIW",
     "note": "美元指数走强代表美元对一篮子货币升值，通常压制非美资产与黄金。"},
    {"symbol": "USDCNY=X", "name": "美元兑人民币", "sina": "fx_susdcny",
     "note": "美元兑人民币上升（人民币贬值）利好中国出口、但可能加速外资流出A股。"},
    {"symbol": "USDCNH=X", "name": "美元兑离岸人民币", "sina": "fx_susdcnh",
     "note": "离岸人民币反映国际资金对人民币的定价；贬值加剧外资流出新兴市场。"},
    {"symbol": "JPY=X", "name": "美元兑日元", "sina": "fx_susdjpy",
     "note": "美元兑日元上升（日元贬值）可能引发竞争性贬值或避险情绪，资金流向美股或黄金。"},
    {"symbol": "EURUSD=X", "name": "欧元兑美元", "sina": "fx_seurusd",
     "note": "欧元兑美元下跌（欧元贬值）反映美元相对走强，压制非美风险资产。"},
    {"symbol": "EURJPY=X", "name": "欧元兑日元", "sina": "fx_seurjpy",
     "note": "欧元兑日元反映欧洲与日本两大发达市场的相对强弱与套息交易风险。"},
    {"symbol": "GBPUSD=X", "name": "英镑兑美元", "sina": "fx_sgbpusd",
     "note": "英镑兑美元反映英国经济与货币政策预期，英央行立场影响欧元区与英镑资产。"},
    {"symbol": "AUDUSD=X", "name": "澳元兑美元", "sina": "fx_saudusd",
     "note": "澳元作为商品货币，与大宗商品价格、中国需求高度相关，是风险偏好晴雨表。"},
    {"symbol": "CAD=X", "name": "美元兑加元", "sina": "fx_susdcad",
     "note": "加元为石油货币，美元兑加元走强反映油价疲弱或避险情绪，压制加元资产。"},
    {"symbol": "CHF=X", "name": "美元兑瑞郎", "sina": "fx_susdchf",
     "note": "瑞郎是传统避险货币；美元兑瑞郎走弱反映避险资金流入瑞郎。"},
]


def _sina_idx(sina, sym, name):
    """新浪全球指数回退：hq_str_XX="名称,最新,涨跌点,涨跌幅,..."。"""
    try:
        r = net.get(_SINA_URL + sina, headers=se.HEADERS, timeout=10,
                    source_key="sina_realtime")
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, chg = float(p[1]), float(p[3])
        return {"symbol": sym, "name": name, "price": round(price, 2),
                "change_pct": chg, "source": "sina"}
    except Exception as e:
        log.warning("全球指数 %s 新浪回退失败: %s", name, e)
        return {"symbol": sym, "name": name, "price": None,
                "change_pct": None, "source": "error"}


def _sina_hk(sina, sym, name):
    """新浪港股回退：hq_str_hkXXXXX="EN,中文名,昨收,开,高,低,最新,涨跌额,涨跌幅,..."。"""
    try:
        r = net.get(_SINA_URL + sina, headers=se.HEADERS, timeout=10,
                    source_key="sina_realtime")
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, prev, chg = float(p[6]), float(p[2]), float(p[8])
        return {"symbol": sym, "name": p[1] or name, "price": round(price, 3),
                "change_pct": chg, "source": "sina"}
    except Exception as e:
        log.warning("港股 %s 新浪回退失败: %s", name, e)
        return {"symbol": sym, "name": name, "price": None,
                "change_pct": None, "source": "error"}


def _sina_cn_quote(code):
    """新浪 A股/ETF 实时价回退：hq_str_shXXXXXX="名称,今开,昨收,最新,最高,最低,..."。

    供 trade_engine / monte_carlo 在 search_asset（本地库）查不到时取实时价，
    修「查得到价却买不到/拟算不了」（债基/货基/小盘 ETF 不在本地宇宙库）。
    T1 缓存：成功写入 cache 表；新浪失败时回退最近缓存价并标 stale=True（休市/限流仍可拟算）。
    code: sh/sz+6位 或裸 6 位（5/6 开头→sh，其余→sz）。返回 (price, prev, name, stale) 或 None。
    """
    c = str(code or "").strip().lower()
    if re.fullmatch(r"\d{6}", c):
        c = ("sh" if c[0] in ("5", "6") else "sz") + c
    if not re.fullmatch(r"(sh|sz)\d{6}", c):
        return None
    ckey = "px_cn_" + c
    fresh = _consensus_cache_get(ckey, ttl=_SINA_QUOTE_TTL)
    if fresh and fresh.get("price"):
        return (float(fresh["price"]), float(fresh.get("prev") or fresh["price"]),
                fresh.get("name") or c, False)
    try:
        r = _sina_request(_SINA_URL + c)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if not p or not p[0]:
            return None  # 无效代码新浪返回空名称
        price, prev = float(p[3]), float(p[2])
        if price <= 0:
            return None
        _consensus_cache_set(ckey, {"price": price, "prev": prev, "name": p[0]})
        return (price, prev, p[0], False)
    except Exception as e:
        log.warning("A股/ETF 实时价回退失败 %s: %s", code, e)
        cached = _consensus_cache_get(ckey, ttl=10 * 86400)  # 最近价长 TTL，仅作降级
        if cached and cached.get("price"):
            log.info("A股/ETF %s 使用缓存价（stale）: %s", code, cached.get("price"))
            return (float(cached["price"]), float(cached.get("prev") or cached["price"]),
                    cached.get("name") or c, True)
        return None


def _sina_us_quote(symbol):
    """新浪美股/ETF 实时价回退：hq_str_gb_XXX="名称,最新,涨跌幅%,时间,..."。

    供 trade_engine 在 search_asset（本地库）查不到价时取美股实时价，修 T19「MCP 进程
    取得到、直连取不到」的报价源不一致。与 _sina_cn_quote 同规则：成功写 cache 表，
    新浪失败时回退最近缓存价并标 stale=True。p[2]=涨跌幅%，prev=price/(1+chg/100)。
    返回 (price, prev, name, stale) 或 None。
    """
    sym = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", sym) or sym.startswith(("SH", "SZ")):
        return None
    ckey = "px_us_" + sym
    fresh = _consensus_cache_get(ckey, ttl=_SINA_QUOTE_TTL)
    if fresh and fresh.get("price"):
        return (float(fresh["price"]), float(fresh.get("prev") or fresh["price"]),
                fresh.get("name") or sym, False)
    try:
        # 新浪 gb_ 接口要求小写代码（gb_AAPL 返回空，gb_aapl 才有数据）
        r = _sina_request(_SINA_URL + "gb_" + sym.lower())
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if not p or not p[0]:
            return None
        price, chg = float(p[1]), float(p[2])
        if price <= 0:
            return None
        prev = price / (1 + chg / 100) if chg else price
        _consensus_cache_set(ckey, {"price": price, "prev": prev, "name": p[0]})
        return (price, prev, p[0], False)
    except Exception as e:
        log.warning("美股实时价回退失败 %s: %s", symbol, e)
        cached = _consensus_cache_get(ckey, ttl=10 * 86400)
        if cached and cached.get("price"):
            log.info("美股 %s 使用缓存价（stale）: %s", symbol, cached.get("price"))
            return (float(cached["price"]), float(cached.get("prev") or cached["price"]),
                    cached.get("name") or sym, True)
        return None


def _sina_hk_quote(symbol):
    """新浪港股实时价回退：hq_str_rt_hkXXXXX="EN,中文名,昨收,开,高,低,最新,涨跌额,涨跌幅,..."。

    供 trade_engine 在 search_asset 查不到价时取港股实时价（T19 报价源一致）。返回
    (price, prev, name, stale) 或 None。裸 5 位自动补 hk 前缀；00700.HK 去后缀。
    """
    h = str(symbol or "").strip().upper()
    if h.endswith(".HK"):
        h = h[:-3]
    if re.fullmatch(r"\d{5}", h):
        h = "hk" + h
    if not re.fullmatch(r"hk\d{5}", h):
        return None
    ckey = "px_hk_" + h
    fresh = _consensus_cache_get(ckey, ttl=_SINA_QUOTE_TTL)
    if fresh and fresh.get("price"):
        return (float(fresh["price"]), float(fresh.get("prev") or fresh["price"]),
                fresh.get("name") or h, False)
    try:
        r = _sina_request(_SINA_URL + "rt_" + h)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if not p or not p[1]:
            return None
        price, prev = float(p[6]), float(p[2])
        if price <= 0:
            return None
        _consensus_cache_set(ckey, {"price": price, "prev": prev, "name": p[1] or p[0]})
        return (price, prev, p[1] or p[0], False)
    except Exception as e:
        log.warning("港股实时价回退失败 %s: %s", symbol, e)
        cached = _consensus_cache_get(ckey, ttl=10 * 86400)
        if cached and cached.get("price"):
            log.info("港股 %s 使用缓存价（stale）: %s", symbol, cached.get("price"))
            return (float(cached["price"]), float(cached.get("prev") or cached["price"]),
                    cached.get("name") or h, True)
        return None


def _sina_fx(sina, sym, name, note):
    """新浪外汇回退：hq_str_fx_X="时间,昨收,开,最新,最高,最低,..."。"""
    try:
        r = _sina_request(_SINA_URL + sina)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        rate, prev = float(p[3]), float(p[1])
        chg = round((rate - prev) / prev * 100, 2) if prev else None
        return {"symbol": sym, "name": name, "rate": round(rate, 4),
                "change_pct": chg, "impact_note": note, "source": "sina"}
    except Exception as e:
        log.warning("汇率 %s 新浪回退失败: %s", name, e)
        return {"symbol": sym, "name": name, "rate": None,
                "change_pct": None, "impact_note": note, "source": "error"}


def _yf_batch(symbols):
    """yfinance 批量取收盘价：返回 {symbol:{last,prev}}。仅取最近几个交易日。

    统一用一次 download 批量拉取（逐个 Ticker 会成倍放大被限流概率）。
    """
    import yfinance as yf
    import pandas as pd
    if isinstance(symbols, str):
        symbols = [symbols]
    df = yf.download(symbols, period="5d", interval="1d",
                     progress=False, threads=False, auto_adjust=False)
    out = {}
    if df is None or df.empty:
        return out
    def _pick(close_series, sym):
        s = close_series.dropna()
        if len(s) == 0:
            return
        last = float(s.iloc[-1])
        prev = float(s.iloc[-2]) if len(s) >= 2 else None
        out[sym] = {"last": last, "prev": prev}
    if isinstance(df.columns, pd.MultiIndex):
        for sym in symbols:
            try:
                _pick(df["Close"][sym], sym)
            except Exception:
                continue
    else:
        try:
            _pick(df["Close"], symbols[0])
        except Exception:
            pass
    return out


@activity.task("全球指数/美股")
def get_global_markets():
    """get_global_markets（实现迁 monitor/domains/stock/tools.py，功能域拆分）。"""
    from body.intel.stock.tools import get_global_markets as _f
    return _f()



# 流动性标的（原 tools_api 模块级常量，S3 行情域拆分时被遗漏，此处恢复）。
