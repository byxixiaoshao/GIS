"""冷热分离：2017-2021 旧年 score/major_score/plan/score_range 导出 Parquet（按 year/province 分区，ZSTD）。

热库保留近 3 可用年 + university/school_code/code_map/evidence；
DuckDB 视图（UNION 热表 + read_parquet）供查询层路由（缺失年份仍标 missing/degraded，不补造）。
用法：
    python scripts/export_parquet.py
"""
import os
import sys

import duckdb

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "db", "gaokao.duckdb")
PARQUET_DIR = os.path.join(BASE, "data", "parquet")
COLD_YEARS = range(2017, 2022)          # 2017-2021 冷数据
HOT_MIN_YEARS = 3                       # 热库近 3 可用年
# 冷表：导出旧年 + 删除热库旧行（热库保留近 3 可用年）
COLD_TABLES = ["score", "major_score", "plan", "score_range"]


def _hot_years(con, table):
    """热库保留近 N 可用年（该表可用年份倒序前 3）。"""
    rows = con.execute(f"SELECT DISTINCT year FROM {table} ORDER BY year DESC").fetchall()
    years = [r[0] for r in rows]
    return set(years[:HOT_MIN_YEARS]) if years else set()


def export_cold(db=DB, out_dir=PARQUET_DIR, zstd=True):
    """旧年导出 Parquet + 热库删旧行 + 建冷热 UNION 视图。"""
    os.makedirs(out_dir, exist_ok=True)
    con = duckdb.connect(db)
    if zstd:
        con.execute("SET default_compression_codec='zstd'")
    summary = {}
    for t in COLD_TABLES:
        hot_years = _hot_years(con, t)
        # 冷行 = 年份 < 近3可用年（即 2017-2021 相对热库年份）
        cold_rows = con.execute(
            f"SELECT year, province, COUNT(*) c FROM {t} GROUP BY year, province ORDER BY year").fetchall()
        cold = [(y, p, c) for y, p, c in cold_rows if y not in hot_years]
        tdir = os.path.join(out_dir, t)
        os.makedirs(tdir, exist_ok=True)
        n = 0
        for y, p, c in cold:
            fp = os.path.join(tdir, f"{y}_{p or 'NA'}.parquet")
            con.execute(
                f"COPY (SELECT * FROM {t} WHERE year=? AND province=?) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
                [y, p or "", fp])
            n += c
        # 热库删冷行（旧年）
        if cold:
            for y, p, c in cold:
                con.execute(f"DELETE FROM {t} WHERE year=? AND province=?", [y, p or ""])
        summary[t] = {"cold_files": len(cold), "cold_rows": n,
                      "hot_years": sorted(hot_years)}
        print(f"  {t}: 冷 {len(cold)} 文件/{n} 行，热保留 {sorted(hot_years)}")
    # 冷热 UNION 视图（查询层按 year 路由：近3可用年用热表，旧年读 Parquet）
    con.execute("CREATE OR REPLACE VIEW v_score AS "
                "SELECT * FROM score UNION ALL "
                "SELECT * FROM read_parquet('data/parquet/score/*.parquet')")
    con.execute("CREATE OR REPLACE VIEW v_major_score AS "
                "SELECT * FROM major_score UNION ALL "
                "SELECT * FROM read_parquet('data/parquet/major_score/*.parquet')")
    con.execute("CREATE OR REPLACE VIEW v_plan AS "
                "SELECT * FROM plan UNION ALL "
                "SELECT * FROM read_parquet('data/parquet/plan/*.parquet')")
    con.execute("CREATE OR REPLACE VIEW v_score_range AS "
                "SELECT * FROM score_range UNION ALL "
                "SELECT * FROM read_parquet('data/parquet/score_range/*.parquet')")
    con.close()
    return {"status": "ok", "summary": summary, "parquet_dir": out_dir}


if __name__ == "__main__":
    sys.path.insert(0, BASE)
    print(export_cold())
