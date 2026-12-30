import json
import time
import logging
from body.external.webui import source_health
import akshare as ak
from body.utils import apiconfig
from .db import _month_to_date, _upsert_series, UA, log


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

EUROSTAT_UNE = apiconfig.get("macro", "eurostat_url", "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/une_rt_m")

# 宏观快照展示的序列（get_macro_snapshot 用）：series_id -> (中文名, 单位, 地区)
_AK_UNEMPLOYMENT_SOURCES = [
    ("macro_australia_unemployment_rate", "AU_UNRATE", "澳大利亚失业率", "AK:unemployment_au"),
    ("macro_canada_unemployment_rate", "CA_UNRATE", "加拿大失业率", "AK:unemployment_ca"),
    ("macro_china_hk_unemployment_rate", "HK_UNRATE", "香港失业率", "AK:unemployment_hk"),
]


def _ingest_ak_unemployment(fn_name, sid, name, source):
    """akshare 失业率接口（时间/前值/现值/发布日期）→ 按日期归一入库；现值 NaN 跳过。"""
    df = getattr(_pkg().ak, fn_name)()
    conn = _pkg().get_conn()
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
    r = _pkg()._http_get(EUROSTAT_UNE + "?geo=EA21&sex=T&age=TOTAL&unit=PC_ACT&s_adj=SA&format=json&lang=EN")
    d = r.json()
    ti = d["dimension"]["time"]["category"]["index"]
    pos2date = {pos: ym for ym, pos in ti.items()}
    pts = []
    for k, v in (d.get("value") or {}).items():
        pos = int(k)
        ym = pos2date.get(pos)
        if ym and v not in (None, "", " "):
            pts.append(("EU_UNRATE", "%s-01" % ym, float(v), "欧元区失业率", "%"))
    conn = _pkg().get_conn()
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
    df = _pkg().ak.macro_china_urban_unemployment()
    conn = _pkg().get_conn()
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
