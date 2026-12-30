import datetime
import time
import logging
from body.external.webui import source_health
from body.utils import apiconfig
from .db import _sh_row, _upsert_series, UA, log


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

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
    conn = _pkg().get_conn()
    # 独立节流：读上次尝试时间（成功/失败都经 source_health.record 落库），按是否待补齐选间隔
    row = _sh_row("oecd_gdp")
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
