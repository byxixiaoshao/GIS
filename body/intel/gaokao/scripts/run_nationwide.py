"""扩全国（任务7）：28 省按现流程跑（下载→入库→代码构建→分类→官方字段→每省报告）。

每省输出：入库行数（score/major_score/plan）、bad（degraded+missing）、mapped/unmapped、缺失年份报告。
前提：全国标码表（school_index 2,987）已就绪 + apply_official 已校验。
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm, fetch_base, ingest_base, code_build, classify, apply_official

# 28 省（全国 31 - 河北/河南/山东 已入库）；GaokaoCompass 省份英文 key
PROVINCES = [
    "beijing", "tianjin", "shanxi", "neimenggu", "liaoning", "jilin", "heilongjiang",
    "shanghai", "jiangsu", "zhejiang", "anhui", "fujian", "jiangxi", "hubei", "hunan",
    "guangdong", "guangxi", "hainan", "chongqing", "sichuan", "guizhou", "yunnan",
    "xizang", "shaanxi", "gansu", "qinghai", "ningxia", "xinjiang",
]
YEARS = list(range(2017, 2026))


def _fetch(prov):
    """单省抓取（workers=2），返回 (prov, {ok,missing,bad,failed})。"""
    r = fetch_base.fetch_all(province=prov, workers=2)
    return prov, {"ok": len(r["ok"]), "missing": len(r["missing"]), "bad": len(r["bad"]), "failed": len(r["failed"])}


def per_province_report(con) -> list:
    """逐省数据量/退化/代码映射/缺少年份报告。"""
    out = []
    for prov in con.execute("SELECT DISTINCT province FROM score_norm ORDER BY province"):
        p = prov[0]
        score_n = con.execute("SELECT COUNT(*) FROM score_norm WHERE province=?", (p,)).fetchone()[0]
        major_n = con.execute("SELECT COUNT(*) FROM major_score_norm WHERE province=?", (p,)).fetchone()[0]
        plan_n = con.execute("SELECT COUNT(*) FROM plan_norm WHERE province=?", (p,)).fetchone()[0]
        degraded = con.execute(
            "SELECT COUNT(*) FROM score_norm WHERE province=? AND data_quality='degraded'", (p,)).fetchone()[0]
        yrs = {r[0] for r in con.execute("SELECT DISTINCT year FROM score_norm WHERE province=?", (p,))}
        missing_years = [y for y in YEARS if y not in yrs]
        mm = dict(con.execute(
            "SELECT status, COUNT(*) FROM code_map WHERE province=? GROUP BY status", (p,)))
        out.append({
            "province": p, "score": score_n, "major_score": major_n, "plan": plan_n,
            "degraded": degraded, "mapped": mm.get("mapped", 0), "unmapped": mm.get("unmapped", 0),
            "missing_years": missing_years,
        })
    return out


def main():
    """全国流程：下载 28 省 → 入库 → 代码构建 → 分类/官方字段 → 每省报告。"""
    con = dbm.connect()
    dbm.init_db(con)
    t0 = datetime.utcnow()
    print(f"[{t0:%H:%M:%S}] 下载 28 省...", flush=True)
    with ThreadPoolExecutor(max_workers=4) as ex:
        fetch_results = dict(ex.map(_fetch, PROVINCES))
    for p, s in fetch_results.items():
        print(f"  {p}: ok={s['ok']} missing={s['missing']} bad={s['bad']} failed={s['failed']}", flush=True)
    print(f"[{datetime.utcnow():%H:%M:%S}] 入库...", flush=True)
    ingest_summary = ingest_base.ingest_all(con)
    tot = {}
    for k, v in ingest_summary.items():
        tot[k.split("/")[0]] = tot.get(k.split("/")[0], 0) + v["ok"]
    print("  入库:", tot, flush=True)
    print(f"[{datetime.utcnow():%H:%M:%S}] 代码构建...", flush=True)
    r = code_build.build_codes(con)
    print(f"  code_build: 国标码表={r['national_table_size']} 验证={r['national_verified']} "
          f"school_code={r['school_codes']} code_map={r['code_map']} unmapped={r['unmapped']}", flush=True)
    print(f"[{datetime.utcnow():%H:%M:%S}] 分类+官方字段...", flush=True)
    classify.classify(con)
    print("  official:", apply_official.apply_official(con), flush=True)
    print(f"[{datetime.utcnow():%H:%M:%S}] 每省报告...", flush=True)
    for row in per_province_report(con):
        print(f"  {row['province']}: score={row['score']} major={row['major_score']} plan={row['plan']} "
              f"degraded={row['degraded']} mapped={row['mapped']} unmapped={row['unmapped']} "
              f"missing_years={row['missing_years']}", flush=True)
    print(f"[{datetime.utcnow():%H:%M:%S}] 完成，耗时 {(datetime.utcnow()-t0).total_seconds()/60:.1f} 分钟", flush=True)


if __name__ == "__main__":
    main()
