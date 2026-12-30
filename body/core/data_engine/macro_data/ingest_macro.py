import json
import time
import logging
from body.utils import timeutil
from body.external.webui import source_health
from body.utils import apiconfig
from .db import _sh_row, log
from .ingest_cn import ingest_cn_macro, ingest_cn_gdp_eastmoney, ingest_ak_gdp
from .ingest_employment import ingest_employment, ingest_eurostat_unemployment
from .ingest_fred import ingest_fred, ingest_vix
from .ingest_other import ingest_bond_yields, ingest_fund_flows, ingest_metals, ingest_valuation


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

HEAVY_INTERVAL_H = 24  # heavy 入库最小间隔（小时），超期才真正抓取

# FRED 序列（无需 API key）：fred_id -> (series_id, 名称, 单位)
FF_CALENDAR = apiconfig.get("macro", "ff_calendar", "https://nfs.faireconomy.media/ff_calendar_thisweek.json")
WSCN_LIVES = apiconfig.get("macro", "wscn_lives", "https://api-one-wscn.awtmt.com/apiv1/content/lives")
# Eurostat 欧元区月度失业率（EA21 季调、占经济活动人口 %）；FRED 的 OECD 欧元区序列已停更，改此官方源
def ingest_macro_calendar(limit=200):
    """ForexFactory 本周宏观日历 → macro_events（带 -05:00 时区，timeutil 转本地）。
    幂等：unique(source, event_time, title) + INSERT OR IGNORE。返回入库条数。"""
    items = _pkg()._http_get(FF_CALENDAR).json()
    conn = _pkg().get_conn()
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
def ingest_macro_heavy(force=False):
    """重宏观数据入库（akshare，30-60s）。默认 24h 节流：距上次成功不足
    HEAVY_INTERVAL_H 则跳过；force=True（如启动全量）强制执行。"""
    conn = _pkg().get_conn()
    try:
        # source_health.updated_at 是 unix 时间戳（REAL），非字符串；表在 shared.db（非 macro.db）
        row = _sh_row("macro_heavy")
        if row and row["status"] == "ok" and not force:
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
