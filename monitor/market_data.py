#!/usr/bin/env python3
"""市场数据获取与指标计算（封装自 monitor.py）

数据源策略：
  - 黄金：新浪伦敦金现货（hf_XAU 实时 + GlobalFuturesService XAU 全量日线，2006 年起），
    落本地 data/gold_daily.csv；gold-api 现货仅在新浪不可用时回退。
    不再用 yfinance GC=F——期货与现货两个口径混用会让首页金价在切源时跳变。
  - 标普500：yfinance 主源，被限流/封锁时回退 FRED 日线 CSV。
"""
import csv
import datetime
import io
import json
import os
import time

import pandas as pd
import yfinance as yf
from curl_cffi import requests as creq

import apiconfig
import source_health

# 代码位于工作区根下一级子目录，data/logs/api.yml/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
GOLD_CACHE = os.path.join(DATA_DIR, "gold_daily.csv")
YF_RETRY_AFTER = 600  # yfinance 失败后重试间隔（秒）

# 黄金主源：新浪伦敦金现货（免 key，境内可达）。实时走 hq.sinajs.cn，
# 日线走 GlobalFuturesService（XAU 全量历史，单次 ~5000 根）。URL 集中配置在 api.yml [gold]。
SINA_HEADERS = {"Referer": apiconfig.get("sina", "referer", "https://finance.sina.com.cn/")}
SINA_GOLD_QUOTE_URL = apiconfig.get("gold", "sina_quote_url",
                                    "%shf_XAU" % apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list="))
SINA_GOLD_HIST_URL = apiconfig.get(
    "gold", "sina_daily_url",
    "https://stock.finance.sina.com.cn/futures/api/jsonp.php/"
    "var%20_=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=XAU")
GOLD_HIST_TTL = 6 * 3600  # 全量日线重拉间隔；实时价每次都取
_gold_hist_ts = 0.0

# 黄金回退源（gold-api 现货，免 key）；配置在 api.yml [gold]
GOLD_BASE_URL = str(apiconfig.get("gold", "base_url", "https://api.gold-api.com")).rstrip("/")
GOLD_SPOT_URL = apiconfig.get("gold", "spot_url", GOLD_BASE_URL + "/price/XAU")

# 分时源：东财伦敦金（122.XAU）分钟 K 线，免 key；push2his 偶发断连，多域名重试。
# 新浪 GlobalFuturesService.getGlobalFuturesMinKLine 实测返回空数组，不可用。
EM_XAU_SECID = apiconfig.get("gold", "em_secid", "122.XAU")
_EM_XAU_HOSTS = tuple(apiconfig.get("gold", "em_minute_hosts",
                                    ("https://push2his.eastmoney.com", "https://98.push2his.eastmoney.com")))
EM_XAU_PATH = apiconfig.get("gold", "em_minute_path", "/api/qt/stock/kline/get")
GOLD_INTRADAY_TTL = 60  # 分时缓存秒数
_gold_intraday_cache = {}  # klt -> (ts, points)
# 自建分时源：东财分钟线在本容器被墙（curl 52/56），新浪 GlobalFuturesMinKLine 返回空，
# 无可用外部分钟源。用可达的新浪 hf_XAU 实时现货逐分钟落库自建分时序列。
GOLD_MINUTE_DB = os.path.join(DATA_DIR, "gold_minute.db")
GOLD_MINUTE_SAMPLE_SEC = 60  # 采集节流：同分钟内不重复打新浪
gold_intraday_last_src = None  # 最近一次分时来源："eastmoney"|"local"|None（页面提示用）

# 标普500源（FRED）配置在 api.yml [sp500]；免 key。
SP500_URL = "%s?id=%s" % (
    str(apiconfig.get("sp500", "base_url", "https://fred.stlouisfed.org/graph/fredgraph.csv")).rstrip("/"),
    apiconfig.get("sp500", "series_id", "SP500"))

ASSETS = [
    {"name": "黄金",   "kind": "gold"},
    {"name": "标普500", "yf": "^GSPC", "kind": "sp500"},
]

_yf_last_attempt = {}


# ---------- 回退数据源 ----------

def _fred_sp500_closes():
    r = creq.get(SP500_URL,
                 impersonate="chrome", timeout=25)
    if r.status_code != 200:
        return None
    rows = list(csv.reader(io.StringIO(r.text)))
    closes = []
    for row in rows[1:]:
        if len(row) >= 2 and row[1].strip():
            try:
                closes.append(float(row[1]))
            except ValueError:
                pass
    return closes or None


def _fred_sp500_days():
    """FRED 标普500 全量带日期历史：返回 [[date, close], ...] 或 None。"""
    r = creq.get(SP500_URL,
                 impersonate="chrome", timeout=25)
    if r.status_code != 200:
        return None
    rows = list(csv.reader(io.StringIO(r.text)))
    days = []
    for row in rows[1:]:
        if len(row) >= 2 and row[0].strip() and row[1].strip():
            try:
                days.append([row[0], float(row[1])])
            except ValueError:
                pass
    return days or None


def _load_gold_days():
    """读本地日线缓存，按日期去重（后写的覆盖先写的）并按日期升序返回。"""
    by_date = {}
    if os.path.exists(GOLD_CACHE):
        with open(GOLD_CACHE) as f:
            for row in csv.reader(f):
                if len(row) >= 2 and row[1].strip():
                    try:
                        by_date[row[0]] = float(row[1])
                    except ValueError:
                        pass
    return [[d, v] for d, v in sorted(by_date.items())]


def _save_gold_days(days):
    """原子写：先写临时文件再 os.replace，避免读进程（webapp/多线程）读到半截 CSV。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = GOLD_CACHE + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "close"])
        w.writerows(days)
    os.replace(tmp, GOLD_CACHE)


def _sina_gold_hist():
    """新浪伦敦金现货全量日线 [[date, close], ...]；失败返回 None。"""
    try:
        r = creq.get(SINA_GOLD_HIST_URL, impersonate="chrome", timeout=25)
        t = r.text
        i, j = t.find("(["), t.rfind("])")
        if i < 0 or j <= i:
            return None
        arr = json.loads(t[i + 1:j + 1])
    except Exception:
        return None
    days = []
    for it in arr:
        try:
            days.append([it["date"], float(it["close"])])
        except (KeyError, TypeError, ValueError):
            continue
    return days or None


def _sina_gold_spot():
    """新浪 hf_XAU 实时现货价（美元/盎司）；失败返回 None。"""
    try:
        r = creq.get(SINA_GOLD_QUOTE_URL, headers=SINA_HEADERS,
                     impersonate="chrome", timeout=15)
        r.encoding = "gbk"
        return float(r.text.split('"')[1].split(",")[0])
    except Exception:
        return None


def _gold_days_sina():
    """伦敦金现货日线 [[date, close], ...]：新浪全量历史（6h 缓存，失败回落本地 CSV）
    叠加今日实时价。仅在历史刷新或新增今日行时落盘，避免每次轮询重写全量 CSV。"""
    global _gold_hist_ts
    now = time.time()
    days = _load_gold_days()
    dirty = False
    if not days or now - _gold_hist_ts > GOLD_HIST_TTL:
        hist = _sina_gold_hist()
        if hist:
            days, dirty = hist, True
            _gold_hist_ts = now
    if not days:
        source_health.record("SINA:伦敦金现货", False, "日线与本地缓存均不可用")
        return None
    spot = _sina_gold_spot()
    if spot:
        today = datetime.date.today().isoformat()
        if days[-1][0] == today:
            days[-1][1] = spot
        elif today > days[-1][0]:
            days.append([today, spot])
            dirty = True
    if dirty:
        _save_gold_days(days)
    source_health.record("SINA:伦敦金现货", bool(spot),
                         "" if spot else "实时价取不到，仅用日线收盘")
    return days


def _gold_spot_closes():
    """gold-api 现货回退：逐日累积到本地缓存（无历史，仅新浪整体不可用时用）。"""
    r = creq.get(GOLD_SPOT_URL, impersonate="chrome", timeout=25)
    if r.status_code != 200:
        return None
    spot = json.loads(r.text)["price"]
    today = datetime.date.today().isoformat()
    days = _load_gold_days()
    for d in days:
        if d[0] == today:
            d[1] = spot
            break
    else:
        days.append([today, spot])
    _save_gold_days(days)
    return [c for _, c in days]


def _fallback_closes(kind):
    if kind == "sp500":
        return _fred_sp500_closes(), "FRED"
    return _gold_spot_closes(), "gold-api"


# ---------- 取数（yfinance 优先，失败回退） ----------

def fetch_closes(asset):
    name, kind = asset["name"], asset["kind"]
    if kind == "gold":
        days = _gold_days_sina()
        if days:
            return [c for _, c in days], "新浪·伦敦金现货"
        return _fallback_closes(kind)
    now = time.time()
    try_yf = (now - _yf_last_attempt.get(kind, 0)) > YF_RETRY_AFTER
    if try_yf:
        _yf_last_attempt[kind] = now
        try:
            df = yf.Ticker(asset["yf"]).history(period="1mo", interval="1d")
            if df is not None and not df.empty:
                closes = df["Close"].dropna().astype(float).tolist()
                if closes:
                    return closes, "yfinance"
        except Exception:
            pass  # 封锁/限流，走回退
    closes, src = _fallback_closes(kind)
    if closes:
        return closes, src
    return None, "获取失败"


# ---------- 指标计算 ----------

def compute_metrics(closes):
    if not closes:
        return None
    last = closes[-1]
    prev = closes[-2] if len(closes) >= 2 else last
    chg = (last - prev) / prev * 100 if prev else 0.0

    ma5, trend = None, "—"
    if len(closes) >= 5:
        s = pd.Series(closes)
        ma5 = float(s.tail(5).mean())
        if len(closes) >= 6:
            ma_prev = float(s.iloc[-6:-1].mean())
            trend = "↑ 上行" if ma5 > ma_prev else ("↓ 下行" if ma5 < ma_prev else "→ 走平")
        else:
            trend = "—"

    prev_high = max(closes[:-1]) if len(closes) >= 2 else None
    breakout = prev_high is not None and last > prev_high
    return {"price": last, "chg": chg, "ma5": ma5, "trend": trend,
            "prev_high": prev_high, "breakout": breakout}


# ---------- 供 UI 使用的聚合快照 ----------

def get_snapshot(chart_points=60):
    """返回每个资产的指标 + 近期价格序列，用于界面渲染。

    返回: list[dict]，含 name/price/chg/ma5/trend/prev_high/breakout/source/history。
    history 为近期收盘价列表（最新在末尾），供走势图使用。
    """
    results = []
    for a in ASSETS:
        closes, source = fetch_closes(a)
        if closes:
            m = compute_metrics(closes)
            m["name"] = a["name"]
            m["source"] = source
            m["history"] = closes[-chart_points:]
            results.append(m)
        else:
            results.append({"name": a["name"], "price": None, "source": "获取失败",
                            "history": []})
    return results


def gold_intraday(klt=5, limit=1500):
    """伦敦金分钟级 [[dt, price], ...]（dt 'YYYY-MM-DD HH:MM'，升序，最新在末尾）。

    klt: 1=当日 1 分钟 / 5=近数日 5 分钟 / 60=近一月小时线。60s 进程内缓存，
    拉取失败回落旧值，都没有返回 None。东财分钟源不可达时回退本地自建分时
    （新浪 hf_XAU 逐分钟采集），来源记到 gold_intraday_last_src。"""
    global gold_intraday_last_src
    ent = _gold_intraday_cache.get(klt)
    now = time.time()
    if ent and now - ent[0] < GOLD_INTRADAY_TTL:
        return ent[1]
    for host in _EM_XAU_HOSTS:
        try:
            r = creq.get(host + EM_XAU_PATH,
                         params={"secid": EM_XAU_SECID, "fields1": "f1,f2,f3,f4,f5,f6",
                                 "fields2": "f51,f53", "klt": klt, "fqt": "1",
                                 "lmt": limit, "end": "20500101",
                                 "ut": "fa5fd1943c7b386f172d6893dbfba10b"},
                         headers={"Referer": "https://quote.eastmoney.com/"},
                         impersonate="chrome", timeout=20)
            ks = (r.json().get("data") or {}).get("klines") or []
            pts = []
            for s in ks:
                f = s.split(",")
                if len(f) >= 2 and f[0] and f[1]:
                    try:
                        pts.append([f[0], float(f[1])])
                    except ValueError:
                        pass
            if pts:
                gold_intraday_last_src = "eastmoney"
                _gold_intraday_cache[klt] = (now, pts)
                return pts
        except Exception:
            continue  # 换域名重试
    # 东财分钟源不可达 → 回退本地自建分时（新浪 hf_XAU 逐分钟采集落库）
    try:
        gold_minute_sample()
        local = gold_minute_series(klt, limit)
        if local:
            gold_intraday_last_src = "local"
            _gold_intraday_cache[klt] = (now, local)
            return local
    except Exception:
        pass
    gold_intraday_last_src = None
    return ent[1] if ent else None


def _gold_minute_conn():
    """自建分时库连接（建表）。"""
    import sqlite3
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(GOLD_MINUTE_DB)
    conn.execute("CREATE TABLE IF NOT EXISTS gold_minute"
                 "(ts TEXT PRIMARY KEY, price REAL)")
    conn.commit()
    return conn


def gold_minute_sample(force=False):
    """采集一次新浪 hf_XAU 现货价并落库。节流：同分钟内不重复打新浪（除非 force）。

    返回 (ts, price) 或 None（新浪取不到 / 本分钟内已采过）。"""
    now = datetime.datetime.now()
    cur_min = now.strftime("%Y-%m-%d %H:%M")
    if not force:
        conn = _gold_minute_conn()
        try:
            row = conn.execute("SELECT ts FROM gold_minute ORDER BY ts DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        if row and row[0] == cur_min and (now - datetime.datetime.strptime(
                row[0], "%Y-%m-%d %H:%M")).total_seconds() < GOLD_MINUTE_SAMPLE_SEC:
            return None
    spot = _sina_gold_spot()
    if not spot:
        return None
    conn = _gold_minute_conn()
    try:
        conn.execute("INSERT OR REPLACE INTO gold_minute(ts, price) VALUES(?,?)",
                     (cur_min, spot))
        conn.commit()
    finally:
        conn.close()
    return (cur_min, spot)


def gold_minute_series(klt=1, limit=1500):
    """读本地自建分时序列，按 klt 重采样。返回 [[dt, price], ...] 升序。

    klt=1 仅返回当日（对齐 UI「当日分时」）；5/60 为 5 分钟/小时桶末价。无数据返回 []。
    """
    conn = _gold_minute_conn()
    try:
        rows = conn.execute("SELECT ts, price FROM gold_minute ORDER BY ts").fetchall()
    finally:
        conn.close()
    if not rows:
        return []
    if klt == 1:
        today = datetime.date.today().isoformat()
        return [[ts, p] for ts, p in rows if ts.startswith(today)][-limit:]
    buckets = {}
    for ts, price in rows:
        try:
            dt = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        buckets[dt.replace(minute=(dt.minute // klt) * klt)] = price
    pts = [[b.strftime("%Y-%m-%d %H:%M"), v] for b, v in sorted(buckets.items())]
    return pts[-limit:]


def get_dated_history():
    """带日期的历史序列，供金价走势页渲染真实日期轴。

    返回 list[dict]：{name, dates, closes, source}。
    标普500 走 FRED 全量（带日期）；黄金走新浪伦敦金现货全量日线（2006 年起）。
    与 get_snapshot 一样只读，不改采集逻辑。
    """
    out = []
    sd = _fred_sp500_days()
    if sd:
        out.append({"name": "标普500",
                    "dates": [d[0] for d in sd],
                    "closes": [d[1] for d in sd],
                    "source": "FRED"})
    gd = _gold_days_sina()
    if gd:
        out.append({"name": "黄金",
                    "dates": [d[0] for d in gd],
                    "closes": [d[1] for d in gd],
                    "source": "新浪·伦敦金现货"})
    return out
