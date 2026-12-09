#!/usr/bin/env python3
"""宏观结构化数据层：FRED / VIX / 宏观日历 / 中国宏观 / 中美利率 / 资金流 / 估值 / 贵金属
→ data/tools.db 的 macro_series（时序）与 macro_events（事件日历）。

分层（数据源均已实测可用）：
  ingest_macro_light()  纯 HTTP（FRED fredgraph.csv 无需 key + CBOE VIX + ForexFactory 日历），
                        ~10s，可随后台每轮调用。
  ingest_macro_heavy()  akshare 慢接口（中国宏观/中美债/资金流/估值/贵金属，30-60s），
                        内置 24h 节流（force=True 强制），由 webapp 后台循环安全调用。
  get_macro_series / get_real_rate / get_macro_calendar / get_macro_snapshot
                        供 AI（agent_tree）与 webapp 查询，带参数、限制返回、干净 dict。

原则与 tools_api 一致：AI 不直连 SQLite；单源失败只记录 source_health，不拖垮整轮。
数据口径：macro_series.date 存 'YYYY-MM-DD'（月度序列取当月 1 号）；macro_events
.event_time 存本地 'YYYY-MM-DD HH:MM:SS'（ForexFactory 带 -05:00 时区，经 timeutil 转本地）。
"""
import csv
import datetime
import io
import json
import os
import re
import sqlite3
import time

import timeutil
import source_health
import apiconfig

try:
    import akshare as ak
except ImportError:  # 缺包时仅 HTTP 源可用，不阻塞模块导入
    ak = None

from curl_cffi import requests as creq
import hashlib
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "tools.db")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
HTTP_TIMEOUT = 20
HEAVY_INTERVAL_H = 24  # heavy 入库最小间隔（小时），超期才真正抓取

# FRED 序列（无需 API key）：fred_id -> (series_id, 名称, 单位)
FRED_IDS = {
    "DFII10": ("DFII10", "美国10年期TIPS实际利率", "%"),
    "T10YIE": ("T10YIE", "美国10年期盈亏平衡通胀率", "%"),
    "DGS2": ("DGS2", "美国2年期国债收益率", "%"),
    "DGS10": ("DGS10", "美国10年期国债收益率", "%"),
    "CPIAUCSL": ("CPI_IDX_US", "美国CPI指数(季调)", "index"),
    "PCEPILFE": ("PCE_IDX_US", "美国核心PCE指数(季调)", "index"),
    # 多国 CPI 同比（OECD 口径，FRED 提供，无需 key；境内可达）
    "CPALTT01GBM659N": ("GB_CPI_YOY", "英国CPI同比(FRED)", "%"),
    "CPALTT01DEM659N": ("DE_CPI_YOY", "德国CPI同比(FRED)", "%"),
    "CPALTT01FRM659N": ("FR_CPI_YOY", "法国CPI同比(FRED)", "%"),
}
# 月度指数序列额外计算同比：index series_id -> (yoy series_id, 名称)
FRED_YOY = {
    "CPI_IDX_US": ("CPI_YOY_US", "美国CPI同比"),
    "PCE_IDX_US": ("PCE_YOY_US", "美国核心PCE同比"),
}

# 宏观数据源地址（统一由 api.yml [macro] 管理；留空回落内置默认）
FRED_CSV = apiconfig.get("macro", "fred_csv", "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}")
VIX_CSV = apiconfig.get("macro", "vix_csv", "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv")
FF_CALENDAR = apiconfig.get("macro", "ff_calendar", "https://nfs.faireconomy.media/ff_calendar_thisweek.json")
WSCN_LIVES = apiconfig.get("macro", "wscn_lives", "https://api-one-wscn.awtmt.com/apiv1/content/lives")

# 宏观快照展示的序列（get_macro_snapshot 用）：series_id -> (中文名, 单位, 地区)
SNAPSHOT_IDS = {
    "DFII10": ("美国10Y TIPS实际利率", "%", "US"),
    "T10YIE": ("美国10Y盈亏平衡通胀", "%", "US"),
    "DGS10": ("美国10Y国债收益率", "%", "US"),
    "VIX": ("VIX恐慌指数", "点", "US"),
    "CPI_YOY_US": ("美国CPI同比", "%", "US"),
    "PCE_YOY_US": ("美国核心PCE同比", "%", "US"),
    "GB_CPI_YOY": ("英国CPI同比", "%", "GB"),
    "DE_CPI_YOY": ("德国CPI同比", "%", "DE"),
    "FR_CPI_YOY": ("法国CPI同比", "%", "FR"),
    "CN_CPI_YOY": ("中国CPI同比", "%", "CN"),
    "CN_PPI_YOY": ("中国PPI同比", "%", "CN"),
    "CN_PMI_MFG": ("中国制造业PMI", "点", "CN"),
    "CN_SOCFIN": ("中国社融增量", "亿元/月", "CN"),
    "CN_M2_YOY": ("中国M2同比", "%", "CN"),
    "LPR_1Y": ("LPR 1年期", "%", "CN"),
    "LPR_5Y": ("LPR 5年期以上", "%", "CN"),
    "CN_YLD_10Y": ("中国10Y国债收益率", "%", "CN"),
    "US_YLD_10Y": ("美国10Y国债收益率(东财)", "%", "US"),
    "NORTHBOUND_NETBUY": ("北向成交净买额", "亿元", "CN"),
    "MARGIN_BALANCE": ("两融余额", "亿元", "CN"),
    "PE_HS300": ("沪深300静态PE", "倍", "CN"),
    "PE_HS300_PCT": ("沪深300静态PE分位", "%", "CN"),
    "AU_CNY_G": ("沪金主力(收盘)", "元/克", "CN"),
    "AG_CNY_KG": ("沪银主力(收盘)", "元/千克", "CN"),
    "SI_SPOT_USD": ("伦敦银现", "美元/盎司", "US"),
}


# ---------- 基础设施 ----------

def get_conn(db_path=None):
    """打开 tools.db 并确保 macro_* 表存在（WAL + busy_timeout，与 tools_api 同约定）。
    db_path 默认调用时取模块变量（测试 monkeypatch DB_PATH 才能生效）。"""
    db_path = db_path or DB_PATH
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS macro_series (
        series_id TEXT NOT NULL,
        date TEXT NOT NULL,
        value REAL,
        name TEXT,
        unit TEXT,
        source TEXT,
        updated_at TEXT,
        PRIMARY KEY (series_id, date)
    );
    CREATE TABLE IF NOT EXISTS macro_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_time TEXT,
        currency TEXT,
        impact TEXT,
        title TEXT,
        forecast TEXT,
        previous TEXT,
        source TEXT,
        created_at TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_macro_events_uniq
        ON macro_events(source, event_time, title);
    CREATE INDEX IF NOT EXISTS idx_macro_events_time ON macro_events(event_time);
    """)
    return conn


def _http_get(url, timeout=HTTP_TIMEOUT):
    """curl_cffi 带 UA 拉取；直接 feedparser/裸 urllib 会被 403，必须伪装浏览器指纹。"""
    r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                 timeout=timeout)
    r.raise_for_status()
    return r


def _upsert_series(conn, points, source):
    """批量 upsert 时序点。points: [(series_id, date, value, name, unit), ...]。
    跳过 value 为 None/NaN 的点；分批提交避免长事务。"""
    now = timeutil.now_local()
    rows = [(sid, d, float(v), n, u, source, now)
            for sid, d, v, n, u in points
            if v is not None and v == v and d]
    total = 0
    for i in range(0, len(rows), 500):
        conn.executemany(
            "INSERT INTO macro_series (series_id,date,value,name,unit,source,updated_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(series_id,date) DO UPDATE SET "
            "value=excluded.value, name=excluded.name, unit=excluded.unit, "
            "source=excluded.source, updated_at=excluded.updated_at",
            rows[i:i + 500])
        conn.commit()
        total += len(rows[i:i + 500])
    return total


def _month_to_date(s):
    """'2026年10月' / '2026年10月份' / '202604' → '2026-10-01'（月度序列日期口径）。"""
    s = str(s or "").strip()
    m = re.match(r"(\d{4})年(\d{1,2})月", s)
    if m:
        return "%s-%02d-01" % (m.group(1), int(m.group(2)))
    if re.fullmatch(r"\d{6}", s):
        return "%s-%s-01" % (s[:4], s[4:])
    return None


# ---------- 轻量源（纯 HTTP） ----------

def _parse_fred_csv(text, max_rows):
    """FRED fredgraph.csv → [(date, value|None)]（升序尾部 max_rows 行）。'.' 为缺值。"""
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        d = (row.get("observation_date") or "").strip()
        v = (row.get(next(k for k in row if k != "observation_date"), "") or "").strip()
        if not d or not re.match(r"\d{4}-\d{2}-\d{2}", d):
            continue
        out.append((d, None if v in (".", "") else float(v)))
    return out[-max_rows:]


def ingest_fred(ids=None, max_rows=600):
    """FRED 日度/月度序列入库。月度指数(CPI/PCE)自动算同比写入 *_YOY_US。返回入库点数。"""
    if ids is None:
        ids = list(FRED_IDS)
    conn = get_conn()
    try:
        total = 0
        for fid in ids:
            sid, name, unit = FRED_IDS[fid]
            text = _http_get(FRED_CSV.format(sid=fid)).text
            pts = _parse_fred_csv(text, max_rows)
            total += _upsert_series(conn, [(sid, d, v, name, unit) for d, v in pts],
                                    "FRED:%s" % fid)
            if sid in FRED_YOY:
                yoy_sid, yoy_name = FRED_YOY[sid]
                vals = [v for _, v in pts if v is not None]
                dates = [d for d, v in pts if v is not None]
                # 月度指数同比：与 12 个月前比；不足一年或缺基期则跳过
                yoy = [(dates[i], round((vals[i] / vals[i - 12] - 1) * 100, 3))
                       for i in range(12, len(vals))
                       if vals[i - 12] not in (None, 0)]
                total += _upsert_series(
                    conn, [(yoy_sid, d, v, yoy_name, "%") for d, v in yoy],
                    "FRED:%s" % fid)
        source_health.record("FRED", True)
        return total
    except Exception as e:
        source_health.record("FRED", False, str(e))
        raise


def _parse_vix_csv(text, since_date):
    """CBOE VIX_History.csv（DATE m/d/yyyy）→ [(date, close)]，过滤 since_date 之后。"""
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        raw = (row.get("DATE") or "").strip()
        try:
            d = datetime.datetime.strptime(raw, "%m/%d/%Y").date()
        except ValueError:
            continue
        if d < since_date:
            continue
        close = (row.get("CLOSE") or "").strip()
        out.append((d.isoformat(), float(close) if close else None))
    return out


def ingest_vix(days=180):
    """CBOE VIX 收盘历史（_VIX.json 已 403，走官方 CSV）。近 days 天。返回入库点数。"""
    since = datetime.date.today() - datetime.timedelta(days=days)
    text = _http_get(VIX_CSV).text
    pts = _parse_vix_csv(text, since)
    conn = get_conn()
    try:
        n = _upsert_series(conn, [("VIX", d, v, "VIX恐慌指数", "点") for d, v in pts],
                           "CBOE:VIX")
        source_health.record("CBOE:VIX", True)
        return n
    except Exception as e:
        source_health.record("CBOE:VIX", False, str(e))
        raise


def ingest_macro_calendar(limit=200):
    """ForexFactory 本周宏观日历 → macro_events（带 -05:00 时区，timeutil 转本地）。
    幂等：unique(source, event_time, title) + INSERT OR IGNORE。返回入库条数。"""
    items = _http_get(FF_CALENDAR).json()
    conn = get_conn()
    try:
        rows = []
        for it in items[:limit]:
            ev_t = timeutil.norm_local(it.get("date"))
            title = (it.get("title") or "").strip()
            if not ev_t or not title:
                continue
            rows.append((ev_t, (it.get("country") or "").strip(),
                         (it.get("impact") or "").strip().lower(),
                         title[:120], str(it.get("forecast") or ""),
                         str(it.get("previous") or ""), "ForexFactory"))
        cur = conn.executemany(
            "INSERT OR IGNORE INTO macro_events "
            "(event_time,currency,impact,title,forecast,previous,source,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], timeutil.now_local())
             for r in rows])
        conn.commit()
        n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        source_health.record("ForexFactory", True)
        return n
    except Exception as e:
        source_health.record("ForexFactory", False, str(e))
        raise


# ---------- 重源（akshare，30-60s，24h 节流） ----------

def ingest_cn_macro():
    """中国宏观月度序列：CPI/PPI 同比、PMI、社融、M2/M1、LPR。各接口独立容错。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = get_conn()
    try:
        def _run(key, fn, col_map):
            df = fn()
            pts = []
            # 注意：各月度接口行序不一（cpi/ppi/pmi/m2 最新在前，socfin 最旧在前），
            # 一律全量解析（总量 <300 行），靠 date 主键 upsert 保证口径正确。
            rows = df.iterrows()
            for _, r in rows:
                d = _month_to_date(r.get("月份"))
                if not d:
                    continue
                for col, (sid, name, unit) in col_map.items():
                    v = r.get(col)
                    if v is not None and v == v:
                        pts.append((sid, d, float(v), name, unit))
            out[key] = _upsert_series(conn, pts, "AK:%s" % key)
            source_health.record("AK:%s" % key, True)

        _run("cpi", ak.macro_china_cpi, {"全国-同比增长": ("CN_CPI_YOY", "中国CPI同比", "%")}, )
        _run("ppi", ak.macro_china_ppi, {"当月同比增长": ("CN_PPI_YOY", "中国PPI同比", "%")}, )
        _run("pmi", ak.macro_china_pmi, {"制造业-指数": ("CN_PMI_MFG", "中国制造业PMI", "点"),
                    "非制造业-指数": ("CN_PMI_NONMFG", "中国非制造业PMI", "点")}, )
        _run("socfin", ak.macro_china_social_financing, {"社会融资规模增量": ("CN_SOCFIN", "中国社融增量", "亿元")}, )
        _run("m2", ak.macro_china_money_supply_em, {"货币和准货币(M2)-同比增长": ("CN_M2_YOY", "中国M2同比", "%"),
                    "货币(M1)-同比增长": ("CN_M1_YOY", "中国M1同比", "%")}, )
        # LPR 是日度行（日期列名不同），单独处理
        df = ak.interest_rate_lpr_em()
        pts = []
        for _, r in df.tail(120).iterrows():
            d = r.get("日期")
            d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
            if not d:
                continue
            for col, (sid, name, unit) in {
                    "1年期LPR": ("LPR_1Y", "LPR 1年期", "%"),
                    "5年期以上LPR": ("LPR_5Y", "LPR 5年期以上", "%")}.items():
                v = r.get(col)
                if v is not None and v == v:
                    pts.append((sid, d, float(v), name, unit))
        out["lpr"] = _upsert_series(conn, pts, "AK:lpr")
        source_health.record("AK:lpr", True)
        source_health.record("AK:cn_macro", True)  # 聚合源成功即清除失败记录
        return out
    except Exception as e:
        source_health.record("AK:cn_macro", False, str(e))
        raise


def ingest_bond_yields(tail=400):
    """中美国债收益率 2/5/10/30Y（东财聚合源，9400+ 行历史）。
    同时充当 yfinance 美债限流时的回退真值。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    df = ak.bond_zh_us_yield_em()
    col_map = {}
    tenor_l = {"2年": "2Y", "5年": "5Y", "10年": "10Y", "30年": "30Y"}
    for tenor, letter in tenor_l.items():
        col_map["中国国债收益率%s" % tenor] = (
            "CN_YLD_%s" % letter, "中国国债收益率(%s)" % letter, "%")
        col_map["美国国债收益率%s" % tenor] = (
            "US_YLD_%s" % letter, "美国国债收益率(%s)" % letter, "%")
    conn = get_conn()
    try:
        pts = []
        for _, r in df.tail(tail).iterrows():
            d = r.get("日期")
            d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
            if not d:
                continue
            for col, (sid, name, unit) in col_map.items():
                v = r.get(col)
                if v is not None and v == v:
                    pts.append((sid, d, float(v), name, unit))
        n = _upsert_series(conn, pts, "AK:bond_zh_us_yield_em")
        source_health.record("AK:bond_zh_us_yield_em", True)
        return n
    except Exception as e:
        source_health.record("AK:bond_zh_us_yield_em", False, str(e))
        raise


def ingest_fund_flows():
    """A 股资金流：北向/南向成交净买额（当日快照）+ 两融余额/买入额历史 150 天。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = get_conn()
    try:
        df = ak.stock_hsgt_fund_flow_summary_em()
        pts = []
        if len(df):
            d0 = df.iloc[0].get("交易日")
            d = d0.isoformat() if hasattr(d0, "isoformat") else str(d0 or "")
            for direction, sid, name in (
                    ("北向", "NORTHBOUND_NETBUY", "北向成交净买额"),
                    ("南向", "SOUTHBOUND_NETBUY", "南向成交净买额")):
                vals = [r.get("成交净买额") for _, r in df.iterrows()
                        if r.get("资金方向") == direction
                        and r.get("成交净买额") is not None
                        and r.get("成交净买额") == r.get("成交净买额")]
                if d and vals:
                    pts.append((sid, d, round(sum(vals), 2), name, "亿元"))
        out["hsgt"] = _upsert_series(conn, pts, "AK:hsgt_summary")
        source_health.record("AK:hsgt_summary", True)
    except Exception as e:
        out["hsgt_error"] = str(e)
        source_health.record("AK:hsgt_summary", False, str(e))

    try:
        df = ak.stock_margin_account_info()  # ~3444 行全历史，只取尾部
        pts = []
        for _, r in df.tail(150).iterrows():
            d = r.get("日期")
            d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
            if not d:
                continue
            for col, (sid, name) in {
                    "融资余额": ("MARGIN_BALANCE", "两融余额"),
                    "融资买入额": ("MARGIN_BUY", "融资买入额")}.items():
                v = r.get(col)
                if v is not None and v == v:
                    pts.append((sid, d, round(float(v), 2), name, "亿元"))
        out["margin"] = _upsert_series(conn, pts, "AK:margin_account_info")
        source_health.record("AK:margin_account_info", True)
    except Exception as e:
        out["margin_error"] = str(e)
        source_health.record("AK:margin_account_info", False, str(e))
    return out


# 乐咕乐股指数市盈率（akshare.stock_index_pe_lg 的等价实现）。
# 原实现用 py_mini_racer 跑 JS 算 token=md5(日期)，本容器为 musl libc(aarch64)，
# 加载不了 glibc 编译的 libmini_racer.so（backtrace symbol not found），
# 改为纯 Python：token 即日期 md5 小写，curl_cffi 直连接口，返回结构一致。
_SYMBOL_PE = {
    "上证50": "000016.SH", "沪深300": "000300.SH", "上证380": "000009.SH",
    "创业板50": "399673.SZ", "中证500": "000905.SH", "上证180": "000010.SH",
    "深证红利": "399324.SZ", "深证100": "399330.SZ", "中证1000": "000852.SH",
    "上证红利": "000015.SH", "中证100": "000903.SH", "中证800": "000906.SH",
}
_PE_COLS = ["日期", "指数", "等权静态市盈率", "静态市盈率", "静态市盈率中位数",
            "等权滚动市盈率", "滚动市盈率", "滚动市盈率中位数"]


def _stock_index_pe_lg(symbol="沪深300"):
    """抓乐咕乐股指数市盈率历史。token=md5(日期)（对应原 JS hex 的小写）。
    服务端偶发 504/超时，长退避重试（最多 3 轮：10/20s）。"""
    page = "https://legulegu.com/stockdata/sz50-ttm-lyr"
    api = "https://legulegu.com/api/stockdata/index-basic-pe"
    code = _SYMBOL_PE[symbol]
    token = hashlib.md5(datetime.date.today().isoformat().encode()).hexdigest()
    s = creq.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://legulegu.com/"})
    last = None
    for attempt in range(3):
        try:
            s.get(page, timeout=20)  # 取 cookie/csrf
            r = s.get(api, params={"token": token, "indexCode": code}, timeout=20)
            data = r.json().get("data", [])
            if data:
                df = pd.DataFrame(data)
                df["日期"] = (pd.to_datetime(df["date"], utc=True)
                              .dt.tz_convert("Asia/Shanghai").dt.date)
                df = df.rename(columns={
                    "close": "指数", "lyrPe": "等权静态市盈率", "addLyrPe": "静态市盈率",
                    "middleLyrPe": "静态市盈率中位数", "ttmPe": "等权滚动市盈率",
                    "addTtmPe": "滚动市盈率", "middleTtmPe": "滚动市盈率中位数"})
                return df[_PE_COLS]
            raise RuntimeError("legulegu 接口无数据")
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep((10, 20)[attempt])
    raise RuntimeError("legulegu PE 不可达（重试后仍失败）: %s" % last)


def ingest_valuation(tail=120):
    """指数估值：沪深300/中证500/创业板指 静态+滚动PE（乐咕历史），并计算
    最新静态/滚动 PE 处于全历史分位（%）。"""
    out = {}
    conn = get_conn()
    for symbol, sid in (("沪深300", "HS300"), ("中证500", "ZZ500"),
                        ("创业板50", "GEM50")):
        try:
            df = _stock_index_pe_lg(symbol)
            static_all = [v for v in df.get("静态市盈率", []).tolist()
                          if v is not None and v == v]
            ttm_all = [v for v in df.get("滚动市盈率", []).tolist()
                       if v is not None and v == v]
            pts = []
            for _, r in df.tail(tail).iterrows():
                d = r.get("日期")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                if not d:
                    continue
                for col, name in (("静态市盈率", "静态PE"), ("滚动市盈率", "滚动PE")):
                    v = r.get(col)
                    if v is not None and v == v:
                        pts.append(("PE_%s" % sid if col == "静态市盈率"
                                    else "PE_%s_TTM" % sid,
                                    d, float(v),
                                    "%s%s" % (symbol, name), "倍"))
            # 分位：最新值在全历史中的排序位置（0-100%），当日写一行
            for col, all_vals, sid_p, name_p in (
                    ("静态市盈率", static_all, "PE_%s_PCT" % sid, "%s静态PE分位" % symbol),
                    ("滚动市盈率", ttm_all, "PE_%s_TTM_PCT" % sid, "%s滚动PE分位" % symbol)):
                latest = df.get(col, []).iloc[-1] if len(df) else None
                if latest is None or latest != latest or len(all_vals) < 30:
                    continue
                d = df["日期"].iloc[-1]
                d = d.isoformat() if hasattr(d, "isoformat") else str(d)
                pct = round(sum(1 for v in all_vals if v <= latest) / len(all_vals) * 100, 1)
                pts.append((sid_p, d, pct, name_p, "%"))
            out[sid] = _upsert_series(conn, pts, "AK:stock_index_pe_lg")
            source_health.record("AK:stock_index_pe_lg", True)
        except Exception as e:
            out[sid] = "error: %s" % e
            source_health.record("AK:stock_index_pe_lg", False, str(e))
    return out


def ingest_metals(days=90):
    """贵金属：内盘沪金/沪银主力合约收盘（hf_AU 对新浪为空，必须走
    futures_main_sina）+ 伦敦银现/伦敦金现 hf_ 快照。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = get_conn()
    end = datetime.date.today().strftime("%Y%m%d")
    start = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
    for symbol, sid, name, unit in (
            ("AU0", "AU_CNY_G", "沪金主力收盘", "元/克"),
            ("AG0", "AG_CNY_KG", "沪银主力收盘", "元/千克")):
        try:
            df = ak.futures_main_sina(symbol=symbol, start_date=start, end_date=end)
            pts = []
            for _, r in df.tail(60).iterrows():
                d = r.get("日期")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                v = r.get("收盘价")
                if d and v is not None and v == v:
                    pts.append((sid, d, float(v), name, unit))
            out[symbol] = _upsert_series(conn, pts, "AK:futures_main_sina")
            source_health.record("AK:futures_main_sina", True)
        except Exception as e:
            out[symbol] = "error: %s" % e
            source_health.record("AK:futures_main_sina", False, str(e))

    # 伦敦银/金现：新浪 hf_ 快照（"最新,,买,卖,高,低,时间,昨结算,..."）
    try:
        r = creq.get("https://hq.sinajs.cn/list=hf_SI,hf_GC",
                     headers={"User-Agent": UA,
                              "Referer": "https://finance.sina.com.cn/"},
                     impersonate="chrome", timeout=HTTP_TIMEOUT)
        today = datetime.date.today().isoformat()
        pts = []
        for line in r.text.splitlines():
            m = re.search(r'hq_str_(hf_\w+)="([^"]*)"', line)
            if not m:
                continue
            f = m.group(2).split(",")
            if len(f) < 8 or not f[0]:
                continue
            v = float(f[0])
            sid, name, unit = (
                ("SI_SPOT_USD", "伦敦银现", "美元/盎司") if m.group(1) == "hf_SI"
                else ("GC_SPOT_USD", "伦敦金现", "美元/盎司"))
            pts.append((sid, today, v, name, unit))
        out["spot"] = _upsert_series(conn, pts, "SINA:hf_spot")
        source_health.record("SINA:hf_spot", True)
    except Exception as e:
        out["spot_error"] = str(e)
        source_health.record("SINA:hf_spot", False, str(e))
    return out


# ---------- 组合入口 ----------

def ingest_macro_light():
    """轻量宏观入库（FRED + VIX + 日历，纯 HTTP）。每项独立容错，返回汇总。"""
    out = {}
    for key, fn in (("fred", ingest_fred), ("vix", ingest_vix),
                    ("calendar", ingest_macro_calendar)):
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = "error: %s" % e
    return out


def ingest_macro_heavy(force=False):
    """重宏观数据入库（akshare，30-60s）。默认 24h 节流：距上次成功不足
    HEAVY_INTERVAL_H 则跳过；force=True（如启动全量）强制执行。"""
    conn = get_conn()
    try:
        # source_health.updated_at 是 unix 时间戳（REAL），非字符串
        row = conn.execute(
            "SELECT updated_at FROM source_health WHERE source='macro_heavy' "
            "AND status='ok'").fetchone()
        if row and not force:
            last_ts = float(row["updated_at"])
            if time.time() - last_ts < HEAVY_INTERVAL_H * 3600:
                return {"skipped": True,
                        "last": time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(last_ts))}
    except Exception:
        pass  # 节流检查失败不阻塞抓取
    out = {}
    for key, fn in (("cn_macro", ingest_cn_macro), ("bond", ingest_bond_yields),
                    ("flows", ingest_fund_flows), ("valuation", ingest_valuation),
                    ("metals", ingest_metals)):
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = "error: %s" % e
    source_health.record("macro_heavy", True)
    return out


# ---------- 查询（供 AI / webapp） ----------

def _fresh(date_str, days):
    """date 是否在近 days 天内（date 形如 'YYYY-MM-DD' 或完整时间串）。"""
    try:
        d = datetime.datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        return d >= datetime.date.today() - datetime.timedelta(days=days)
    except ValueError:
        return False


def get_macro_series(series_id, days=90, limit=400):
    """单序列最近 days 天（升序，最多 limit 条）。返回 {name, unit, source, points}。"""
    cutoff = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, value, name, unit, source FROM macro_series "
        "WHERE series_id=? AND date>=? ORDER BY date LIMIT ?",
        (series_id, cutoff, limit)).fetchall()
    if not rows:
        return {"series_id": series_id, "points": [], "error": "无数据"}
    r0 = rows[-1]
    return {"series_id": series_id, "name": r0["name"], "unit": r0["unit"],
            "source": r0["source"],
            "points": [[r["date"], r["value"]] for r in rows]}


def get_real_rate(max_age_days=10):
    """实际利率（黄金定价锚）：优先 DFII10（TIPS 直接给出，近 max_age_days 天内
    视为有效）；否则名义 10Y（DGS10，缺失回退东财 US_YLD_10Y）减 T10YIE 推算。
    缺真值返回 real_rate=None 并写明缺什么，绝不估算（fail-closed）。"""
    conn = get_conn()

    def last(sid):
        r = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "AND value IS NOT NULL ORDER BY date DESC LIMIT 1", (sid,)).fetchone()
        return (r["date"], r["value"]) if r else (None, None)

    d_ii, v_ii = last("DFII10")
    if v_ii is not None and _fresh(d_ii, max_age_days):
        return {"real_rate": v_ii, "method": "DFII10(TIPS直接)", "date": d_ii,
                "nominal": None, "breakeven": None}
    _, v_n = last("DGS10")
    if v_n is None:
        _, v_n = last("US_YLD_10Y")
    d_b, v_b = last("T10YIE")
    if v_n is not None and v_b is not None:
        return {"real_rate": round(v_n - v_b, 3), "method": "名义10Y−盈亏平衡通胀",
                "date": d_b, "nominal": v_n, "breakeven": v_b}
    missing = []
    if v_n is None:
        missing.append("名义利率10Y")
    if v_b is None:
        missing.append("盈亏平衡通胀T10YIE")
    return {"real_rate": None, "reason": "缺 %s（不估算）" % "、".join(missing),
            "nominal": v_n, "breakeven": v_b}


def get_macro_calendar(days=7, impact=None, limit=100):
    """未来 days 天（含昨日）宏观事件，按时间升序，最多 limit 条。
    impact='high' 只看高影响；None 不过滤。"""
    conn = get_conn()
    now = timeutil.now_local()
    start = (datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
             - datetime.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    end = (datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
           + datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    sql = ("SELECT event_time, currency, impact, title, forecast, previous "
           "FROM macro_events WHERE event_time BETWEEN ? AND ?")
    args = [start, end]
    if impact:
        sql += " AND impact=?"
        args.append(impact)
    args.append(limit)
    rows = conn.execute(sql + " ORDER BY event_time LIMIT ?", args).fetchall()
    return {"events": [{"time": r["event_time"], "currency": r["currency"],
                        "impact": r["impact"], "title": r["title"],
                        "forecast": r["forecast"], "previous": r["previous"]}
                       for r in rows]}


def get_macro_snapshot(series_points=6):
    """宏观仪表盘（干净 dict）：各关键序列最新值+前值变化、实际利率、近 7 日事件。
    每序列限取 series_points 个点（最新在前），单条 SQL/序列，符合限返回约定。"""
    conn = get_conn()
    series = {}
    for sid, (name, unit, region) in SNAPSHOT_IDS.items():
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT ?", (sid, series_points)).fetchall()
        if not rows:
            continue
        latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
        entry = {"name": name, "unit": unit, "region": region,
                 "latest": latest["value"], "date": latest["date"]}
        if prev is not None:
            entry["prev"] = prev["value"]
            if latest["value"] is not None and prev["value"] is not None:
                entry["delta"] = round(latest["value"] - prev["value"], 3)
        series[sid] = entry
    return {"series": series, "real_rate": get_real_rate(),
            "calendar_next": get_macro_calendar(days=7, limit=12),
            "updated_at": timeutil.now_local()}


# ---------- news_engine 用的华尔街见闻快讯 ----------

def wscn_items(limit=40):
    """华尔街见闻 全球直播（JSON，非 RSS）。title 优先，缺则取 content_text 首句。"""
    r = _http_get(WSCN_LIVES + "?channel=global-channel&limit=%d" % max(20, limit))
    items = []
    for it in r.json().get("data", {}).get("items") or []:
        raw_title = (it.get("title") or "").strip()
        if not raw_title:
            body = re.sub(r"\s+", " ", (it.get("content_text") or "")).strip()
            raw_title = re.split(r"。|\n", body)[0] if body else ""
        raw_title = raw_title[:80]
        if not raw_title:
            continue
        ts = it.get("display_time")
        try:
            published = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
        except (TypeError, ValueError):
            published = ""
        items.append({"title": raw_title,
                      "url": (it.get("uri") or it.get("url") or "").strip(),
                      "source": "华尔街见闻", "published": published})
        if len(items) >= limit:
            break
    return items


if __name__ == "__main__":
    print(json.dumps(ingest_macro_light(), ensure_ascii=False, indent=2))
    print(json.dumps(ingest_macro_heavy(force=True), ensure_ascii=False, indent=2))
    snap = get_macro_snapshot()
    print("快照序列数:", len(snap["series"]),
          "实际利率:", snap["real_rate"].get("real_rate"))
