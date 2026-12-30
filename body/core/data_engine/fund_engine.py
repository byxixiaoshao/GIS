#!/usr/bin/env python3
"""基金数据引擎：场内 ETF（实时）+ 场外基金（每日净值）→ SQLite fund_data。

数据源（本 IP 实测可达）：
  ETF 实时   https://hq.sinajs.cn/list=sh510300,...        （与股票同接口，需 Referer）
  场外净值   https://api.fund.eastmoney.com/f10/lsjz?fundCode=...（DWJZ 单位净值 / JZZZL 日增长）
  盘中估算   https://fundgz.1234567.com.cn/js/<code>.js      （best-effort，本 IP 不可达则置空）

策略：AkShare 1.20 的基金接口走东财 push2（本 IP 限流）且 *_sina 依赖 py_mini_racer
（本容器原生库报错），故直连同一上游；高频请求限流由 _retry 重试兜底，失败仅记日志。
"""
import datetime
import json
import logging
import os
import re
import sqlite3
import time

from curl_cffi import requests as creq

from body.external.webui import alerts
from body.external.webui import server_config
from body.utils import apiconfig
from body.utils import timeutil
from body._shared.logger import get_logger

# 代码位于工作区根下一级子目录，data/logs/api.yml/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DB_PATH = os.path.join(ROOT, "data", "fund.db")

INTERVAL = 300


def _interval():
    """当前轮询间隔（秒）：改 config.yml 即生效，无需重启。"""
    return server_config.get("fund_engine.interval_sec", INTERVAL)
TIMEOUT = 20
RETRIES = 3
RETRY_DELAY = 2.0

# ETF 实时复用新浪接口（同股票）；场外净值/估算走东财，均集中在 api.yml。
SINA_REALTIME_URL = str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list=")).rstrip("=") + "="
HEADERS = {"Referer": apiconfig.get("sina", "referer", "https://finance.sina.com.cn/")}
EM_NAV_URL = str(apiconfig.get("eastmoney", "nav_url", "https://api.fund.eastmoney.com/f10/lsjz")).rstrip("/")
EM_NAV_REFERER = apiconfig.get("eastmoney", "nav_referer", "https://fundf10.eastmoney.com/")
EM_EST_URL = str(apiconfig.get("eastmoney", "fund_gz_url", "https://fundgz.1234567.com.cn/js")).rstrip("/")
EM_EST_REFERER = apiconfig.get("eastmoney", "fund_home_url", "https://fund.eastmoney.com/")

ETFS = [
    # 宽基
    {"code": "sh510300", "name": "沪深300ETF"},
    {"code": "sh510050", "name": "上证50ETF"},
    {"code": "sh588000", "name": "科创50ETF"},
    {"code": "sh563300", "name": "中证500ETF"},
    {"code": "sz159915", "name": "创业板ETF"},
    # 跨境 / 美股
    {"code": "sh513100", "name": "纳指ETF"},
    {"code": "sh513500", "name": "标普500ETF"},
    {"code": "sh513050", "name": "中概互联网ETF"},
    # 商品
    {"code": "sh518880", "name": "黄金ETF"},
    {"code": "sh518800", "name": "黄金基金ETF"},
    # 行业主题
    {"code": "sh512880", "name": "证券ETF"},
    {"code": "sh512800", "name": "银行ETF"},
    {"code": "sh512010", "name": "医药ETF"},
    {"code": "sh512690", "name": "酒ETF"},
    {"code": "sh515030", "name": "新能源车ETF"},
    {"code": "sh515790", "name": "光伏ETF"},
    {"code": "sh516160", "name": "新能源ETF"},
    {"code": "sh512480", "name": "半导体ETF"},
    {"code": "sh515000", "name": "科技ETF"},
    {"code": "sh512200", "name": "房地产ETF"},
    {"code": "sh510880", "name": "红利ETF"},
]
OFFSITE = [
    # 主动权益
    {"code": "000001", "name": "华夏成长混合"},
    {"code": "110011", "name": "易方达优质精选"},
    {"code": "005827", "name": "易方达蓝筹精选"},
    {"code": "161725", "name": "招商中证白酒"},
    {"code": "163402", "name": "兴全趋势投资"},
    {"code": "260108", "name": "景顺长城新兴成长"},
    {"code": "005911", "name": "广发双擎升级"},
    {"code": "000961", "name": "天弘中证食品饮料"},
    # 指数 / 行业
    {"code": "110020", "name": "易方达沪深300"},
    {"code": "001594", "name": "天弘中证银行"},
    {"code": "001838", "name": "国联安中证半导体"},
    {"code": "001102", "name": "华安新丝路主题"},
    # 债券 / 稳健
    {"code": "270002", "name": "广发稳健增长"},
    {"code": "519066", "name": "汇添富蓝筹稳健"},
]

log = get_logger("fund_engine")


# ---------- 通用：带重试的请求 ----------

def _retry(name, fn, tries=RETRIES, delay=RETRY_DELAY):
    """简单重试：限流/网络异常时打印日志并退避，最终失败返回 None。"""
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:
            log.warning("%s 第 %d/%d 次失败: %s", name, attempt, tries, e)
            if attempt < tries:
                time.sleep(delay * attempt)
    log.error("%s 重试 %d 次后仍失败，本轮跳过", name, tries)
    return None


def _get(url, ref=HEADERS["Referer"]):
    """GET 文本（新浪/东财，带 Referer 防 403）；非 200 抛 RuntimeError，由 _retry 兜底。"""
    r = creq.get(url, headers={"Referer": ref}, impersonate="chrome",
                 timeout=TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError("HTTP %d: %s" % (r.status_code, r.text[:80]))
    return r.text


# ---------- 场内 ETF（实时） ----------

def fetch_etf_quotes(codes):
    """返回 {code: {name,price,prev_close,open,high,low,volume,amount,change_pct}}。"""
    text = _get(SINA_REALTIME_URL + ",".join(codes))
    out = {}
    for line in text.split(";"):
        m = re.search(r'hq_str_(\w+)="([^"]*)"', line)
        if not m:
            continue
        code, payload = m.group(1), m.group(2)
        if not payload:
            continue
        f = [x.strip() for x in payload.split(",")]
        # 0名称 1今开 2昨收 3现价 4最高 5最低 8成交量(股) 9成交额(元)
        price = float(f[3])
        prev = float(f[2])
        out[code] = {"name": f[0], "price": price, "prev_close": prev,
                     "open": float(f[1]), "high": float(f[4]), "low": float(f[5]),
                     "volume": float(f[8]), "amount": float(f[9]),
                     "change_pct": (price - prev) / prev * 100 if prev else 0.0}
    return out


# ---------- 场外基金（每日净值 + 盘中估算） ----------

def fetch_fund_nav(code):
    """东财 f10/lsjz：返回 {nav, change_pct, nav_date}。"""
    url = (EM_NAV_URL + "?callback=jQuery"
           "&fundCode=%s&pageIndex=1&pageSize=1" % code)
    text = _get(url, ref=EM_NAV_REFERER)
    m = re.search(r'\{.*\}', text, re.S)
    d = json.loads(m.group(0))
    item = d["Data"]["LSJZList"][0]
    jz = item.get("JZZZL")
    return {"nav": float(item["DWJZ"]),
            # 净值日涨跌缺失（新发基金/QDII 停更常见）时诚实置 None，勿伪造 0
            "change_pct": float(jz) if jz not in (None, "") else None,
            "nav_date": item["FSRQ"]}


def fetch_fund_estimate(code):
    """盘中估算（best-effort）：fundgz；本 IP 不可达时返回 None。"""
    try:
        text = _get(EM_EST_URL + "/%s.js" % code,
                    ref=EM_EST_REFERER)
        m = re.search(r'\{.*\}', text, re.S)
        d = json.loads(m.group(0))
        if d.get("gsz") is None:
            return None
        return {"estimate": float(d["gsz"]), "est_change_pct": float(d["gszzl"]),
                "est_time": d.get("gztime")}
    except Exception as e:
        log.debug("%s 盘中估算不可达: %s", code, e)
        return None


def fetch_nav_history(code, size=250):
    """东财 f10/lsjz 历史净值（分页拉取，返回 [(date, nav), ...]，时间升序）。
    code 允许带 sh/sz 前缀；接口每页最多返 20 行，需循环 pageIndex。
    size 为期望的最近交易日条数（约 250≈一年）。"""
    code = code[2:] if code[:2].lower() in ("sh", "sz") else code
    per_page = 20
    pages = max(1, (size + per_page - 1) // per_page)
    all_rows = []
    for pi in range(1, pages + 1):
        url = (EM_NAV_URL + "?callback=jQuery"
               "&fundCode=%s&pageIndex=%d&pageSize=%d" % (code, pi, per_page))
        got = 0
        for _ in range(2):
            try:
                text = _get(url, ref=EM_NAV_REFERER)
                if text:
                    m = re.search(r'\{.*\}', text, re.S)
                    if m:
                        d = json.loads(m.group(0))
                        lst = (d.get("Data") or {}).get("LSJZList") or []
                        for it in lst:
                            try:
                                all_rows.append((it["FSRQ"], float(it["DWJZ"])))
                                got += 1
                            except (KeyError, TypeError, ValueError):
                                continue
                        break
            except Exception as e:
                log.debug("lsjz %s p%d 重试: %s", code, pi, e)
            time.sleep(1.0)
        if got == 0:
            break  # 已到尽头或连续失败
        time.sleep(0.4)
    # 去重（同日期保留一次）+ 升序
    uniq = {}
    for d, n in all_rows:
        uniq.setdefault(d, n)
    return sorted(uniq.items(), key=lambda x: x[0])


# ---------- SQLite ----------

def get_conn(db_path=DB_PATH):
    """打开 SQLite（WAL + busy_timeout 30s），建 fund_data/fund_nav 表，
    并幂等迁移历史 updated_at 的 'T' 分隔符为空格口径。"""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("""CREATE TABLE IF NOT EXISTS fund_data (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL,
        name TEXT,
        type TEXT,
        price REAL,
        change_pct REAL,
        volume REAL,
        amount REAL,
        nav_date TEXT,
        estimate REAL,
        est_change_pct REAL,
        updated_at TEXT
    )""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_fund_data_code ON fund_data(code)")
    # 历史行 updated_at 为 ISO 带 'T'，统一替换为空格口径（幂等，best-effort 有限重试，避免锁扩散）
    for _attempt in range(3):
        try:
            conn.execute("UPDATE fund_data SET updated_at=REPLACE(updated_at,'T',' ') "
                         "WHERE updated_at LIKE '____-__-__T%:%'")
            break
        except sqlite3.OperationalError as _e:
            if "locked" not in str(_e).lower() or _attempt == 2:
                log.debug("fund_data updated_at 迁移跳过（best-effort）: %s", _e)
                break
            time.sleep(0.3)
    # 历史净值表（场内 ETF 也用每日净值沉淀，供趋势图）
    conn.execute("""CREATE TABLE IF NOT EXISTS fund_nav (
        code TEXT NOT NULL,
        date TEXT NOT NULL,
        nav REAL NOT NULL,
        PRIMARY KEY (code, date)
    )""")
    return conn


def upsert_nav_history(conn, code, rows):
    """批量写入/更新历史净值（INSERT OR IGNORE，已存在的日期不覆盖）。"""
    conn.executemany(
        "INSERT OR IGNORE INTO fund_nav (code, date, nav) VALUES (?,?,?)",
        [(code, d, n) for d, n in rows])


def get_nav_history(code, db_path=DB_PATH):
    """读某只基金已沉淀的历史净值 [(date, nav), ...]，时间升序。"""
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT date, nav FROM fund_nav WHERE code=? ORDER BY date",
            (code,)).fetchall()
    finally:
        conn.close()


def upsert_fund(conn, rec):
    """写入/更新一只基金记录（INSERT OR REPLACE，主键=code；updated_at 取本地时间）。"""
    conn.execute(
        "INSERT OR REPLACE INTO fund_data "
        "(code,name,type,price,change_pct,volume,amount,nav_date,estimate,"
        "est_change_pct,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (rec["code"], rec["name"], rec["type"], rec["price"], rec["change_pct"],
         rec.get("volume"), rec.get("amount"), rec.get("nav_date"),
         rec.get("estimate"), rec.get("est_change_pct"),
         timeutil.now_local()))


# ---------- 主流程 ----------

def run_cycle(db_path=DB_PATH):
    """一轮采集：场内 ETF 实时行情 + 场外基金净值/估算 → 入库；返回更新条数。"""
    conn = get_conn(db_path)
    try:
        n = 0
        # 场内 ETF 实时
        etf_codes = [e["code"] for e in ETFS]
        quotes = _retry("ETF 实时行情",
                        lambda: fetch_etf_quotes(etf_codes)) or {}
        for e in ETFS:
            q = quotes.get(e["code"])
            if not q:
                log.warning("%s %s 无实时行情（休市或受限）", e["code"], e["name"])
                continue
            upsert_fund(conn, {"code": e["code"], "name": q["name"] or e["name"],
                               "type": "etf", "price": q["price"],
                               "change_pct": q["change_pct"],
                               "volume": q["volume"], "amount": q["amount"]})
            n += 1
            log.info("ETF %s %s: %.3f (%+.2f%%) 量 %.0f手", e["code"],
                     q["name"] or e["name"], q["price"], q["change_pct"],
                     q["volume"] / 100)

        # 场外基金 净值 + 估算
        for f in OFFSITE:
            nav = _retry("%s 净值" % f["code"],
                         lambda c=f["code"]: fetch_fund_nav(c))
            if not nav:
                log.warning("%s %s 净值获取失败", f["code"], f["name"])
                continue
            est = _retry("%s 估算" % f["code"],
                         lambda c=f["code"]: fetch_fund_estimate(c))
            if est is None:
                log.info("%s %s 盘中估算不可达（源受限），仅记录最新净值", f["code"], f["name"])
            else:
                log.info("%s %s 估算 %.4f (%+.2f%%) @ %s", f["code"], f["name"],
                         est["estimate"], est["est_change_pct"], est["est_time"])
            upsert_fund(conn, {"code": f["code"], "name": f["name"],
                               "type": "offsite", "price": nav["nav"],
                               "change_pct": nav["change_pct"],
                               "nav_date": nav["nav_date"],
                               "estimate": est["estimate"] if est else None,
                               "est_change_pct": est["est_change_pct"] if est else None})
            n += 1
            log.info("场外 %s %s: 净值 %.4f (%+.2f%%) @ %s", f["code"], f["name"],
                     nav["nav"], nav["change_pct"], nav["nav_date"])
        conn.commit()
        log.info("本轮完成: 更新 %d 只基金", n)
        return n
    finally:
        conn.close()


def get_snapshot():
    """供 WebUI 读取：全部基金的最新价/净值、涨跌、估算值。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute("SELECT * FROM fund_data ORDER BY type, code")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def main():
    """主循环：每 _interval() 秒跑一轮 run_cycle；单轮异常仅告警不中断。"""
    log.info("fund_engine 启动，%d 只 ETF + %d 只场外基金，每 %s 秒一轮",
             len(ETFS), len(OFFSITE), _interval())
    while True:
        try:
            run_cycle()
        except Exception as e:
            log.error("本轮异常（继续）: %s", e)
            alerts.add_alert("fund_engine",
                           "本轮异常（可能限流/IP 封禁），已跳过继续：" + alerts.hint(e), "warn")
        time.sleep(_interval())


if __name__ == "__main__":
    main()
