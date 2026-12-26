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

from body.utils import timeutil
from body.external.webui import source_health
from body.utils import apiconfig

try:
    import akshare as ak
except ImportError:  # 缺包时仅 HTTP 源可用，不阻塞模块导入
    ak = None

from curl_cffi import requests as creq
import hashlib
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DB_PATH = os.path.join(ROOT, "data", "macro.db")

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
    # 核心 CPI 指数（FRED CPILFESL；spec 原写 CPILNS 为不存在序列(404)，实测纠正）
    "CPILFESL": ("CORE_CPI_IDX_US", "美国核心CPI指数(季调)", "index"),
    "PCEPILFE": ("PCE_IDX_US", "美国核心PCE指数(季调)", "index"),
    # 多国 CPI 同比（OECD 口径，FRED 提供，无需 key；境内可达）
    "CPALTT01GBM659N": ("GB_CPI_YOY", "英国CPI同比(FRED)", "%"),
    "CPALTT01DEM659N": ("DE_CPI_YOY", "德国CPI同比(FRED)", "%"),
    "CPALTT01FRM659N": ("FR_CPI_YOY", "法国CPI同比(FRED)", "%"),
    # 就业：美联储反应函数的直接输入，ICSA 周频是最快的领先指标
    "UNRATE": ("US_UNRATE", "美国失业率", "%"),
    "U6RATE": ("US_U6RATE", "美国U6广义失业率", "%"),
    "PAYEMS": ("US_PAYEMS", "美国非农就业", "千人"),
    "ICSA": ("US_ICSA", "美国初请失业金", "人"),
    "CCSA": ("US_CCSA", "美国持续申请失业金", "人"),
    "JTSJOL": ("US_JTSJOL", "美国职位空缺", "千人"),
    "CIVPART": ("US_CIVPART", "美国劳动参与率", "%"),
    "AHETPI": ("US_AHETPI", "美国非农平均时薪", "美元/小时"),
    # 国际就业（OECD 口径，FRED 实测可达）：主要经济体失业率 + 日本就业规模
    "LRHUTTTTDEM156S": ("DE_UNRATE", "德国失业率", "%"),
    "LRHUTTTTFRM156S": ("FR_UNRATE", "法国失业率", "%"),
    "LRHUTTTTJPM156S": ("JP_UNRATE", "日本失业率", "%"),
    "LRHUTTTTGBM156S": ("GB_UNRATE", "英国失业率", "%"),
    "LRHUTTTTKRM156S": ("KR_UNRATE", "韩国失业率", "%"),
    "LFACTTTTJPM647S": ("JP_EMPLOY", "日本就业人数", "人"),
    # 长周期宏观（宏观周期研究室，2026-12-10 增）：多国实际 GDP + 利率/信贷/M2 代理
    # 康波/基钦/朱格拉/库兹涅茨/达利欧/普林格相位由 cycle_calc 滤波从本组真实序列推导，本处只存原始真值
    "GDPC1": ("US_GDP_REAL", "美国实际GDP", "十亿美元(2017价)"),
    "CLVMNACSCAB1GQEA19": ("EU_GDP_REAL", "欧元区实际GDP", "百万欧元(2015价)"),
    "JPNRGDPEXP": ("JP_GDP_REAL", "日本实际GDP", "百万日元(2017价)"),
    # OECD MEI 单国季度实际GDP（本币水平 volume，非同比%/非 index；
    # OECD 已断供 FRED，全部停在 2023Q3 → 仅历史相位，当前相位不可算；
    # 各国后缀不一（189S/652S 为同族不同 vintage，非水平 vs 增长），只发其中一个）
    "NAEXKP01FRQ189S": ("FR_GDP_REAL", "法国实际GDP", "本币(不变价)"),
    "NAEXKP01KRQ189S": ("KR_GDP_REAL", "韩国实际GDP", "本币(不变价)"),
    "NAEXKP01CAQ189S": ("CA_GDP_REAL", "加拿大实际GDP", "本币(不变价)"),
    "NAEXKP01INQ652S": ("IN_GDP_REAL", "印度实际GDP", "本币(不变价)"),
    "NAEXKP01ITQ189S": ("IT_GDP_REAL", "意大利实际GDP", "本币(不变价)"),
    "NAEXKP01ESQ652S": ("ES_GDP_REAL", "西班牙实际GDP", "本币(不变价)"),
    "NAEXKP01NLQ189S": ("NL_GDP_REAL", "荷兰实际GDP", "本币(不变价)"),
    "NAEXKP01SEQ652S": ("SE_GDP_REAL", "瑞典实际GDP", "本币(不变价)"),
    "NAEXKP01BRQ652S": ("BR_GDP_REAL", "巴西实际GDP", "本币(不变价)"),
    "NAEXKP01MXQ189S": ("MX_GDP_REAL", "墨西哥实际GDP", "本币(不变价)"),
    "NAEXKP01IDQ652S": ("ID_GDP_REAL", "印尼实际GDP", "本币(不变价)"),
    "DFF": ("US_FFR", "美国联邦基金有效利率", "%"),
    "M2SL": ("US_M2", "美国M2货币供应", "十亿美元"),
    "BUSLOANS": ("US_BUS_LOANS", "美国工商业贷款(H.8)", "十亿美元"),
    "TOTLL": ("US_TOTAL_CREDIT", "美国总信贷", "百万美元"),
    # 欧元区 HICP 指数（未季调，1996 起；FRED 欧元区 CPI 同比 OECD 已 404，用指数算同比）
    "CP0000EZ19M086NEST": ("EZ_HICP_IDX", "欧元区HICP指数(未季调)", "index"),
}
# 月度指数序列额外计算同比：index series_id -> (yoy series_id, 名称)
FRED_YOY = {
    "CPI_IDX_US": ("CPI_YOY_US", "美国CPI同比"),
    "CORE_CPI_IDX_US": ("CORE_CPI_YOY_US", "美国核心CPI同比"),
    "PCE_IDX_US": ("PCE_YOY_US", "美国核心PCE同比"),
    "EZ_HICP_IDX": ("CPI_YOY_EZ", "欧元区HICP同比"),
}

# 宏观数据源地址（统一由 api.yml [macro] 管理；留空回落内置默认）
FRED_CSV = apiconfig.get("macro", "fred_csv", "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}")
VIX_CSV = apiconfig.get("macro", "vix_csv", "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv")
FF_CALENDAR = apiconfig.get("macro", "ff_calendar", "https://nfs.faireconomy.media/ff_calendar_thisweek.json")
WSCN_LIVES = apiconfig.get("macro", "wscn_lives", "https://api-one-wscn.awtmt.com/apiv1/content/lives")
# Eurostat 欧元区月度失业率（EA21 季调、占经济活动人口 %）；FRED 的 OECD 欧元区序列已停更，改此官方源
EUROSTAT_UNE = apiconfig.get("macro", "eurostat_url", "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/une_rt_m")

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
    "XAU_SPOT_USD": ("伦敦金现", "美元/盎司", "US"),
    "XAG_SPOT_USD": ("伦敦银现", "美元/盎司", "US"),
    "GLD_HOLDING_T": ("SPDR黄金ETF持仓", "吨", "US"),
    "SGE_AU_BENCH": ("上海金基准价", "元/克", "CN"),
}

# 就业分组（get_macro_snapshot / get_employment_snapshot 用）：series_id -> (中文名, 单位, 地区)
# 顺序即展示顺序；地区码 US/CN/DE/FR/EU/JP/GB/KR/AU/CA/HK 对应就业面板的国家切换。
EMPLOYMENT_IDS = {
    "US_UNRATE": ("美国失业率", "%", "US"),
    "US_U6RATE": ("美国U6广义失业率", "%", "US"),
    "US_PAYEMS": ("美国非农就业", "千人", "US"),
    "US_ICSA": ("美国初请失业金", "人", "US"),
    "US_CCSA": ("美国持续申请失业金", "人", "US"),
    "US_JTSJOL": ("美国职位空缺", "千人", "US"),
    "US_CIVPART": ("美国劳动参与率", "%", "US"),
    "US_AHETPI": ("美国非农平均时薪", "美元/小时", "US"),
    "CN_UNEMP": ("中国城镇调查失业率", "%", "CN"),
    "CN_UNEMP_2559": ("中国25-59岁失业率", "%", "CN"),
    "CN_UNEMP_LOCAL": ("中国本地户籍失业率", "%", "CN"),
    "CN_UNEMP_NONLOCAL": ("中国外来户籍失业率", "%", "CN"),
    # 国际主要经济体（2026-12 拓展）：德/法/欧/日/英/韩/澳/加/港
    "DE_UNRATE": ("德国失业率", "%", "DE"),
    "FR_UNRATE": ("法国失业率", "%", "FR"),
    "EU_UNRATE": ("欧元区失业率", "%", "EU"),
    "JP_UNRATE": ("日本失业率", "%", "JP"),
    "JP_EMPLOY": ("日本就业人数", "人", "JP"),
    "GB_UNRATE": ("英国失业率", "%", "GB"),
    "KR_UNRATE": ("韩国失业率", "%", "KR"),
    "AU_UNRATE": ("澳大利亚失业率", "%", "AU"),
    "CA_UNRATE": ("加拿大失业率", "%", "CA"),
    "HK_UNRATE": ("香港失业率", "%", "HK"),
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


def _http_get(url, timeout=HTTP_TIMEOUT, retries=2):
    """curl_cffi 带 UA 拉取；直接 feedparser/裸 urllib 会被 403，必须伪装浏览器指纹。

    对瞬时连接失败（curl error 7 连接被 RST / 超时，FRED 等慢源出口时通时断）重试
    retries 次（指数退避 2s/4s）；HTTP 4xx/5xx（raise_for_status）不重试——那是确定性失败。
    """
    import time as _t
    last = None
    for attempt in range(retries + 1):
        try:
            r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                         timeout=timeout)
            r.raise_for_status()
            return r
        except Exception as e:
            # 仅对连接类瞬时错误重试；raise_for_status 的 HTTPStatusError 属确定性失败，直接抛
            msg = str(e).lower()
            transient = ("failed to connect" in msg or "connection" in msg
                         or "timed out" in msg or "timeout" in msg
                         or "curl: (7)" in msg or "curl: (28)" in msg)
            if not transient or attempt >= retries:
                raise
            last = e
            _t.sleep(2 * (attempt + 1))
    raise last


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
            """拉取月度宏观序列（cpi/ppi/pmi/m2/socfin），全量解析 + date 主键 upsert + 健康登记。"""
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


# 季度末日期后缀（宏观周期研究室多国 GDP 指数重建用）
_QUARTER_END = {1: "-03-31", 2: "-06-30", 3: "-09-30", 4: "-12-31"}


def _cn_quarter_num(s):
    """'2026年第1-3季度'→3，'2026年第1季度'→1（取累计到的最后一个季度序号）。"""
    m = re.search(r"第(\d+)(?:-(\d+))?季度", str(s or ""))
    return int(m.group(2) or m.group(1)) if m else None


def _ak_quarter_to_date(s):
    """'2008第1季度'/'2026第3季度' → 季度末日期 'YYYY-MM-DD'。"""
    m = re.match(r"(\d{4})第([1-4])季度", str(s or "").strip())
    return "%s%s" % (m.group(1), _QUARTER_END[int(m.group(2))]) if m else None


def _rebuild_index_from_yoy(yoy):
    """季度同比%序列 → 链式重建指数（前4季基期=100）。
    同比已消季节，重建指数无季节；指数整体缩放不影响带通相位（FFT 去均值）。
    链式确定性计算，非估算；基期缺口传播为 None。"""
    n = len(yoy)
    idx = [None] * n
    for i in range(min(4, n)):
        idx[i] = 100.0
    for i in range(4, n):
        if yoy[i] is not None and idx[i - 4] is not None:
            idx[i] = idx[i - 4] * (1.0 + yoy[i] / 100.0)
    return idx


def _rebuild_index_from_qoq(qoq):
    """季度环比%序列 → 链式重建指数（首季=100）。季调环比无季节。"""
    idx = [None] * len(qoq)
    if idx:
        idx[0] = 100.0
    for i in range(1, len(qoq)):
        if qoq[i] is not None and idx[i - 1] is not None:
            idx[i] = idx[i - 1] * (1.0 + qoq[i] / 100.0)
    return idx


def ingest_cn_gdp_eastmoney():
    """中国季度GDP（东方财富 RPT_ECONOMY_GDP，境内可达、到当前、免 key）。
    累计绝对值差分成单季名义 → 单季同比 → 链式重建季度指数（去年内累计锯齿与季节）。
    供 quant_cycle_phase('cn') 用。名义单季（含价格因素），带通频段外季节自动滤除。
    返回入库点数。"""
    url = (str(apiconfig.get("eastmoney", "datacenter_url",
            "https://datacenter-web.eastmoney.com/api/data/v1/get")) +
           "?reportName=RPT_ECONOMY_GDP&columns=REPORT_DATE,TIME,DOMESTICL_PRODUCT_BASE,SUM_SAME"
           "&pageSize=200&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=1&source=WEB&client=WEB")
    data = _http_get(url).json()
    rows = (data.get("result") or {}).get("data") or []
    cum = []  # [(date, 季度序号, 累计绝对值)]
    for r in rows:
        d = str(r.get("REPORT_DATE") or "")[:10]
        q = _cn_quarter_num(r.get("TIME"))
        v = r.get("DOMESTICL_PRODUCT_BASE")
        if d and q and v is not None and v == v:
            cum.append((d, q, float(v)))
    single = {}  # date -> 单季名义（Q1=累计Q1；Qn=累计Qn-累计Qn-1）
    year_cum = {}  # year -> {季度序号: 累计值}
    for d, q, v in sorted(cum, key=lambda x: x[0]):
        y = d[:4]
        base = year_cum.get(y, {}).get(q - 1, 0.0) if q > 1 else 0.0
        if base is not None:
            single[d] = v - base
        year_cum.setdefault(y, {})[q] = v
    dates = sorted(single)
    vals = [single[d] for d in dates]
    yoy = [None] * len(vals)
    for i in range(4, len(vals)):
        base = vals[i - 4]
        if base not in (0, None):
            yoy[i] = (vals[i] / base - 1.0) * 100.0
    idx = _rebuild_index_from_yoy(yoy)
    pts = [("CN_GDP_REAL", d, v, "中国实际GDP指数(重建)", "index")
           for d, v in zip(dates, idx) if v is not None]
    conn = get_conn()
    try:
        n = _upsert_series(conn, pts, "EM:RPT_ECONOMY_GDP")
        source_health.record("EM:cn_gdp", True)
        return n
    except Exception as e:
        source_health.record("EM:cn_gdp", False, str(e))
        raise


def ingest_ak_gdp():
    """德国/英国季度GDP（akshare 金十，到当前）。
    德国=单季同比% → 同比重建指数；英国=单季环比%(季调) → 环比重建指数。
    均为无季节季度指数 level，供 quant_cycle_phase('de'/'uk') 用。返回 {de, uk} 入库点数。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = get_conn()

    def _run(key, fn, col, sid, name, rebuild):
        """拉取 AkShare GDP 序列 → 重建指数 → upsert + 源健康登记。"""
        df = fn()
        pairs = set()
        for _, r in df.iterrows():
            d = _ak_quarter_to_date(r.get("时间"))
            v = r.get(col)
            if d and v is not None and v == v:
                pairs.add((d, float(v)))
        pairs = sorted(pairs)
        dates = [p[0] for p in pairs]
        vals = [p[1] for p in pairs]
        idx = rebuild(vals)
        pts = [(sid, d, v, name, "index")
               for d, v in zip(dates, idx) if v is not None]
        out[key] = _upsert_series(conn, pts, "AK:%s" % key)
        source_health.record("AK:%s" % key, True)

    _run("de_gdp", ak.macro_germany_gdp, "现值", "DE_GDP_REAL",
         "德国实际GDP指数(重建)", _rebuild_index_from_yoy)
    _run("uk_gdp", ak.macro_uk_gdp_qoq, "现值", "UK_GDP_REAL",
         "英国实际GDP指数(重建)", _rebuild_index_from_qoq)
    source_health.record("AK:ak_gdp", True)
    return out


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
    page = str(apiconfig.get("macro", "legulegu_sz50_url", "https://legulegu.com/stockdata/sz50-ttm-lyr"))
    api = str(apiconfig.get("macro", "legulegu_index_url", "https://legulegu.com/api/stockdata/index-basic-pe"))
    code = _SYMBOL_PE[symbol]
    token = hashlib.md5(datetime.date.today().isoformat().encode()).hexdigest()
    s = creq.Session()
    s.headers.update({"User-Agent": UA, "Referer": str(apiconfig.get("macro", "legulegu_url", "https://legulegu.com/"))})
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


# 国际失业率（akshare，实测可达）：ak函数名 -> (sid, 中文名, 源名)。现值列日期升/降序不定，按日期归一。
_AK_UNEMPLOYMENT_SOURCES = [
    ("macro_australia_unemployment_rate", "AU_UNRATE", "澳大利亚失业率", "AK:unemployment_au"),
    ("macro_canada_unemployment_rate", "CA_UNRATE", "加拿大失业率", "AK:unemployment_ca"),
    ("macro_china_hk_unemployment_rate", "HK_UNRATE", "香港失业率", "AK:unemployment_hk"),
]


def _ingest_ak_unemployment(fn_name, sid, name, source):
    """akshare 失业率接口（时间/前值/现值/发布日期）→ 按日期归一入库；现值 NaN 跳过。"""
    df = getattr(ak, fn_name)()
    conn = get_conn()
    pts = []
    for _, r in df.iterrows():
        d = _month_to_date(r.get("时间"))
        v = r.get("现值")
        if d and v is not None and v == v:
            pts.append((sid, d, float(v), name, "%"))
    n = _upsert_series(conn, pts, source)
    source_health.record(source, True)
    return n


def ingest_eurostat_unemployment():
    """欧元区失业率（Eurostat une_rt_m：EA21 季调、占经济活动人口 %，官方源）。
    value 为稀疏 dict（key=time 位置字符串），经 time 维度 index 反查日期；失败 fail-closed。"""
    r = _http_get(EUROSTAT_UNE + "?geo=EA21&sex=T&age=TOTAL&unit=PC_ACT&s_adj=SA&format=json&lang=EN")
    d = r.json()
    ti = d["dimension"]["time"]["category"]["index"]
    pos2date = {pos: ym for ym, pos in ti.items()}
    pts = []
    for k, v in (d.get("value") or {}).items():
        pos = int(k)
        ym = pos2date.get(pos)
        if ym and v not in (None, "", " "):
            pts.append(("EU_UNRATE", "%s-01" % ym, float(v), "欧元区失业率", "%"))
    conn = get_conn()
    n = _upsert_series(conn, pts, "EUROSTAT:une_rt_m")
    source_health.record("EUROSTAT:une_rt_m", True)
    return n


def ingest_employment():
    """就业采集（重源，随 ingest_macro_heavy 24h 节流）：中国 4 口径 + 澳/加/港。
    中国 item 列取值带尾随空格、破折号不统一，strip + 归一化长破折号后匹配。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    item_map = {
        "全国城镇调查失业率": ("CN_UNEMP", "中国城镇调查失业率"),
        "全国城镇25-59岁劳动力失业率": ("CN_UNEMP_2559", "中国25-59岁失业率"),
        "全国城镇本地户籍劳动力失业率": ("CN_UNEMP_LOCAL", "中国本地户籍失业率"),
        "全国城镇外来户籍劳动力失业率": ("CN_UNEMP_NONLOCAL", "中国外来户籍失业率"),
    }
    df = ak.macro_china_urban_unemployment()
    conn = get_conn()
    try:
        pts = []
        for _, r in df.iterrows():
            item = str(r.get("item") or "").strip().replace("—", "-")
            sid, name = item_map.get(item, (None, None))
            if not sid:
                continue
            d = _month_to_date(r.get("date"))
            v = r.get("value")
            if d and v is not None and v == v:
                pts.append((sid, d, float(v), name, "%"))
        n = _upsert_series(conn, pts, "AK:urban_unemployment")
        source_health.record("AK:urban_unemployment", True)
        for fn_name, sid, name, src in _AK_UNEMPLOYMENT_SOURCES:
            try:
                n += _ingest_ak_unemployment(fn_name, sid, name, src)
            except Exception as e:
                source_health.record(src, False, str(e))
        return n
    except Exception as e:
        source_health.record("AK:urban_unemployment", False, str(e))
        raise


def ingest_metals(days=90):
    """贵金属：内盘沪金/沪银主力合约收盘（hf_AU 对新浪为空，必须走
    futures_main_sina）+ 伦敦金现/伦敦银现 hf_XAU/hf_XAG 快照
    + SPDR 黄金 ETF 持仓（投资需求高频代理）+ 上海金基准价（上金所权威定价）。

    注意口径：新浪 hf_GC/hf_SI 是纽约（COMEX）期货，hf_XAU/hf_XAG 才是伦敦现货，
    早前把前者当现货入库是错的，已改为后者并换用新序列 id（旧错数据不再展示）。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = get_conn()
    end = datetime.date.today().strftime("%Y%m%d")
    start = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
    def _ingest_futures_main():
        """沪金/沪银主力合约收盘入库（futures_main_sina）。"""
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

    def _ingest_london_spot():
        """伦敦金/银现：新浪 hf_ 快照（"最新,,买,卖,高,低,时间,昨结算,..."）。"""
        try:
            r = creq.get(str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list=")) + "hf_XAG,hf_XAU",
                         headers={"User-Agent": UA,
                                  "Referer": str(apiconfig.get("sina", "referer", "https://finance.sina.com.cn/"))},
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
                    ("XAG_SPOT_USD", "伦敦银现", "美元/盎司") if m.group(1) == "hf_XAG"
                    else ("XAU_SPOT_USD", "伦敦金现", "美元/盎司"))
                pts.append((sid, today, v, name, unit))
            out["spot"] = _upsert_series(conn, pts, "SINA:hf_spot")
            source_health.record("SINA:hf_spot", True)
        except Exception as e:
            out["spot_error"] = str(e)
            source_health.record("SINA:hf_spot", False, str(e))

    def _ingest_spdr():
        """SPDR 黄金 ETF 持仓（jin10 全量日频，2004 年起；只入库近期）。"""
        try:
            df = ak.fund_gold_etf_holding_js()
            pts = []
            for _, r in df.tail(120).iterrows():
                d = r.get("日期")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                v = r.get("总库存")
                if d and v is not None and v == v:
                    pts.append(("GLD_HOLDING_T", d, float(v), "SPDR黄金ETF持仓", "吨"))
            out["gld"] = _upsert_series(conn, pts, "AK:fund_gold_etf_holding_js")
            source_health.record("AK:fund_gold_etf_holding_js", True)
        except Exception as e:
            out["gld_error"] = str(e)
            source_health.record("AK:fund_gold_etf_holding_js", False, str(e))

    def _ingest_sge_benchmark():
        """上海金基准价（上金所，2016 年起；取晚盘价为主定价口径）。"""
        try:
            df = ak.spot_golden_benchmark_sge()
            pts = []
            for _, r in df.tail(120).iterrows():
                d = r.get("交易时间")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                v = r.get("晚盘价")
                if d and v is not None and v == v:
                    pts.append(("SGE_AU_BENCH", d, float(v), "上海金基准价", "元/克"))
            out["sge"] = _upsert_series(conn, pts, "AK:spot_golden_benchmark_sge")
            source_health.record("AK:spot_golden_benchmark_sge", True)
        except Exception as e:
            out["sge_error"] = str(e)
            source_health.record("AK:spot_golden_benchmark_sge", False, str(e))

    _ingest_futures_main()
    _ingest_london_spot()
    _ingest_spdr()
    _ingest_sge_benchmark()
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


# OECD SDMX 季度实际 GDP（数量指数，不变价/季调），到 2026Q3，远超 FRED OECD-MEI 断供的 2023Q3。
# 覆盖 OECD 成员国（含澳/印尼；中/印/巴非成员不在 QNA，分别用东方财富/FRED）。
_OECD_QNA_URL = str(apiconfig.get("macro", "oecd_url",
    "https://sdmx.oecd.org/public/rest/data/OECD.SDD.NAD,DSD_NAMAIN1@DF_QNA,1.1/"
    "Q.Y.{iso3}.S1.S1.B1GQ._Z._Z._Z.IX.D.N.T0102?format=csv&startPeriod=1970-Q1"))
_OECD_QNA_COUNTRIES = [
    ("DEU", "DE_GDP_REAL"), ("GBR", "UK_GDP_REAL"), ("FRA", "FR_GDP_REAL"), ("KOR", "KR_GDP_REAL"),
    ("CAN", "CA_GDP_REAL"), ("ITA", "IT_GDP_REAL"), ("ESP", "ES_GDP_REAL"), ("NLD", "NL_GDP_REAL"),
    ("SWE", "SE_GDP_REAL"), ("AUS", "AU_GDP_REAL"), ("IDN", "ID_GDP_REAL"), ("MEX", "MX_GDP_REAL"),
]
# OECD 限流感知节流：补齐期（有缺失/落后国）每 30min 试一轮；维护期（已补齐，仅季度刷新）每天一轮。
# 失败也记录尝试时间 → 限流后等待下一轮再试，不在本轮内无休止重试（OECD 短窗口限流约 5 请求）。
OECD_BACKFILL_INTERVAL_S = 1800
OECD_MAINT_INTERVAL_S = 86400


def _oecd_quarter_end(s):
    """'1991-Q1' → 季度末 date（对齐 cycle_calc 季度索引）。"""
    import calendar
    y, q = s.split("-Q")
    mm = int(q) * 3
    return datetime.date(int(y), mm, calendar.monthrange(int(y), mm)[1])


def _oecd_quarter_idx(date_str):
    """季度末日期 'YYYY-MM-DD' → 绝对季度序号（YYYY*4 + Q），用于判断是否落后当前季。"""
    try:
        y, m, _ = str(date_str).split("-")
        return int(y) * 4 + (int(m) - 1) // 3 + 1
    except Exception:
        return 0


def _current_quarter_idx():
    g = time.gmtime()
    return g.tm_year * 4 + (g.tm_mon - 1) // 3 + 1


def _oecd_targets(conn):
    """返回 (missing, stale)：missing=缺失（<40 点）国，stale=落后当前季超 1 季的国。

    落后 1 季视为正常（最新季常未发布完），落后 ≥2 季才需刷新。二者分开：missing 走补齐
    间隔（30min），stale 走维护间隔（24h）——数据源本身滞后的国（如 OECD 墨西哥停在较早
    季度）不会因反复刷新前进，避免短间隔重复抓同一不更新数据。
    """
    cur = _current_quarter_idx()
    missing, stale = [], []
    for iso3, sid in _OECD_QNA_COUNTRIES:
        row = conn.execute("SELECT COUNT(*), MAX(date) FROM macro_series WHERE series_id=?",
                           (sid,)).fetchone()
        n, last = row[0], row[1]
        if n < 40:
            missing.append(iso3)
        elif last and _oecd_quarter_idx(last) < cur - 1:
            stale.append(iso3)
    return missing, stale


def ingest_oecd_gdp():
    """抓 OECD SDMX 季度实际 GDP 数量指数（不变价/季调，到当前）。

    自带限流感知节流（source_health 'oecd_gdp'）：补齐期每 30min 一轮、维护期每天一轮；
    失败也记录尝试时间 → 限流后等待下一轮再试。单次最多抓 3 国（缺失优先，其次落后国），
    靠后台周期轮幂等补齐/刷新。单国 fetch 成功才清空重建（避免与 FRED/akshare 历史混源），
    失败保留旧点兜底。CSV 未按时间排序，需自行排序去重。
    """
    import csv as _csv
    import io as _io
    import urllib.request
    import urllib.error
    conn = get_conn()
    # 独立节流：读上次尝试时间（成功/失败都经 source_health.record 落库），按是否待补齐选间隔
    row = conn.execute("SELECT updated_at FROM source_health WHERE source='oecd_gdp'").fetchone()
    missing, stale = _oecd_targets(conn)
    if row:
        interval = OECD_BACKFILL_INTERVAL_S if missing else OECD_MAINT_INTERVAL_S
        if time.time() - float(row["updated_at"]) < interval:
            return (True, 0, "节流中")
    hdr = {"User-Agent": UA}
    sid_map = dict(_OECD_QNA_COUNTRIES)
    targets = (missing + stale)[:3]  # 缺失优先，其次落后国；单次限 3 国分轮幂等
    total = 0
    errs = []
    def _fetch_country(iso3, sid):
        """单国抓取与入库：成功才清空重建，失败保留旧点兜底；限流退避。"""
        nonlocal total
        try:
            raw = ""
            for attempt in range(3):
                try:
                    req = urllib.request.Request(_OECD_QNA_URL.format(iso3=iso3), headers=hdr)
                    raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429 and attempt < 2:
                        time.sleep(30 * (attempt + 1)); continue  # OECD 限流退避
                    raise
            rows = list(_csv.DictReader(_io.StringIO(raw or "")))
            pts = sorted({(_oecd_quarter_end(r["TIME_PERIOD"]), round(float(r["OBS_VALUE"]), 6))
                          for r in rows if r.get("OBS_VALUE") and r.get("TIME_PERIOD")})
            if len(pts) < 40:
                errs.append(f"{iso3}点不足{len(pts)}"); return
            with conn:
                conn.execute("DELETE FROM macro_series WHERE series_id = ?", (sid,))
            _upsert_series(conn, [(sid, d, v, f"实际GDP {iso3}", "index") for d, v in pts],
                           "oecd_sdmx")
            total += len(pts)
            time.sleep(5)  # 国间限流
        except Exception as e:
            errs.append(f"{iso3}:{str(e)[:28]}")

    for iso3 in targets:
        _fetch_country(iso3, sid_map[iso3])
    ok = total > 0 or not targets  # 已补齐（无目标）也算 ok，走维护间隔
    try:
        source_health.record("oecd_gdp", ok, "" if ok else "OECD QNA 不可达/限流")
    except Exception:
        pass
    if not targets:
        return (True, 0, "OECD 已补齐")
    if total == 0:
        return (False, 0, "OECD QNA 不可达" + ("" if not errs else f"({errs[0]})"))
    return (True, total, "OECD 季度实际GDP指数入库" + ("" if not errs else f"；{len(errs)}国失败"))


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
                    ("metals", ingest_metals), ("employment", ingest_employment),
                    ("eurostat", ingest_eurostat_unemployment),
                    ("cn_gdp", ingest_cn_gdp_eastmoney), ("ak_gdp", ingest_ak_gdp)):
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


def get_series_full(series_id, max_points=30000):
    """单序列全量升序到最新（供周期推导/历史节点取数，不受 400 限制）。
    取最近 max_points 点后反转；value 非 NULL。返回 {name, unit, points}。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, value, name, unit FROM macro_series WHERE series_id=? "
        "AND value IS NOT NULL ORDER BY date DESC LIMIT ?",
        (series_id, max_points)).fetchall()
    if not rows:
        return {"series_id": series_id, "points": [], "error": "无数据"}
    rows.reverse()
    return {"series_id": series_id, "name": rows[-1]["name"], "unit": rows[-1]["unit"],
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
    """宏观仪表盘（干净 dict）：各关键序列最新值+前值变化、就业分组、实际利率、近 7 日事件。
    每序列限取 series_points 个点（最新在前），单条 SQL/序列，符合限返回约定。"""
    conn = get_conn()

    def _entries(ids):
        """批量读 series_id → {sid: {name,unit,region,latest,date,prev,delta}}；无行跳过。"""
        out = {}
        for sid, (name, unit, region) in ids.items():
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
            out[sid] = entry
        return out

    return {"series": _entries(SNAPSHOT_IDS), "employment": _entries(EMPLOYMENT_IDS),
            "real_rate": get_real_rate(),
            "calendar_next": get_macro_calendar(days=7, limit=12),
            "updated_at": timeutil.now_local()}


def get_employment_snapshot(country="us", spark_points=40):
    """就业面板数据（按国家）：最新值+前值变化+近 spark_points 个点（供迷你走势）。

    country: 'us' | 'cn'。返回 [{"sid","name","unit","latest","date",
    "prev","delta","spark"}]，spark 为升序数值列表（可能比 spark_points 短）。
    """
    region = str(country or "").strip().upper()
    if region not in {reg for _, _, reg in EMPLOYMENT_IDS.values()}:
        region = "US"
    conn = get_conn()
    out = []
    for sid, (name, unit, reg) in EMPLOYMENT_IDS.items():
        if reg != region:
            continue
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT ?", (sid, spark_points)).fetchall()
        if not rows:
            continue
        latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
        entry = {"sid": sid, "name": name, "unit": unit,
                 "latest": latest["value"], "date": latest["date"],
                 "spark": [r["value"] for r in reversed(rows)
                           if r["value"] is not None]}
        if prev is not None:
            entry["prev"] = prev["value"]
            if latest["value"] is not None and prev["value"] is not None:
                entry["delta"] = round(latest["value"] - prev["value"], 3)
        out.append(entry)
    return out


def get_employment_divergence(country="us"):
    """就业分歧解读（#6/#11，typed code 非 LLM）：持续申请(CCSA) vs 初请(ICSA) 最近方向分歧。

    方向判断以持续申请(CCSA)为准：CCSA 上行 = 软化早期信号（强于初请短期改善），
    即便初请改善也不得报「韧性尚存」。方向取最近两点环比（周频）。
    返回 {divergence, icsa_direction, ccsa_direction, icsa_latest, ccsa_latest,
          direction_note, data_insufficient, anchors}；数据不足 fail-closed（mixed + 标注）。
    """
    if str(country or "").strip().upper() not in ("US", ""):
        return {"divergence": "mixed", "icsa_direction": None, "ccsa_direction": None,
                "icsa_latest": None, "ccsa_latest": None,
                "direction_note": "就业分歧仅适用于美国（ICSA/CCSA），其他地区不武断判断",
                "data_insufficient": True, "anchors": "country=%s" % country}
    conn = get_conn()

    def _latest_two(sid):
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT 8", (sid,)).fetchall()
        return [(r["date"], r["value"]) for r in rows if r["value"] is not None][:2]

    icsa = _latest_two("US_ICSA")
    ccsa = _latest_two("US_CCSA")
    if len(icsa) < 2 or len(ccsa) < 2:
        return {"divergence": "mixed", "icsa_direction": None, "ccsa_direction": None,
                "icsa_latest": (icsa[0][1] if icsa else None),
                "ccsa_latest": (ccsa[0][1] if ccsa else None),
                "direction_note": "就业分歧数据不足（ICSA/CCSA 缺真值），不武断判断",
                "data_insufficient": True,
                "anchors": "ICSA 点数=%d CCSA 点数=%d" % (len(icsa), len(ccsa))}

    def _direction(series):
        v_new, v_old = series[0][1], series[1][1]
        if v_new > v_old:
            return "up"
        if v_new < v_old:
            return "down"
        return "flat"

    def _classify(icsa, ccsa):
        """方向判断以 CCSA 为准，产出分歧/文案/锚点与结果 dict。"""
        dcn = {"up": "上行", "down": "下行", "flat": "走平"}
        icsa_dir = _direction(icsa)
        ccsa_dir = _direction(ccsa)
        if ccsa_dir == "up" and icsa_dir == "down":
            div = "softening_early"       # 持续申请上行 + 初请下行 = 软化早期（CCSA 为准）
        elif icsa_dir == "down" and ccsa_dir == "down":
            div = "tightening"            # 双改善
        else:
            div = "mixed"                 # 信号不一 / 走平，不武断
        # 方向文案以 CCSA 为准：CCSA 上行即软化，即便初请改善；绝不报「韧性尚存」
        if ccsa_dir == "up":
            note = "软化早期信号（持续申请上行），就业韧性转弱"
        elif ccsa_dir == "down" and icsa_dir == "down":
            note = "初请与持续申请双下行，就业需求稳健"
        elif ccsa_dir == "down":
            note = "持续申请下行但初请未同步，就业信号不一"
        else:
            note = "持续申请走平，就业信号不明朗"
        anchors = ("ICSA %s：%s→%s；CCSA %s：%s→%s（环比，方向判断以 CCSA 为准）"
                   % (dcn[icsa_dir], icsa[1][1], icsa[0][1],
                      dcn[ccsa_dir], ccsa[1][1], ccsa[0][1]))
        return {"divergence": div, "icsa_direction": icsa_dir, "ccsa_direction": ccsa_dir,
                "icsa_latest": icsa[0][1], "ccsa_latest": ccsa[0][1],
                "direction_note": note, "data_insufficient": False, "anchors": anchors}

    return _classify(icsa, ccsa)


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
