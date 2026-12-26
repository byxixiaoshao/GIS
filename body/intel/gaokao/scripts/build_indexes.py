"""为 953 万行建复合索引（任务5），确保手机/Web 按省+年+科类+院校/位次查询可用。"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm

INDEXES = {
    # 表: [索引名, 列列表]
    "score": [
        ("idx_score_pyc_uname", ("province", "year", "category", "university_name")),
        ("idx_score_py_score", ("province", "year", "score_value")),
    ],
    "major_score": [
        ("idx_major_pyc_u_major", ("province", "year", "category", "university_name", "major_code")),
        ("idx_major_py_score", ("province", "year", "min_score")),
    ],
    "plan": [
        ("idx_plan_pyc_uname", ("province", "year", "category", "university_name")),
        ("idx_plan_py_ug", ("province", "year", "major_code")),
    ],
    "score_range": [
        ("idx_range_pyc_score", ("province", "year", "category", "score")),
    ],
    "code_map": [
        ("idx_cm_py_status", ("province", "year", "status")),
    ],
    "university": [
        ("idx_u_nat", ("national_code",)),
    ],
    "school_code": [
        ("idx_sc_py_code", ("province", "year", "code")),
    ],
}


def build_indexes(con, tables: list = None) -> dict:
    """为大数据量建复合索引，确保按省+年+科类+院校/位次查询可用。"""
    out = {}
    for table, idxs in INDEXES.items():
        if tables and table not in tables:
            continue
        n = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for name, cols in idxs:
            t0 = time.time()
            sql = f"CREATE INDEX IF NOT EXISTS {name} ON {table}({', '.join(cols)})"
            con.execute(sql)
            con.commit()
            out[f"{table}/{name}"] = {"rows": n, "sec": round(time.time() - t0, 1)}
    return out


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    r = build_indexes(con)
    print(json.dumps(r, ensure_ascii=False, indent=1))
