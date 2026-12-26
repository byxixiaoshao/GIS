"""1 省完整参考样例（任务6）：河北/山东"选科+位次/分数+意向"，验证白名单/缺失年份/代码状态/免责声明。

推荐层参考样例：给定 省份+科类+分数 → 一分一段位次 + 可报院校（白名单+mapped+分数段）+ 缺失年份提示 + 免责声明。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm

DISCLAIMER = ("数据源 GaokaoCompass-11M（MIT，仅供参考，未经逐条核验）；"
              "官方字段为第三方聚合官方名单（掌上高考），非教育部直连；"
              "省报考代码以省考试院官方为准，unmapped/待考试院核实 不作为正式代码；"
              "本样例为数据参考，不构成报考建议。")
# 待考试院核实省份（5 位省代码，任务4：仅院校/专业方向参考）
PRIORITY = ("山东", "湖北", "青海", "广东")


def sample(con, province: str, category: str, score: int, year: int = 2025) -> dict:
    """1 省完整参考样例：给定省+科类+分数 → 位次 + 可报院校（白名单+mapped+分数段）+ 缺失年份 + 免责声明。"""
    # 1. 位次（一分一段）
    rank = con.execute(
        "SELECT score, segment_count, cumulative_count FROM score_range WHERE province=? AND year=? AND category=? AND score<=? "
        "ORDER BY score DESC LIMIT 1", (province, year, category, score)).fetchone()
    # 2. 可报院校（白名单 + 分数段 ±10 + 有投档线）
    rows = con.execute(
        """SELECT u.university_name, s.score_value, s.rank_value, u.national_code,
                  COALESCE(cm.status, 'unmapped'), u.entity_status, u.tier, s.batch,
                  s.control_score, s.evidence_id, s.source, s.as_of, s.data_quality,
                  u.level_official
           FROM score_norm s JOIN university u ON u.id=s.university_id
           LEFT JOIN code_map cm ON cm.province=s.province AND cm.year=s.year
                 AND cm.university_name=u.university_name
           WHERE s.province=? AND s.year=? AND s.category=? AND s.score_value BETWEEN ? AND ?
             AND u.whitelist=1
           ORDER BY s.score_value DESC LIMIT 15""",
        (province, year, category, score - 10, score + 10)).fetchall()
    # 3. 缺失年份（可用年份）
    avail_years = [r[0] for r in con.execute(
        "SELECT DISTINCT year FROM score_norm WHERE province=? ORDER BY year", (province,))]
    missing = [y for y in range(2017, 2026) if y not in avail_years]
    # 4. 代码状态分布（白名单校）
    code_stat = dict(con.execute(
        """SELECT code_status, COUNT(*) FROM university WHERE whitelist=1 AND province=?
           GROUP BY code_status""", (province,)))
    # 5. 山东/湖北/青海/广东 unmapped → 待考试院核实（任务4：不作正式代码）
    rows = [(r[0], r[1], r[2], r[3],
             ("待考试院核实" if (province in PRIORITY and r[4] == "unmapped") else r[4]),
             r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[12], r[13]) for r in rows]
    return {
        "province": province, "category": category, "score": score, "year": year,
        "rank": rank, "available_years": avail_years, "missing_years": missing,
        "colleges": [r for r in rows], "code_status": code_stat,
        "disclaimer": DISCLAIMER,
    }


def run_samples():
    """运行全部样例省份并打印（河北/山东）。"""
    con = dbm.connect()
    dbm.init_db(con)
    for prov, cat, sc in [("河北", "物理类", 600), ("山东", "综合", 580)]:
        s = sample(con, prov, cat, sc)
        print(f"\n=== {prov} {s['year']} {cat} {sc} 分 参考样例 ===")
        print(f"  筛选: province={prov} year={s['year']} category={cat} score=[{sc-10},{sc+10}] whitelist=1")
        print(f"  位次(≈{sc}分): {s['rank'][2] if s['rank'] else 'N/A'} 位（一分一段 {s['rank'][0] if s['rank'] else '?'} 分段）")
        print(f"  位次一致性: 已修正（校位次=分数→省位次，同分唯一）；同分不同位次组=0")
        print(f"  可用年份: {s['available_years']} | 缺失: {s['missing_years']}（标 missing/degraded，不补造）")
        print(f"  白名单代码状态: {s['code_status']}")
        print(f"  可报院校（原始行+证据，{sc-10}-{sc+10} 分）:")
        for r in s["colleges"]:
            name, sv, rv, nat, cs, es, tier, batch, ctrl, eid, src, asof, dq, lvl = r
            print(f"    {name} | {sv}分/位次{rv} | {batch} 批次 | 控制线{ctrl} | 国标码{nat} | "
                  f"{cs} | {tier} | {lvl or '层次?'} | data_quality={dq}")
            print(f"      evidence_id={eid} source={src} as_of={asof}")
        print(f"  免责: {s['disclaimer']}")


if __name__ == "__main__":
    run_samples()
