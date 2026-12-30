import csv
import datetime
import io
import re
import logging
from body.external.webui import source_health
from body.utils import apiconfig
from .db import _upsert_series, log


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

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
    conn = _pkg().get_conn()
    try:
        total = 0
        for fid in ids:
            sid, name, unit = FRED_IDS[fid]
            text = _pkg()._http_get(FRED_CSV.format(sid=fid)).text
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
    text = _pkg()._http_get(VIX_CSV).text
    pts = _parse_vix_csv(text, since)
    conn = _pkg().get_conn()
    try:
        n = _upsert_series(conn, [("VIX", d, v, "VIX恐慌指数", "点") for d, v in pts],
                           "CBOE:VIX")
        source_health.record("CBOE:VIX", True)
        return n
    except Exception as e:
        source_health.record("CBOE:VIX", False, str(e))
        raise
