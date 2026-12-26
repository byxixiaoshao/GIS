"""导出 unmapped 清单（code_map.status='unmapped' → CSV）与口径统计。"""
import csv
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm
OUT = os.path.join(BASE, "data", "unmapped_codes.csv")


def export(con, out: str = OUT) -> dict:
    """导出 unmapped 清单（code_map → CSV）与口径统计。"""
    rows = con.execute(
        """SELECT university_name, province, year, school_code,
                  LENGTH(school_code) AS code_len, major_group
           FROM code_map WHERE status='unmapped' ORDER BY province, year, university_name"""
    ).fetchall()
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["university_name", "province", "year", "school_code", "code_len", "major_group"])
        w.writerows(rows)
    stats = {
        "unmapped_total": len(rows),
        "by_len": {},
    }
    for r in rows:
        stats["by_len"][str(r[4])] = stats["by_len"].get(str(r[4]), 0) + 1
    stats["by_province"] = {}
    for r in rows:
        stats["by_province"][r[1]] = stats["by_province"].get(r[1], 0) + 1
    stats["out"] = out
    return stats


if __name__ == "__main__":
    con = dbm.connect()
    import json
    print(json.dumps(export(con), ensure_ascii=False, indent=1))
