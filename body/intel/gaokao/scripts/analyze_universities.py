"""院校去重分析（任务1）：按 5 位国标码归并主校，区分校区/独立学院/继续教育/港澳台/其他。

Web/推荐层不得把 5,313 直接当高校总数——须用主校数（按 national_code 归并）。
分类按名称特征（不 LLM 猜）；无国标码校单列清单；985/211 去重口径（按 national_code）。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm

HMT = ("香港", "澳门", "台湾")
JX = ("继续教育", "成人", "开放大学", "广播电视大学", "网络教育", "函授")
CAMPUS = ("校区", "分校", "研究院", "研究生院")


def classify_name(name: str, nat: str) -> str:
    """实体分类（港澳台/继续教育/独立学院/校区/主校/其他）。"""
    if not name:
        return "其他"
    if any(k in name for k in HMT):
        return "港澳台"
    if any(k in name for k in JX):
        return "继续教育"
    if "大学" in name and "学院" in name:
        return "独立学院"  # xx大学xx学院（独立学院/校区模式）
    if any(k in name for k in CAMPUS):
        return "校区"
    return "主校" if nat else "其他"


def analyze(con) -> dict:
    """全量分析：实体分类计数、国标码归并主校数、985/211 去重、同一国标码多校名；返回统计。"""
    rows = con.execute(
        """SELECT u.id, u.university_name, u.national_code, u.is_985, u.is_211,
                  u.level_official, u.nature, u.affiliation,
                  GROUP_CONCAT(t.tag) FROM university u
           LEFT JOIN university_tag t ON t.university_id=u.id GROUP BY u.id"""
    ).fetchall()
    cats = {"港澳台": 0, "继续教育": 0, "独立学院": 0, "校区": 0, "主校": 0, "其他": 0}
    nat_groups = {}
    no_nat = []
    no_nat_samples = []
    n985_name = n211_name = 0
    for r in rows:
        _, name, nat, is985, is211 = r[0], r[1], r[2], r[3], r[4]
        cat = classify_name(name, nat)
        cats[cat] += 1
        if nat:
            nat_groups.setdefault(nat, []).append(name)
        else:
            no_nat.append(name)
            if len(no_nat_samples) < 30:
                no_nat_samples.append(name)
        if is985:
            n985_name += 1
        if is211:
            n211_name += 1
    # 主校 = 国标码归并后的唯一高校
    main_count = len(nat_groups)
    # 985/211 去重（按 national_code）
    n985_nat = con.execute("SELECT COUNT(DISTINCT national_code) FROM university WHERE is_985=1 AND national_code IS NOT NULL").fetchone()[0]
    n211_nat = con.execute("SELECT COUNT(DISTINCT national_code) FROM university WHERE is_211=1 AND national_code IS NOT NULL").fetchone()[0]
    # 同一国标码多校名（校区/别名）
    multi_nat = {k: v for k, v in nat_groups.items() if len(v) > 1}
    return {
        "total_names": len(rows),
        "main_count": main_count,
        "cats": cats,
        "no_nat_count": len(no_nat),
        "no_nat_samples": no_nat_samples,
        "n985_names": n985_name, "n985_main": n985_nat,
        "n211_names": n211_name, "n211_main": n211_nat,
        "multi_nat_count": len(multi_nat),
        "multi_nat_samples": dict(list(multi_nat.items())[:10]),
        "unmatched_names": len(no_nat),
    }


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    print(json.dumps(analyze(con), ensure_ascii=False, indent=1))
