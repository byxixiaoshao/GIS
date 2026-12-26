"""增量入库：school info.json → 补 university 字段（school_type/affiliation/nature/level）。

掌上高考字段名不固定（name/province_name/level_name/nature_name/school_type_name/...）；
只取存在字段，不猜 985/211（掌上高考 info.json 通常无 985/211 标志）。
"""
import json
import os
from datetime import datetime

from . import db as dbm

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INCR_DIR = os.path.join(BASE, "data", "incr")


def _pick(info: dict, *keys):
    for k in keys:
        v = info.get(k)
        if v not in (None, "", "None", "null"):
            return str(v).strip()
    return None


def ingest_info(con, path: str) -> str:
    """增量入库 school info.json → 补 university 字段（school_type/affiliation/nature/level）。"""
    with open(path, encoding="utf-8") as f:
        info = json.load(f)
    name = _pick(info, "name", "school_name")
    if not name:
        return "no_name"
    row = con.execute("SELECT id FROM university WHERE university_name=?", (name,)).fetchone()
    if not row:
        return "not_in_db"
    upd = {
        "nature": _pick(info, "nature_name", "school_nature"),
        "school_type": _pick(info, "school_type_name", "type_name"),
        "affiliation": _pick(info, "belong", "department_name"),
    }
    sets, vals = [], []
    for k, v in upd.items():
        if v:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return "no_new_field"
    vals.append(row[0])
    con.execute(f"UPDATE university SET {','.join(sets)} WHERE id=?", vals)
    con.commit()
    return "updated"


def ingest_all(con) -> dict:
    """全量 info.json 增量入库。"""
    res = {"updated": 0, "no_name": 0, "not_in_db": 0, "no_new_field": 0}
    if not os.path.isdir(INCR_DIR):
        return res
    for fn in sorted(os.listdir(INCR_DIR)):
        if not fn.endswith(".json"):
            continue
        st = ingest_info(con, os.path.join(INCR_DIR, fn))
        res[st] = res.get(st, 0) + 1
    return res


if __name__ == "__main__":
    con = dbm.connect()
    print(ingest_all(con))
