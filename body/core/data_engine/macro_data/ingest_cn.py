import json
import re
import logging
from body.external.webui import source_health
import akshare as ak
from body.utils import apiconfig
from .db import _month_to_date, _upsert_series, log


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

def ingest_cn_macro():
    """中国宏观月度序列：CPI/PPI 同比、PMI、社融、M2/M1、LPR。各接口独立容错。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = _pkg().get_conn()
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

        _run("cpi", _pkg().ak.macro_china_cpi, {"全国-同比增长": ("CN_CPI_YOY", "中国CPI同比", "%")}, )
        _run("ppi", _pkg().ak.macro_china_ppi, {"当月同比增长": ("CN_PPI_YOY", "中国PPI同比", "%")}, )
        _run("pmi", _pkg().ak.macro_china_pmi, {"制造业-指数": ("CN_PMI_MFG", "中国制造业PMI", "点"),
                    "非制造业-指数": ("CN_PMI_NONMFG", "中国非制造业PMI", "点")}, )
        _run("socfin", _pkg().ak.macro_china_social_financing, {"社会融资规模增量": ("CN_SOCFIN", "中国社融增量", "亿元")}, )
        _run("m2", _pkg().ak.macro_china_money_supply_em, {"货币和准货币(M2)-同比增长": ("CN_M2_YOY", "中国M2同比", "%"),
                    "货币(M1)-同比增长": ("CN_M1_YOY", "中国M1同比", "%")}, )
        # LPR 是日度行（日期列名不同），单独处理
        df = _pkg().ak.interest_rate_lpr_em()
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
    data = _pkg()._http_get(url).json()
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
    conn = _pkg().get_conn()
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
    conn = _pkg().get_conn()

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

    _run("de_gdp", _pkg().ak.macro_germany_gdp, "现值", "DE_GDP_REAL",
         "德国实际GDP指数(重建)", _rebuild_index_from_yoy)
    _run("uk_gdp", _pkg().ak.macro_uk_gdp_qoq, "现值", "UK_GDP_REAL",
         "英国实际GDP指数(重建)", _rebuild_index_from_qoq)
    source_health.record("AK:ak_gdp", True)
    return out
