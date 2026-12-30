#!/usr/bin/env python3
# fx.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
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


def _pkg():
    from body.core.data_engine import core_engine as _m
    return _m
from .config import ROOT
from .config import _cfg_get
from .config import UA
from .config import _record_health
from .config import log


FX_DB = os.path.join(ROOT, "data", "fx.db")

FX_MAX_DAYS = 3000          # 东财日频 K 线单次上限（追溯硬上限，约 11 年）

FX_LIST_URL = str(_cfg_get("eastmoney", "fx_list_url", "http://push2.eastmoney.com/api/qt/clist/get"))

FX_KLINE_URL = str(_cfg_get("eastmoney", "fx_kline_url", "http://push2his.eastmoney.com/api/qt/stock/kline/get"))

FX_USD_SECID = {"CNY": "120.USDCNYC"}   # CNY 走人民币中间价（不在 m:119 板块内）

_FX_USD_CCY = ("CNY", "HKD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD",
               "SGD", "KRW", "THB", "MYR", "IDR", "PHP", "VND", "INR", "MXN",
               "BRL", "ZAR", "PLN", "CZK", "SEK", "NOK", "ILS", "TRY", "ARS",
               "CLP", "COP", "PEN", "TWD", "DOP", "EGP", "HUF", "HNL", "MOP")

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
    return _pkg().FX_USD_SECID.get(code, "119.USD" + code)

_FX_BASES = ("USD", "EUR", "GBP", "HKD", "NZD", "SGD")

def _fx_quote_code(code):
    """从货币对代码提取报价币种：USDEUR→EUR，USDCNYC→CNY（C 为中间价后缀）。"""
    code = str(code or "")
    for b in _pkg()._FX_BASES:
        if code.startswith(b):
            q = code[len(b):]
            return "CNY" if q == "CNYC" else q
    return ""

def _fx_conn():
    """打开 fx.db，建 fx_daily/fx_meta 表；返回 sqlite3.Row 连接。"""
    import sqlite3
    os.makedirs(os.path.dirname(_pkg().FX_DB), exist_ok=True)
    c = sqlite3.connect(_pkg().FX_DB, timeout=30)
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
    （fx_meta 记 pairs_failed），币种全集由本地 _pkg()._FX_USD_CCY 兜底。带本地缓存。
    """
    hit, value = _pkg()._fx_em_list_cached()
    if hit:
        return value
    pairs = _pkg()._fx_em_list_fetch()
    _pkg()._fx_em_list_store(pairs)
    _pkg()._FX_MEM["pairs"] = pairs
    return pairs

def _fx_em_list_cached():
    """返回 (hit, value)：内存/DB 今日缓存命中返回 True；否则 miss。"""
    if "pairs" in _pkg()._FX_MEM:
        return True, _pkg()._FX_MEM["pairs"]
    conn = _pkg()._fx_conn()
    try:
        row = conn.execute("SELECT value, updated FROM fx_meta WHERE key='pairs'").fetchone()
        if row and row["updated"] and row["updated"] >= _pkg()._fx_today():
            _pkg()._FX_MEM["pairs"] = json.loads(row["value"])
            _record_health("东财-外汇货币对", True)
            return True, _pkg()._FX_MEM["pairs"]
        # 今日已确认不可达 → 不再打网络，直接用内置清单
        row = conn.execute("SELECT updated FROM fx_meta WHERE key='pairs_failed'").fetchone()
        if row and row["updated"] and row["updated"] >= _pkg()._fx_today():
            _pkg()._FX_MEM["pairs"] = {}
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
            _pkg()._fx_throttle()
            try:
                r = creq.get(_pkg().FX_LIST_URL, params={
                    "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                    "fid": "f3", "fs": "m:119", "fields": "f12,f14,f2"},
                    headers=_pkg()._FX_HEAD, impersonate="chrome", timeout=12)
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
        conn = _pkg()._fx_conn()
        try:
            conn.execute("INSERT OR REPLACE INTO fx_meta VALUES ('pairs', ?, ?)",
                         (json.dumps(pairs, ensure_ascii=False), _pkg()._fx_today()))
            conn.commit()
        finally:
            conn.close()
        _record_health("东财-外汇货币对", True)
    else:
        conn = _pkg()._fx_conn()
        try:
            conn.execute("INSERT OR REPLACE INTO fx_meta VALUES ('pairs_failed', '', ?)",
                         (_pkg()._fx_today(),))
            conn.commit()
        finally:
            conn.close()
        _record_health("东财-外汇货币对", False, "板块列表不可达（限流），已回退内置币种清单")

def _fx_throttle(min_gap=3.0):
    """东财 data API 对短时高频请求极敏感（空响应/直接断连），故全局串行节流。"""
    import time as _t
    wait = min_gap - (_t.time() - _pkg()._FX_LAST_REQ[0])
    if wait > 0:
        _t.sleep(wait)
    _pkg()._FX_LAST_REQ[0] = _t.time()

def _fx_em_klines(secid, lmt=FX_MAX_DAYS):
    """东财日频 K 线 -> [(date, open, high, low, close)]。

    远端请求全局串行（_pkg()._FX_LOCK + 节流），避免并发打满东财后被断连，
    也避免并发占满 uvicorn 线程池。
    """
    import time as _t
    # K 线对短时高频请求敏感，失败后长退避重试（最多 5 轮：5/10/15/20s）
    for i in range(5):
        with _pkg()._FX_LOCK:
            _pkg()._fx_throttle()
            try:
                r = creq.get(_pkg().FX_KLINE_URL, params={
                    "secid": secid, "klt": 101, "fqt": 0, "lmt": lmt, "end": 20500101,
                    "fields1": "f1,f2,f3,f4,f5,f6",
                    "fields2": "f51,f52,f53,f54,f55,f56,f57,f58"},
                    headers=_pkg()._FX_HEAD, impersonate="chrome", timeout=15)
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
    secid = _pkg()._fx_usd_secid(code)
    want = max(1, min(int(days or _pkg().FX_MAX_DAYS), _pkg().FX_MAX_DAYS))
    key = "k:%s:%d" % (secid, want)
    if _pkg()._FX_MEM.get(key):
        return _pkg()._FX_MEM[key]
    conn = _pkg()._fx_conn()

    def _local():
        return conn.execute("SELECT date, close FROM fx_daily WHERE symbol=? "
                            "ORDER BY date", (secid,)).fetchall()

    try:
        local = [(r["date"], r["close"]) for r in _local()]
        # 库内最新日期够新且条数已满足本次天数需求时直接用缓存，不发请求。
        if local and local[-1][0] >= _pkg()._fx_last_trading_day() and len(local) >= want:
            _pkg()._FX_MEM[key] = local
            _record_health("东财-外汇K线", True)
            return local
        remote = _pkg()._fx_em_klines(secid, want)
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
            _pkg()._FX_MEM[key] = local
        return local
    finally:
        conn.close()

def _fx_last_trading_day():
    """昨天的日期字符串（今日行情可能未出，故以昨日为新鲜度下限）。"""
    return (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")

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
    """商品美元计价历史 [(date, usd_price)]（复用 tools_api 包 get_commodities_history）。fail-closed。"""
    try:
        from body.core.data_engine import tools_api as _ta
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
    days 受 _pkg().FX_MAX_DAYS（3000 天，约 11 年）上限约束。返回按日期升序。
    """
    base = str(base or "USD").strip().upper()
    quote = str(quote or "CNY").strip().upper()
    if not base or not quote or base == quote:
        return []
    days = max(1, min(int(days or 365), _pkg().FX_MAX_DAYS))
    # T8 商品伪币种：base=USD + quote∈商品 → 商品美元计价历史
    comm = _FX_COMMODITIES.get(quote)
    if comm and base == "USD":
        return _pkg()._fx_commodity_series(comm["code"], days)
    if base == "USD":
        return _pkg()._fx_usd_series(quote, days)[-(days or 1):] if quote != "USD" else []
    a = _pkg()._fx_usd_series(base, days)
    if quote == "USD":
        return [(d, 1.0 / c) for d, c in a[-(days or 1):] if c]
    b = _pkg()._fx_usd_series(quote, days)
    bmap = dict(b)
    out = []
    for d, a_rate in a[-(days or 1):]:
        b_rate = bmap.get(d)
        if a_rate and b_rate:
            out.append((d, b_rate / a_rate))
    return out

def fx_spot(base="USD", quote="CNY"):
    """当前汇率（库内最新收盘价，1 base = ? quote）。无数据返回 None。"""
    h = _pkg().fx_history(base, quote, days=3)
    return h[-1][1] if h else None

def fx_currencies():
    """全量货币清单。usable=可算历史的币种（本地美元基准清单为主）；
    all=板块内出现的全部币种；pairs=货币对中文表；names=币种中文名。"""
    pairs = dict(_pkg()._fx_em_list())
    pairs.setdefault("USDCNYC", "美元人民币中间价")
    usd = sorted(set(_pkg()._FX_USD_CCY) |
                 {c[3:] for c in pairs if re.fullmatch(r"USD[A-Z]{3}", c)})
    usable = ["USD", "CNY"] + usd
    # 货币对代码为连写（USDEUR），不能用 \b[A-Z]{3}\b 拆，按基准前缀切分。
    all_codes = set(usable)
    for c in pairs:
        pref = next((b for b in _pkg()._FX_BASES if str(c).startswith(b)), None)
        if pref:
            all_codes.add(pref)
            q = _pkg()._fx_quote_code(c)
            if q:
                all_codes.add(q)
    names = dict(_pkg()._FX_CCY_CN)
    for code, name in pairs.items():
        name = str(name or "")
        if code == "USDCNYC":
            names.setdefault("CNY", "人民币")
        elif re.fullmatch(r"USD[A-Z]{3}", code) and name.startswith("美元兑"):
            names.setdefault(code[3:], name[3:])
    return {"usable": usable, "all": sorted(all_codes), "pairs": pairs,
            "names": names, "max_days": _pkg().FX_MAX_DAYS}
