import json
import logging
import threading
import time
from body.external.webui import activity
from curl_cffi import requests as creq
from body.external.webui import server_config
from body.core.data_engine import stock_engine as se
from .db import get_conn, _SINA_URL, log
from .markets import _yf_batch

_LIQUIDITY_INSTRUMENTS = [
    ("DX-Y.NYB", "美元指数 DXY", False),
    ("^TNX", "美债10年期收益率", True),
    ("^TYX", "美债30年期收益率", True),
    ("^IRX", "美债3月期收益率", True),
    ("BTC-USD", "比特币 BTC", False),
    ("GC=F", "COMEX黄金期货", False),
]


# 流动性标的的新浪回退映射：仅 DXY 与 COMEX 黄金期货在新浪有对应代码。
# 美债收益率(^TNX/^TYX/^IRX)与比特币(BTC-USD)新浪无对应，回退时诚实标 degraded，不伪造数值。
_LIQ_SINA_FALLBACK = {
    "DX-Y.NYB": {"sina": "DINIW", "last_i": 1, "prev_i": 7, "name_i": 9, "div": 1},
    "GC=F":     {"sina": "hf_GC", "last_i": 0, "prev_i": 7, "name_i": 13, "div": 1},
    # 新浪外盘 hf_BTC（比特币期货）字段结构同 hf_GC：现价0 / 昨收7 / 名称13
    "BTC-USD":  {"sina": "hf_BTC", "last_i": 0, "prev_i": 7, "name_i": 13, "div": 1},
}


def _sina_liquidity(sym):
    """新浪回退取单个流动性标的，返回 {last,prev} 或 None。"""
    spec = _LIQ_SINA_FALLBACK.get(sym)
    if not spec:
        return None
    try:
        r = creq.get(_SINA_URL + spec["sina"],
                     headers=se.HEADERS, impersonate="chrome", timeout=8)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        last = float(p[spec["last_i"]])
        prev = float(p[spec["prev_i"]]) if p[spec["prev_i"]] else None
        return {"last": last, "prev": prev}
    except Exception as e:
        log.warning("流动性 %s 新浪回退失败: %s", sym, e)
        return None


# 美债收益率回退：读已入库的东财数据（macro_series US_YLD_*）。库值已是真实百分比，
# ×10 模拟 yfinance ^TNX/^TYX 的 CBOE×10 格式，is_yield 的 /10 自动还原。
_BOND_YIELD_SID = {"^TNX": "US_YLD_10Y", "^TYX": "US_YLD_30Y"}


def _bond_yield_fallback(sym):
    """从 macro_series 读美债收益率最新两条（仅 10Y/30Y 有东财对应；3M 无境内源）。"""
    sid = _BOND_YIELD_SID.get(sym)
    if not sid:
        return None
    try:
        conn = get_conn("macro")
        try:
            rows = conn.execute(
                "SELECT date, value FROM macro_series WHERE series_id=? "
                "ORDER BY date DESC LIMIT 2", (sid,)).fetchall()
        finally:
            conn.close()
        if not rows or rows[0][1] is None:
            return None
        last = rows[0][1]
        prev = rows[1][1] if len(rows) > 1 and rows[1][1] is not None else None
        return {"last": last * 10, "prev": prev * 10 if prev is not None else None}
    except Exception as e:
        log.warning("流动性 %s 美债回退失败: %s", sym, e)
        return None


@activity.task("全球流动性")
def _fetch_liquidity_all():
    """现打网络拉取全球流动性代理指标（无缓存），返回 JSON 字符串。

    风险偏好粗判：美元跌 + 比特币涨 → risk-on；美元涨 + 比特币跌 → risk-off。
    yfinance 限流时 DXY/黄金期货走新浪回退；美债收益率/比特币无新浪对应则标
    degraded（source="不可用"），不伪造数值。慢源（现打网络）。
    """
    from body.external.webui import source_health as sh
    syms = [s for s, _, _ in _LIQUIDITY_INSTRUMENTS]
    yf_ok = False
    try:
        quotes = _yf_batch(syms)
        yf_ok = bool(quotes)
    except Exception as e:
        log.warning("全球流动性 yfinance 批量拉取失败: %s", e)
        quotes = {}
    items = []
    degraded = []
    for sym, name, is_yield in _LIQUIDITY_INSTRUMENTS:
        q = quotes.get(sym) or {}
        src = "yfinance"
        last, prev = q.get("last"), q.get("prev")
        if last is None:  # yfinance 被墙（境内常态）→ 回退：新浪(DXY/黄金/BTC) 或 库内东财美债(10Y/30Y)
            fb = _sina_liquidity(sym)
            if fb:
                last, prev, src = fb["last"], fb["prev"], "sina"
            else:
                fb = _bond_yield_fallback(sym)
                if fb:
                    last, prev, src = fb["last"], fb["prev"], "eastmoney"
        if last is None:
            unit = "%" if is_yield else ""
            items.append({"symbol": sym, "name": name, "level": None,
                          "change_pct": None, "unit": unit,
                          "source": "不可用"})
            degraded.append(name)
            continue
        level = round(last / 10, 3) if is_yield else round(last, 2)
        chg = round((last - prev) / prev * 100, 2) if prev else None
        items.append({"symbol": sym, "name": name, "level": level,
                      "change_pct": chg, "unit": "%" if is_yield else "",
                      "source": src})
    d = {it["symbol"]: it for it in items}
    dxy_chg = (d.get("DX-Y.NYB") or {}).get("change_pct")
    btc_chg = (d.get("BTC-USD") or {}).get("change_pct")
    appetite = "neutral"
    if dxy_chg is not None and btc_chg is not None:
        if dxy_chg < 0 and btc_chg > 0:
            appetite = "risk-on"
        elif dxy_chg > 0 and btc_chg < 0:
            appetite = "risk-off"
    # 主源 Yahoo 被墙是境内常态：DXY 与 COMEX 黄金有回退真值即视为数据可用，不误报不可达。
    usable = (any(it["symbol"] == "DX-Y.NYB" and it["source"] != "不可用" for it in items)
              and any(it["symbol"] == "GC=F" and it["source"] != "不可用" for it in items))
    sh.record("yfinance-流动性", usable,
              "" if usable else "主源 Yahoo 被墙且回退失败，DXY/黄金数据缺失")
    return json.dumps({"items": items, "risk_appetite": appetite,
                       "degraded": degraded}, ensure_ascii=False)


# 流动性缓存（stale-while-revalidate）。
# 原为 tools_api 模块级常量；S3 行情域拆分后 domains/stock/tools.py 也持有同名单例。
# 本门面 get_global_liquidity/_refresh_liquidity 仍直接用模块级 _liq_cache，需在此恢复。
_LIQ_TTL = 180
_liq_cache = {"ts": 0.0, "data": None}


def _refresh_liquidity():
    """后台刷新流动性缓存：stale-while-revalidate 的刷新端。"""
    try:
        _liq_cache["data"] = _fetch_liquidity_all()
        _liq_cache["ts"] = time.time()
    except Exception as e:
        log.warning("流动性后台刷新失败: %s", e)
    finally:
        _liq_cache["refreshing"] = False


def get_global_liquidity():
    """全球流动性代理指标（stale-while-revalidate 缓存）。返回 JSON 字符串。

    TTL 内直接返回缓存；过期立即返回旧值并后台刷新（不阻塞页面）。
    境内 yfinance 被墙限流是慢因，同步重拉会让页面等十几秒。
    """
    now = time.time()
    cache = _liq_cache
    if cache["data"] is not None:
        if now - cache["ts"] < server_config.get("cache.liquidity_ttl_sec", _LIQ_TTL):
            return cache["data"]
        if not cache.get("refreshing"):
            cache["refreshing"] = True
            threading.Thread(target=_refresh_liquidity, daemon=True).start()
        return cache["data"]
    data = _fetch_liquidity_all()
    cache["data"] = data
    cache["ts"] = now
    return data
