"""修正报告（任务2/4）：未匹配清单 + 主校/校区/别名映射 + 省代码可用性表。

- 任务4：school_index 有但 university 无对应的校名（未匹配）→ 按 主校/校区/别名 规则映射；
  官方字段溯源（source_url/as_of/evidence_id，apply_official 落库）。
- 任务2：省代码可用性表（每省 mapped/unmapped）+ 山东/湖北/青海/广东标注待官方投档表。
"""
import csv
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm

# 待官方投档表核实的省份（任务2：优先补考试院官方投档表/专业目录）
PRIORITY_PROV = ("山东", "湖北", "青海", "广东")


def unmatched(con) -> dict:
    """school_index 有但 university 无对应（未匹配）。按主校/校区/别名映射。"""
    si_names = {r[0] for r in con.execute("SELECT name FROM school_index WHERE name IS NOT NULL")}
    uni_names = {r[0] for r in con.execute("SELECT university_name FROM university")}
    unmatched_names = sorted(si_names - uni_names)
    mapped_by_rule = []
    still_unmatched = []
    for name in unmatched_names:
        # 规则：校区/学院前缀 → 主校（如 "xx大学xx校区" → 主校）
        main = _main_candidate(name, si_names)
        if main and main in uni_names:
            mapped_by_rule.append((name, main))
        else:
            still_unmatched.append(name)
    return {"unmatched": len(unmatched_names), "by_rule": mapped_by_rule,
            "still_unmatched": still_unmatched}


def _main_candidate(name: str, si_names: set):
    """提取主校候选（未匹配校名 → 主校/校区/别名规则映射）。"""
    # 提取 "xx大学" 前缀（校区/学院归属主校）；不模糊猜，仅当主校在 school_index
    for sep in ("校区", "分校", "研究院"):
        if sep in name:
            base = name.split(sep)[0]
            # 取最长大学名前缀
            cand = base
            if cand in si_names:
                return cand
    if "大学" in name and "学院" in name:
        # xx大学xx学院 → xx大学（若在 school_index）
        idx = name.find("大学")
        if idx > 0:
            cand = name[:idx + 2]
            if cand in si_names:
                return cand
    return None


def availability(con) -> list:
    """每省 code_map mapped/unmapped + 无 score 数据省份（unavailable）。"""
    rows = con.execute(
        """SELECT province,
                  SUM(CASE WHEN status='mapped' THEN 1 ELSE 0 END),
                  SUM(CASE WHEN status='unmapped' THEN 1 ELSE 0 END)
           FROM code_map GROUP BY province ORDER BY province""").fetchall()
    out = []
    for prov, mapped, unmapped in rows:
        out.append({"province": prov, "mapped": mapped or 0, "unmapped": unmapped or 0,
                    "priority": prov in PRIORITY_PROV})
    return out


def write_unmatched_csv(con, out: str) -> int:
    """写未匹配清单 CSV；返回行数。"""
    d = unmatched(con)
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["university_name", "rule_map", "note"])
        for name, main in d["by_rule"]:
            w.writerow([name, main, "mapped_by_rule"])
        for name in d["still_unmatched"]:
            w.writerow([name, "", "unmatched"])
    return len(d["by_rule"]) + len(d["still_unmatched"])


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    d = unmatched(con)
    print("== 任务4 未匹配（school_index - university）==")
    print(f"  未匹配 {d['unmatched']} 条；规则映射 {len(d['by_rule'])}；仍未匹配 {len(d['still_unmatched'])}")
    print("  规则映射样例:", d["by_rule"][:10])
    print("  仍未匹配样例:", d["still_unmatched"][:15])
    print("== 任务2 省代码可用性 ==")
    for row in availability(con):
        tag = " [优先补官方投档表]" if row["priority"] else ""
        print(f"  {row['province']}: mapped={row['mapped']} unmapped={row['unmapped']}{tag}")
