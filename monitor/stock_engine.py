#!/usr/bin/env python3
"""股票数据引擎：新浪行情直连 → SQLite + 技术指标（无 Docker、无 API Key、纯 Python）。

数据源（新浪，本 IP 可达）：
  实时  https://hq.sinajs.cn/list=<code,...>
  日K  quotes.sina.cn CN_MarketDataService.getKLineData      （A 股 / 指数）
       stock.finance.sina.com.cn US_MinKService.getDailyK     （美股）

为何不用 AkShare / yfinance：
  - yfinance 走 Yahoo，本 IP 被 403 封锁；
  - AkShare 1.20 已安装可导入，但其中文/美股日线接口依赖 py_mini_racer，
    其原生库在本 PRoot/musl 容器报「Error relocating libmini_racer.so」；
    其余可用接口需爬全市场 70 页，不满足轻量要求。
  故直接对接 AkShare 的同一上游（新浪），只取需要的几只标的。

指标：MA5 / MA20 / RSI(14) / MACD(12,26,9)，并给出金叉、死叉与多空状态。
表结构与黄金日线数据一致（date + close，扩展为 OHLCV）。
"""
import datetime
import io
import logging
import os
import re
import sqlite3
import time

import pandas as pd
from curl_cffi import requests as creq

import apiconfig
import quant_calc as qc
import timeutil

# 代码位于工作区根下一级子目录，data/logs/api.yml/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "stock.db")

INTERVAL = 300          # 轮询间隔（秒）
TIMEOUT = 20            # 单请求超时（秒）
MIN_BARS = 60           # 历史 K 线最少保留根数，低于则重新拉取
US_KEEP = 500           # 美股历史只保留最近 N 根，控制库体积
CN_KEEP = 80            # A 股每次拉取的 K 线根数

# 新浪源配置集中在 api.yml [sina]（免 key）；实时行情地址 + 必需的 Referer。
SINA_REALTIME_URL = str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list=")).rstrip("=") + "="
HEADERS = {"Referer": apiconfig.get("sina", "referer", "https://finance.sina.com.cn/")}

# symbol: 数据库主键 / sina: 实时行情代码 / kind: us=A股美股 / cn=A股与指数
STOCKS = [
    # ===== 美股（新浪 gb_ 前缀 + 小写 ticker）=====
    # ETF / 指数
    {"symbol": "SPY", "sina": "gb_spy", "kind": "us", "market": "美股",
     "name": "SPDR 标普500 ETF"},
    {"symbol": "QQQ", "sina": "gb_qqq", "kind": "us", "market": "美股",
     "name": "Invesco 纳指100 ETF"},
    {"symbol": "DIA", "sina": "gb_dia", "kind": "us", "market": "美股",
     "name": "道琼斯工业 ETF"},
    {"symbol": "IWM", "sina": "gb_iwm", "kind": "us", "market": "美股",
     "name": "罗素2000 ETF"},
    # 科技
    {"symbol": "NVDA", "sina": "gb_nvda", "kind": "us", "market": "美股",
     "name": "英伟达"},
    {"symbol": "AAPL", "sina": "gb_aapl", "kind": "us", "market": "美股",
     "name": "苹果"},
    {"symbol": "MSFT", "sina": "gb_msft", "kind": "us", "market": "美股",
     "name": "微软"},
    {"symbol": "GOOGL", "sina": "gb_googl", "kind": "us", "market": "美股",
     "name": "谷歌A"},
    {"symbol": "AMZN", "sina": "gb_amzn", "kind": "us", "market": "美股",
     "name": "亚马逊"},
    {"symbol": "META", "sina": "gb_meta", "kind": "us", "market": "美股",
     "name": "Meta 平台"},
    {"symbol": "TSLA", "sina": "gb_tsla", "kind": "us", "market": "美股",
     "name": "特斯拉"},
    {"symbol": "AVGO", "sina": "gb_avgo", "kind": "us", "market": "美股",
     "name": "博通"},
    {"symbol": "AMD", "sina": "gb_amd", "kind": "us", "market": "美股",
     "name": "AMD"},
    {"symbol": "MU", "sina": "gb_mu", "kind": "us", "market": "美股",
     "name": "美光科技"},
    {"symbol": "ORCL", "sina": "gb_orcl", "kind": "us", "market": "美股",
     "name": "甲骨文"},
    {"symbol": "CRM", "sina": "gb_crm", "kind": "us", "market": "美股",
     "name": "赛富时"},
    # 金融
    {"symbol": "JPM", "sina": "gb_jpm", "kind": "us", "market": "美股",
     "name": "摩根大通"},
    {"symbol": "V", "sina": "gb_v", "kind": "us", "market": "美股",
     "name": "Visa"},
    {"symbol": "MA", "sina": "gb_ma", "kind": "us", "market": "美股",
     "name": "万事达"},
    {"symbol": "BAC", "sina": "gb_bac", "kind": "us", "market": "美股",
     "name": "美国银行"},
    {"symbol": "GS", "sina": "gb_gs", "kind": "us", "market": "美股",
     "name": "高盛"},
    # 医疗
    {"symbol": "UNH", "sina": "gb_unh", "kind": "us", "market": "美股",
     "name": "联合健康"},
    {"symbol": "JNJ", "sina": "gb_jnj", "kind": "us", "market": "美股",
     "name": "强生"},
    {"symbol": "LLY", "sina": "gb_lly", "kind": "us", "market": "美股",
     "name": "礼来"},
    {"symbol": "ABBV", "sina": "gb_abbv", "kind": "us", "market": "美股",
     "name": "艾伯维"},
    # 消费 / 工业 / 能源
    {"symbol": "WMT", "sina": "gb_wmt", "kind": "us", "market": "美股",
     "name": "沃尔玛"},
    {"symbol": "COST", "sina": "gb_cost", "kind": "us", "market": "美股",
     "name": "好市多"},
    {"symbol": "KO", "sina": "gb_ko", "kind": "us", "market": "美股",
     "name": "可口可乐"},
    {"symbol": "MCD", "sina": "gb_mcd", "kind": "us", "market": "美股",
     "name": "麦当劳"},
    {"symbol": "XOM", "sina": "gb_xom", "kind": "us", "market": "美股",
     "name": "埃克森美孚"},
    {"symbol": "BA", "sina": "gb_ba", "kind": "us", "market": "美股",
     "name": "波音"},
    {"symbol": "CAT", "sina": "gb_cat", "kind": "us", "market": "美股",
     "name": "卡特彼勒"},
    {"symbol": "GE", "sina": "gb_ge", "kind": "us", "market": "美股",
     "name": "通用电气"},
    # 中概
    {"symbol": "BABA", "sina": "gb_baba", "kind": "us", "market": "美股",
     "name": "阿里巴巴"},
    {"symbol": "PDD", "sina": "gb_pdd", "kind": "us", "market": "美股",
     "name": "拼多多"},
    {"symbol": "JD", "sina": "gb_jd", "kind": "us", "market": "美股",
     "name": "京东"},
    {"symbol": "NIO", "sina": "gb_nio", "kind": "us", "market": "美股",
     "name": "蔚来"},
    # ===== A股（新浪 sh/sz 前缀，含指数与行业龙头）=====
    # 指数
    {"symbol": "sh000001", "sina": "sh000001", "kind": "cn", "market": "A股",
     "name": "上证指数"},
    {"symbol": "sz399001", "sina": "sz399001", "kind": "cn", "market": "A股",
     "name": "深证成指"},
    {"symbol": "sh000300", "sina": "sh000300", "kind": "cn", "market": "A股",
     "name": "沪深300"},
    {"symbol": "sh000016", "sina": "sh000016", "kind": "cn", "market": "A股",
     "name": "上证50"},
    {"symbol": "sz399006", "sina": "sz399006", "kind": "cn", "market": "A股",
     "name": "创业板指"},
    {"symbol": "sh000688", "sina": "sh000688", "kind": "cn", "market": "A股",
     "name": "科创50"},
    # 白酒 / 食品
    {"symbol": "sh600519", "sina": "sh600519", "kind": "cn", "market": "A股",
     "name": "贵州茅台"},
    {"symbol": "sz000858", "sina": "sz000858", "kind": "cn", "market": "A股",
     "name": "五粮液"},
    {"symbol": "sh600887", "sina": "sh600887", "kind": "cn", "market": "A股",
     "name": "伊利股份"},
    # 新能源 / 汽车
    {"symbol": "sz300750", "sina": "sz300750", "kind": "cn", "market": "A股",
     "name": "宁德时代"},
    {"symbol": "sz002594", "sina": "sz002594", "kind": "cn", "market": "A股",
     "name": "比亚迪"},
    {"symbol": "sh601012", "sina": "sh601012", "kind": "cn", "market": "A股",
     "name": "隆基绿能"},
    # 金融
    {"symbol": "sh601318", "sina": "sh601318", "kind": "cn", "market": "A股",
     "name": "中国平安"},
    {"symbol": "sh600036", "sina": "sh600036", "kind": "cn", "market": "A股",
     "name": "招商银行"},
    {"symbol": "sh600030", "sina": "sh600030", "kind": "cn", "market": "A股",
     "name": "中信证券"},
    {"symbol": "sh601166", "sina": "sh601166", "kind": "cn", "market": "A股",
     "name": "兴业银行"},
    # 科技 / 半导体
    {"symbol": "sh688981", "sina": "sh688981", "kind": "cn", "market": "A股",
     "name": "中芯国际"},
    {"symbol": "sz002475", "sina": "sz002475", "kind": "cn", "market": "A股",
     "name": "立讯精密"},
    {"symbol": "sz000333", "sina": "sz000333", "kind": "cn", "market": "A股",
     "name": "美的集团"},
    # 医药 / 资源 / 公用
    {"symbol": "sh600276", "sina": "sh600276", "kind": "cn", "market": "A股",
     "name": "恒瑞医药"},
    {"symbol": "sh601899", "sina": "sh601899", "kind": "cn", "market": "A股",
     "name": "紫金矿业"},
    {"symbol": "sh600900", "sina": "sh600900", "kind": "cn", "market": "A股",
     "name": "长江电力"},
]

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("stock_engine")


# ---------- HTTP ----------

def _get(url):
    r = creq.get(url, headers=HEADERS, impersonate="chrome", timeout=TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError("HTTP %d: %s" % (r.status_code, r.text[:80]))
    return r.text


# ---------- 实时行情 ----------

def fetch_realtime(codes):
    """返回 {代码: {name,price,prev_close,change_pct,open,high,low,volume,ts}}。"""
    text = _get(SINA_REALTIME_URL + ",".join(codes))
    out = {}
    for line in text.split(";"):
        m = re.search(r'hq_str_(\w+)="([^"]*)"', line)
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        if not payload:
            continue  # 休市或代码无效时新浪返回空
        f = payload.split(",")
        f = [x.strip() for x in f]
        if code.startswith("gb_"):
            # 0名称 1现价 2涨跌幅% 3时间 4涨跌额 5开 6高 7低 10成交量
            price, chg = float(f[1]), float(f[4])
            out[code] = {"name": f[0], "price": price,
                         "prev_close": price - chg,
                         "change_pct": float(f[2]) if f[2] else None,
                         "open": float(f[5]), "high": float(f[6]),
                         "low": float(f[7]), "volume": float(f[10]),
                         "ts": f[3]}
        else:
            # 0名称 1开 2昨收 3现价 4高 5低 8成交量
            price, prev = float(f[3]), float(f[2])
            out[code] = {"name": f[0], "price": price,
                         "prev_close": prev,
                         "change_pct": (price - prev) / prev * 100 if prev else None,
                         "open": float(f[1]),
                         "high": float(f[4]), "low": float(f[5]),
                         "volume": float(f[8]), "ts": ""}
    return out


# ---------- 日 K 线 ----------

def fetch_daily_cn(symbol, datalen=CN_KEEP):
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/"
           "CN_MarketDataService.getKLineData?symbol=%s&scale=240&ma=no&datalen=%d"
           % (symbol, datalen))
    rows = pd.read_json(io.StringIO(_get(url)))
    return _norm(rows, {"day": "date", "open": "open", "high": "high",
                       "low": "low", "close": "close", "volume": "volume"})


def fetch_daily_us(symbol):
    url = ("https://stock.finance.sina.com.cn/usstock/api/jsonp_v2.php/"
           "var%20_=/US_MinKService.getDailyK?symbol=" + symbol)
    text = _get(url)
    m = re.search(r'\((\[.*\])\)', text, re.S)
    rows = pd.read_json(io.StringIO(m.group(1) if m else text))
    return _norm(rows.tail(US_KEEP), {"d": "date", "o": "open", "h": "high",
                                     "l": "low", "c": "close", "v": "volume"})


def _norm(rows, mapping):
    if rows is None or rows.empty:
        return pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
    df = rows.rename(columns=mapping)
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["close"]).reset_index(drop=True)


# ---------- 指标 ----------

def calc_indicators(closes):
    """输入收盘价序列（旧→新），输出指标字典。

    RSI/MACD 数值由 quant_calc 计算（AGENT.md 铁律：数值必出自 quant_calc），
    blocked（样本不足/avg_loss=0）时该指标为 None，不估算；交叉状态仅是
    相邻两值的大小比较，用与 quant_calc 相同递推口径的 pandas EMA 序列判定。
    """
    s = pd.Series([c for c in closes if c is not None], dtype=float)
    res = {"bars": int(len(s)), "ma5": None, "ma20": None, "rsi": None,
           "macd": None, "macd_signal": None, "macd_hist": None,
           "ma_state": "—", "macd_state": "—", "signal": "—"}
    if len(s) < 2:
        return res
    res["ma5"] = float(s.tail(5).mean()) if len(s) >= 5 else None
    res["ma20"] = float(s.tail(20).mean()) if len(s) >= 20 else None
    if len(s) >= 15:
        r = qc.rsi(s.tolist())
        res["rsi"] = float(r["value"]["float"]) if r["status"] == "ok" else None
    if len(s) >= 35:
        close = s
        macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
        sig = macd.ewm(span=9, adjust=False).mean()
        r = qc.macd(s.tolist())
        if r["status"] == "ok":
            # quant_calc 契约：DIF/DEA/HIST=2*(DIF-DEA)（国内行情软件口径）
            res["macd"] = float(r["value"]["dif"])
            res["macd_signal"] = float(r["value"]["dea"])
            res["macd_hist"] = float(r["value"]["hist"])
        res["macd_state"] = _cross(macd.iloc[-2], sig.iloc[-2], macd.iloc[-1], sig.iloc[-1])
    if res["ma5"] is not None and res["ma20"] is not None and len(s) >= 22:
        prev5 = float(s.iloc[-6:-1].tail(5).mean())
        prev20 = float(s.iloc[-21:-1].tail(20).mean())
        res["ma_state"] = _cross(prev5, prev20, res["ma5"], res["ma20"])
    parts = [p for p in (res["ma_state"], res["macd_state"]) if p != "—"]
    res["signal"] = " / ".join(parts) if parts else "—"
    return res


def _cross(prev_a, prev_b, a, b):
    """a 相对 b 的交叉状态：金叉 / 死叉 / 多头 / 空头。"""
    if prev_a <= prev_b and a > b:
        return "金叉"
    if prev_a >= prev_b and a < b:
        return "死叉"
    return "多头" if a > b else "空头"


# ---------- SQLite ----------

def get_conn(db_path=DB_PATH):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("""CREATE TABLE IF NOT EXISTS stock_daily (
        symbol TEXT NOT NULL,
        date TEXT NOT NULL,
        open REAL, high REAL, low REAL, close REAL, volume REAL,
        PRIMARY KEY (symbol, date)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS stock_latest (
        symbol TEXT PRIMARY KEY,
        name TEXT, market TEXT, price REAL, prev_close REAL,
        change REAL, change_pct REAL,
        ma5 REAL, ma20 REAL, rsi REAL,
        macd REAL, macd_signal REAL, macd_hist REAL,
        ma_state TEXT, macd_state TEXT, signal TEXT,
        bars INTEGER, updated_at TEXT
    )""")
    # 历史行 updated_at 为 ISO 带 'T'，统一替换为空格口径（幂等）
    conn.execute("UPDATE stock_latest SET updated_at=REPLACE(updated_at,'T',' ') "
                 "WHERE updated_at LIKE '____-__-__T%:%'")
    return conn


def upsert_bars(conn, symbol, df):
    if df.empty:
        return 0
    rows = [tuple(r) for r in df[["date", "open", "high", "low", "close", "volume"]].values]
    conn.executemany(
        "INSERT OR REPLACE INTO stock_daily "
        "(symbol,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
        [(symbol,) + r for r in rows])
    return len(rows)


# 新浪美股 ts 形如 'Dec 08 07:59PM EST'，用于反推 bar 日期
_US_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}


def _us_bar_date(ts):
    """从美股行情时间戳取日期；解析失败返回 None（不写合成K线）。"""
    m = re.match(r"\s*([A-Za-z]{3})\.?\s+(\d{1,2})", str(ts or ""))
    mon = _US_MONTHS.get(m.group(1).lower()) if m else None
    if not mon:
        return None
    try:
        return datetime.date(datetime.date.today().year, mon,
                             int(m.group(2))).isoformat()
    except ValueError:
        return None


def upsert_today(conn, symbol, q, kind="cn"):
    """用实时行情更新/写入今日 bar。

    美股按行情时间戳的日期入库（本地已是次日时 date.today() 会写错日）；
    无法解析日期则跳过本轮，不伪造。A股周末休市同样跳过。
    """
    if kind == "us":
        bar_date = _us_bar_date(q.get("ts"))
        if not bar_date:
            return False
    else:
        today = datetime.date.today()
        if today.weekday() >= 5:
            return False
        bar_date = today.isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO stock_daily "
        "(symbol,date,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)",
        (symbol, bar_date, q["open"], q["high"], q["low"], q["price"],
         q["volume"]))
    return True


def save_latest(conn, st, q, ind):
    price, prev = q["price"], q["prev_close"]
    chg = price - prev
    chg_pct = q.get("change_pct")
    if chg_pct is None:
        chg_pct = chg / prev * 100 if prev else 0.0
    conn.execute(
        "INSERT OR REPLACE INTO stock_latest "
        "(symbol,name,market,price,prev_close,change,change_pct,ma5,ma20,rsi,"
        "macd,macd_signal,macd_hist,ma_state,macd_state,signal,bars,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (st["symbol"], q.get("name") or st["name"], st["market"], price, prev,
         chg, chg_pct, ind["ma5"], ind["ma20"], ind["rsi"],
         ind["macd"], ind["macd_signal"], ind["macd_hist"],
         ind["ma_state"], ind["macd_state"], ind["signal"], ind["bars"],
         timeutil.now_local()))


# ---------- 主流程 ----------

def run_cycle(db_path=DB_PATH):
    conn = get_conn(db_path)
    try:
        quotes = {}
        try:
            quotes = fetch_realtime([s["sina"] for s in STOCKS])
        except Exception as e:
            log.warning("实时行情获取失败: %s", e)

        for st in STOCKS:
            symbol, sina, kind = st["symbol"], st["sina"], st["kind"]
            try:
                have = conn.execute("SELECT COUNT(*) FROM stock_daily WHERE symbol=?",
                                    (symbol,)).fetchone()[0]
                if have < MIN_BARS:
                    df = (fetch_daily_us(symbol) if kind == "us"
                          else fetch_daily_cn(sina))
                    n = upsert_bars(conn, symbol, df)
                    log.info("%s 历史K线 %d 根已入库", symbol, n)
                q = quotes.get(sina)
                if q:
                    upsert_today(conn, symbol, q, kind)
                closes = [r[0] for r in conn.execute(
                    "SELECT close FROM stock_daily WHERE symbol=? ORDER BY date",
                    (symbol,))]
                ind = calc_indicators(closes)
                if q is None:
                    # 无实时行情（休市/接口受限）：用最近一根 bar 与其前收作为报价
                    last = conn.execute(
                        "SELECT prev_close FROM stock_latest WHERE symbol=?",
                        (symbol,)).fetchone()
                    prev_close = (last[0] if last and last[0]
                                  else (closes[-2] if len(closes) > 1 else closes[-1]))
                    q = {"name": st["name"], "price": closes[-1],
                         "prev_close": prev_close, "open": closes[-1],
                         "high": closes[-1], "low": closes[-1],
                         "volume": 0.0, "ts": ""}
                save_latest(conn, st, q, ind)
                log.info("%s %s: 价 %.2f (%+.2f%%) MA5=%.2f RSI=%s %s",
                         symbol, st["name"], q["price"],
                         (q["price"] - q["prev_close"]) / q["prev_close"] * 100
                         if q["prev_close"] else 0.0,
                         ind["ma5"] or 0.0,
                         round(ind["rsi"], 1) if ind["rsi"] is not None else "—",
                         ind["signal"])
            except Exception as e:
                log.warning("%s 处理失败: %s", symbol, e)
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM stock_latest").fetchone()[0]
    finally:
        conn.close()


def get_history(symbol, bars=250, db_path=DB_PATH):
    """读某标的近期日线收盘序列 [(date, close), ...]，时间升序。"""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT date, close FROM stock_daily WHERE symbol=? "
            "ORDER BY date DESC LIMIT ?", (symbol, bars)).fetchall()
        rows.reverse()
        return rows
    finally:
        conn.close()


def get_snapshot():
    """供 WebUI 读取：每只标的的最新价、均线状态与技术信号（字典列表）。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute("SELECT * FROM stock_latest ORDER BY market, symbol")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def main():
    log.info("stock_engine 启动，%d 只标的，每 %s 秒一轮", len(STOCKS), INTERVAL)
    while True:
        try:
            run_cycle()
        except Exception as e:
            log.error("本轮异常（继续）: %s", e)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
