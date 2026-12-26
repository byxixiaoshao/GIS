"""从 school_index（掌上高考官方口径）补 university 官方字段（任务6，禁止 LLM 猜）。

- is_double_first_class ← dual_class（双一流）
- affiliation ← belong（隶属，教育部/省）
- nature ← nature（公办/民办，官方覆盖数据集）
- is_985/is_211 ← f985/f211（官方，取 max 与数据集一致）
- level_official ← level（本科/专科）
按 name 精确匹配（school_index.name = university.university_name），不模糊匹配（禁止猜）。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm


def apply_official(con) -> dict:
    """从 school_index 补 university 官方字段（双一流/隶属/性质/985/211，官方覆盖，禁止 LLM 猜）。"""
    matched = unmatched = 0
    # university 表需 level_official 列（迁移在 init_db）
    for name, dual, belong, level, nature, f985, f211, as_of, source in con.execute(
            "SELECT name, dual_class, belong, level, nature, f985, f211, as_of, source FROM school_index"):
        if not name:
            continue
        cur = con.execute(
            """UPDATE university SET
                 is_double_first_class = COALESCE(is_double_first_class, ?),
                 affiliation = COALESCE(affiliation, ?),
                 nature = COALESCE(nature, ?),
                 is_985 = MAX(is_985, CASE WHEN ? = 1 THEN 1 ELSE 0 END),
                 is_211 = MAX(is_211, CASE WHEN ? = 1 THEN 1 ELSE 0 END),
                 level_official = COALESCE(level_official, ?),
                 official_as_of = COALESCE(official_as_of, ?),
                 official_source = COALESCE(official_source, ?)
               WHERE university_name = ?""",
            (dual, belong, nature, f985, f211, level, as_of, source, name))
        if cur.rowcount:
            matched += 1
        else:
            unmatched += 1
    con.commit()
    return {"matched": matched, "unmatched": unmatched}


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    print(json.dumps(apply_official(con), ensure_ascii=False))
