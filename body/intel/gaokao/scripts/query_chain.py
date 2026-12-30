"""只读联查链路：学校 → 专业目录 → 选科要求 → 历年分数线/位次/计划/录取数。

unlocked=False：输出仅数据参考（带 province/year/category/batch/evidence_id/data_year），
特殊批次单列，缺项 blocked（fail-closed，不伪造）。不含推荐结论。

用法：
    python scripts/query_chain.py 北京大学            # 全部省/年
    python scripts/query_chain.py 北京大学 --province 河北 --year 2024
"""
import argparse
import os
import sqlite3
import sys


def _clean_name(s):
    """查询层兜底：strip 前导常见脏符号（. / 。/ | / 、 / 〔 / 】 / · / • 等）与空白，
    去重连续空白（与 ingest 层同口径）。"""
    if not s:
        return s
    s = str(s).strip().lstrip("|、〔〕【】·•.。，,()（）[]《「『\"'　 ").strip()
    return " ".join(s.split())


_HERE = os.path.dirname(os.path.abspath(__file__))  # body/intel/gaokao/scripts
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(_HERE))))  # = workspace/
BASE_DB = os.path.join(_ROOT, "data", "gaokao.db")


def _conn():
    con = sqlite3.connect(BASE_DB)
    con.row_factory = sqlite3.Row
    return con


def _spec_batch(batch):
    """特殊批次单列标识（不混普通批）。"""
    b = (batch or "")
    if "提前" in b:
        return "提前批"
    if "专项" in b:
        return "专项"
    if "中外" in b or "合作" in b:
        return "中外合作"
    if "预科" in b:
        return "预科"
    if "民族" in b:
        return "民族班"
    return "普通批"


def query_chain(university_name, province=None, year=None):
    """学校 → 专业目录 → 选科 → 分数线/位次/计划/录取数。缺项 blocked（fail-closed）。"""
    con = _conn()
    u = con.execute(
        "SELECT * FROM university WHERE university_name=? LIMIT 1", (university_name,)).fetchone()
    if not u:
        con.close()
        return {"status": "blocked", "reason": "school_not_found", "university_name": university_name}
    uc = u["university_code"]
    where = ["university_code=?"]
    args = [uc]
    if province:
        where.append("province=?")
        args.append(province)
    if year:
        where.append("year=?")
        args.append(int(year))
    wsql = " AND ".join(where)

    def _rows(from_clause, cols, order, pfx=""):
        sql = f"SELECT {cols} FROM {from_clause} WHERE {pfx}{wsql} {order}"
        return [dict(r) for r in con.execute(sql, args).fetchall()]

    # 专业目录 + 选科 + 专业线（min_score/min_rank）+ 录取数（admit_count）
    # 规范化：major_score_norm（无 major_name 列）JOIN major 取 major_name
    majors = _rows("major_score_norm ms JOIN major m ON m.major_id=ms.major_id",
                   "ms.province,ms.year,ms.category,ms.batch,ms.major_group,ms.major_code,"
                   "m.major_name AS major_name,ms.subject_req,ms.min_score,ms.min_rank,ms.max_score,"
                   "ms.avg_score,ms.admit_count,ms.data_quality,ms.evidence_id,ms.as_of",
                   "ORDER BY ms.year DESC, ms.min_score DESC", "ms.")
    # 院校线（score_value/rank_value）
    scores = _rows("score_norm",
                   "province,year,category,batch,major_group,subject_req,score_value,rank_value,"
                   "control_score,data_quality,evidence_id,as_of",
                   "ORDER BY year DESC, score_value DESC")
    # 招生计划（plan_count）
    plans = _rows("plan_norm pn JOIN major m ON m.major_id=pn.major_id",
                  "pn.province,pn.year,pn.category,pn.batch,pn.major_code,"
                  "m.major_name AS major_name,pn.plan_count,pn.data_quality,pn.evidence_id,pn.as_of",
                  "ORDER BY pn.year DESC, pn.plan_count DESC", "pn.")

    # 特殊批次单列 + 缺项检查（fail-closed）
    def _flag(rows, fields):
        """链路查询标记/校验（rows × fields）。"""
        missing = []
        for r in rows:
            r["special_batch"] = _spec_batch(r.get("batch"))
            for f in fields:
                if r.get(f) in (None, ""):
                    missing.append({"row": f"{r.get('year')}-{r.get('batch')}",
                                    "field": f, "value": None})
        return missing

    miss_major = _flag(majors, ["subject_req", "min_score", "min_rank"])
    miss_score = _flag(scores, ["score_value", "rank_value"])
    miss_plan = _flag(plans, ["plan_count"])

    # 缺项汇总（subject_req/位次缺 → blocked 缺项）
    missing = miss_major + miss_score + miss_plan
    # 主链路完整性：专业目录+选科+专业线+计划 均非空才 ok；否则 blocked（缺项）
    core_ok = bool(majors and scores and plans)
    status = "ok" if core_ok and not missing else "blocked"
    reason = None
    if not core_ok:
        reason = "missing_chain"  # 专业目录/院校线/计划至少一项为空
    elif missing:
        reason = "missing_fields"

    school = {"university_name": _clean_name(u["university_name"]), "province": u["province"],
              "nature": u["nature"], "is_985": u["is_985"], "is_211": u["is_211"],
              "is_double_first_class": u["is_double_first_class"],
              "affiliation": u["affiliation"], "school_type": u["school_type"],
              "national_code": u["national_code"], "level_official": u["level_official"],
              "tier": u["tier"], "entity_status": u["entity_status"], "code_status": u["code_status"],
              "official_url": u["official_url"], "official_url_status": u["official_url_status"],
              "official_url_source": u["official_url_source"], "official_url_as_of": u["official_url_as_of"]}
    con.close()
    return {"status": status, "reason": reason, "unlocked": False,
            "school": school,
            "majors": majors, "scores": scores, "plans": plans,
            "missing": missing[:20], "missing_count": len(missing),
            "coverage": {"majors": len(majors), "scores": len(scores), "plans": len(plans)},
            "disclaimer": "参考层未解锁 · 仅数据参考 · 不构成报考建议"}


def main():
    ap = argparse.ArgumentParser(description="只读联查链路")
    ap.add_argument("university")
    ap.add_argument("--province", default=None)
    ap.add_argument("--year", default=None)
    a = ap.parse_args()
    import json
    print(json.dumps(query_chain(a.university, a.province, a.year), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
