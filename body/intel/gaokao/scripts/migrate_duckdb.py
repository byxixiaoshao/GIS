"""SQLite → DuckDB 迁移：列式 + ZSTD + evidence 一致性校验。

迁移脚本（只读原 SQLite，写入 gaokao.duckdb；原 SQLite 保留只读备份可回滚）。
用法：
    python scripts/migrate_duckdb.py
"""
import os
import sys

import duckdb

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # body/intel/gaokao
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(BASE)))  # = workspace/（数据在 <workspace>/data/）
SRC = os.path.join(_ROOT, "data", "gaokao.db")
DST = os.path.join(_ROOT, "data", "gaokao.duckdb")

# 13 表（与 schema.sql 一致；business 为需校验 evidence 一致性的业务表）
TABLES = ["university", "score", "major_score", "plan", "score_range",
          "university_tag", "evidence", "school_index", "school_code", "code_map",
          "source_registry", "ingest_log", "notice"]
BUSINESS = ["score", "major_score", "plan"]


def migrate(src=SRC, dst=DST, zstd=True):
    """SQLite → DuckDB（sqlite 扩展直接读；ZSTD；evidence 一致性校验）。"""
    if not os.path.exists(src):
        raise FileNotFoundError(f"原 SQLite 不存在：{src}")
    con = duckdb.connect(dst)
    if zstd:
        con.execute("SET default_compression_codec='zstd'")
    # DuckDB sqlite 扩展（读 SQLite；需扩展可达，失败则提示 CSV 备选）
    try:
        con.execute("INSTALL sqlite")
        con.execute("LOAD sqlite")
        has_ext = True
    except Exception as e:  # 扩展不可达 → 备选 CSV（较慢但可靠）
        print(f"[warn] sqlite 扩展不可达（{e}），回退 CSV 导入")
        has_ext = False

    for t in TABLES:
        if has_ext:
            con.execute(f"CREATE OR REPLACE TABLE {t} AS "
                        f"SELECT * FROM sqlite_scan('{src}', '{t}')")
        else:
            # CSV 备选（逐表导出导入；较慢）
            import csv
            import sqlite3
            scon = sqlite3.connect(src)
            cols = [r[1] for r in scon.execute(f"PRAGMA table_info({t})")]
            csv_path = f"/tmp/_mig_{t}.csv"
            with open(csv_path, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(cols)
                for row in scon.execute(f"SELECT * FROM {t}"):
                    w.writerow(row)
            scon.close()
            con.execute(f"CREATE OR REPLACE TABLE {t} AS "
                        f"SELECT * FROM read_csv('{csv_path}')")
        print(f"  migrated {t}")

    # evidence 一致性校验（业务行 evidence_id 匹配 evidence 表）
    check = {}
    for t in BUSINESS:
        total = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        matched = con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE evidence_id IN "
            f"(SELECT evidence_id FROM evidence)").fetchone()[0]
        check[t] = {"total": total, "matched": matched,
                    "rate": round(matched / total * 100, 2) if total else 0}
        print(f"  evidence {t}: {matched}/{total} ({check[t]['rate']}%)")
    bad = [t for t, v in check.items() if v["rate"] != 100.0]
    if bad:
        raise RuntimeError(f"evidence 一致性 <100%：{bad}")
    print("evidence 一致性 100% OK")
    return {"status": "ok", "db": DST, "tables": len(TABLES), "evidence_check": check}


if __name__ == "__main__":
    sys.path.insert(0, BASE)
    r = migrate()
    print(r)
