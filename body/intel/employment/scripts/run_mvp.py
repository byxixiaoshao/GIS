"""就业情报模块 MVP 运行入口：官方源采集（统计局/发改委/教育部/人社部/工信部）+ 重点行业标注。

用法：/root/monitor-venv/bin/python3 -B scripts/run_mvp.py
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))   # .就业mod/scripts
_MOD = os.path.dirname(_HERE)
sys.path.insert(0, _MOD)

from ingest import db as dbm
from ingest import fetch_stats, fetch_ndrc, fetch_moe, fetch_mohrss, fetch_miit, fetch_industry


def main():
    """就业单省 MVP：init_db → fetch → ingest → 汇总。"""
    conn = dbm.connect()
    print("== 表结构 ==")
    for t in dbm.tables(conn):
        print("  %s: %d 行" % (t, dbm.count(conn, t)))

    results = {}
    for name, fn in [("stats", fetch_stats.fetch), ("ndrc", fetch_ndrc.fetch),
                     ("moe", fetch_moe.fetch), ("mohrss", fetch_mohrss.fetch),
                     ("miit", fetch_miit.fetch)]:
        try:
            n = fn(conn)
            results[name] = n
        except Exception as e:
            results[name] = "ERR:%s" % e
    try:
        results["industry-classify"] = fetch_industry.fetch(conn)
    except Exception as e:
        results["industry-classify"] = "ERR:%s" % e

    print("\n== 采集结果 ==")
    for k, v in results.items():
        print("  %s: %s" % (k, v))

    print("\n== 入库量 ==")
    for t in ("policy_events", "industry_trends", "occupation_skills",
              "major_employment", "recruitment_demand", "regional_industry"):
        print("  %s: %d" % (t, dbm.count(conn, t)))

    print("\n== 数据源健康 ==")
    for r in conn.execute("SELECT source, status, reason FROM source_health ORDER BY source"):
        print("  %s: %s (%s)" % (r["source"], r["status"], (r["reason"] or "")[:60]))
    conn.close()


if __name__ == "__main__":
    main()
