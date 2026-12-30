"""livelihood/ingest.py — 民生采集入口（24h 节流，仿 macro_data.ingest_macro_heavy）。

默认 24h 节流：距上次成功（source_health 'livelihood'）不足 24h 且非 force 则跳过；
force=True（如启动全量）强制执行。每子项独立容错，返回汇总；源失败 fail-closed（不影响主库）。
"""
import time
import logging
from body.external.webui import source_health
from .db import _sh_row, log
from .ingest_stats import ingest_stats
from .ingest_agri import ingest_agri
from .ingest_mofcom import ingest_mofcom
from .ingest_food import ingest_food
from .ingest_cngrain import ingest_cngrain_agri
from .ingest_osm_poi import ingest_osm_poi, ingest_poi_density
from .ingest_demo import ingest_demographic


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


HEAVY_INTERVAL_H = 24  # 民生入库最小间隔（小时），超期才真正抓取


def ingest_livelihood(force=False):
    """民生命数据入库（失业率/CPI/收入/社零/食品价格）。默认 24h 节流；force 强制。"""
    try:
        row = _sh_row("livelihood")
        if row and row["status"] == "ok" and not force:
            last_ts = float(row["updated_at"])
            if time.time() - last_ts < HEAVY_INTERVAL_H * 3600:
                return {"skipped": True,
                        "last": time.strftime("%Y-%m-%d %H:%M:%S",
                                              time.localtime(last_ts))}
    except Exception:
        pass  # 节流检查失败不阻塞抓取
    out = {}
    for key, fn in (("stats", ingest_stats),
                    ("agri", ingest_agri),
                    ("mofcom", ingest_mofcom),
                    ("food", ingest_food),
                    ("cngrain_agri", ingest_cngrain_agri),
                    ("osm_poi", ingest_osm_poi),
                    ("demographic", ingest_demographic)):
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = "error: %s" % e
    source_health.record("livelihood", True)
    return out
