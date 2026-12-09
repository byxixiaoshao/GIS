#!/usr/bin/env python3
"""市场数据获取与指标计算（封装自 monitor.py）

数据源策略：
  - 主源：yfinance（黄金 GC=F，标普500 ^GSPC）。
  - 回退源：Yahoo Finance 限流/封锁时自动切换——
      标普500 用 FRED 日线 CSV；黄金用 gold-api 实时现货，并写入本地
      每日历史缓存（data/gold_daily.csv）以计算 5 日均线与前高。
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

# 代码位于工作区根下一级子目录，data/logs/api.yml/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
GOLD_CACHE = os.path.join(DATA_DIR, "gold_daily.csv")
YF_RETRY_AFTER = 600  # yfinance 失败后重试间隔（秒）

# 黄金源（gold-api）配置集中在 api.yml [gold]；base_url 免key，OHLC 历史需 api_key。
# api_key 留空则不发认证请求，退回现货逐日累积（见 _gold_ohlc_backfill）。
GOLD_BASE_URL = str(apiconfig.get("gold", "base_url", "https://api.gold-api.com")).rstrip("/")
GOLD_API_KEY = str(apiconfig.get("gold", "api_key", ""))
GOLD_OHLC_URL = GOLD_BASE_URL + "/ohlc/XAU"
GOLD_SPOT_URL = GOLD_BASE_URL + "/price/XAU"

# 标普500源（FRED）配置在 api.yml [sp500]；免 key。
SP500_URL = "%s?id=%s" % (
    str(apiconfig.get("sp500", "base_url", "https://fred.stlouisfed.org/graph/fredgraph.csv")).rstrip("/"),
    apiconfig.get("sp500", "series_id", "SP500"))

ASSETS = [
    {"name": "黄金",   "yf": "GC=F",  "kind": "gold"},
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
    days = []
    if os.path.exists(GOLD_CACHE):
        with open(GOLD_CACHE) as f:
            for row in csv.reader(f):
                if len(row) >= 2 and row[1].strip():
                    try:
                        days.append([row[0], float(row[1])])
                    except ValueError:
                        pass
    return days


def _save_gold_days(days):
    """原子写：先写临时文件再 os.replace，避免读进程（webapp/多线程）读到半截 CSV。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = GOLD_CACHE + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "close"])
        w.writerows(days)
    os.replace(tmp, GOLD_CACHE)


def _gold_ohlc_backfill(days):
    """用 gold-api OHLC 日线回填历史到 days（就地修改，返回是否成功）。
    未配置 GOLD_API_KEY 时直接跳过（不发请求），保持现货逐日累积。
    """
    if not GOLD_API_KEY:
        return False
    try:
        r = creq.get(GOLD_OHLC_URL,
                     headers={"x-api-key": GOLD_API_KEY,
                              "Accept": "application/json"},
                     impersonate="chrome", timeout=25)
        if r.status_code != 200:
            return False
        data = json.loads(r.text)
    except Exception:
        return False
    # 响应兼容 list 或 {data: list}；每项取日期 + 收盘价（close/price/c）
    rows = data if isinstance(data, list) else (data.get("data") or data.get("prices") or [])
    have = {d[0] for d in days}
    added = 0
    for it in rows:
        try:
            d = (it.get("date") or it.get("datetime") or it.get("t") or "")[:10]
            c = it.get("close", it.get("price", it.get("c")))
            if d and c is not None and d not in have:
                days.append([d, float(c)])
                have.add(d)
                added += 1
        except (AttributeError, TypeError, ValueError):
            continue
    if added:
        days.sort(key=lambda x: x[0])
    return added > 0


def _gold_spot_closes():
    r = creq.get(GOLD_SPOT_URL,
                 impersonate="chrome", timeout=25)
    if r.status_code != 200:
        return None
    spot = json.loads(r.text)["price"]
    today = datetime.date.today().isoformat()
    days = _load_gold_days()
    # 优先用 OHLC 历史补齐过去日期（需 key；未配置则跳过）
    _gold_ohlc_backfill(days)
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
    name, yf_sym, kind = asset["name"], asset["yf"], asset["kind"]
    now = time.time()
    try_yf = (now - _yf_last_attempt.get(kind, 0)) > YF_RETRY_AFTER
    if try_yf:
        _yf_last_attempt[kind] = now
        try:
            df = yf.Ticker(yf_sym).history(period="1mo", interval="1d")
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


def get_dated_history():
    """带日期的历史序列，供金价走势页渲染真实日期轴。

    返回 list[dict]：{name, dates, closes, source}。
    标普500 走 FRED 全量（带日期）；黄金走 gold_daily.csv（逐日累积，初期点数少）。
    与 get_snapshot 一样只读，不改采集逻辑。
    """
    out = []
    sd = _fred_sp500_days()
    if sd:
        out.append({"name": "标普500",
                    "dates": [d[0] for d in sd],
                    "closes": [d[1] for d in sd],
                    "source": "FRED"})
    gd = _load_gold_days()
    if gd:
        out.append({"name": "黄金",
                    "dates": [d[0] for d in gd],
                    "closes": [d[1] for d in gd],
                    "source": "gold-api"})
    return out
