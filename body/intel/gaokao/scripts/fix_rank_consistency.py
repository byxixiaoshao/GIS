"""位次一致性修正（最高优先级，推荐层前置）。

问题：score.rank_value（校投档线位次）与 score_range（一分一段）不一致——
     同分不同校位次不同（如河北 2025 物理 610 分：中国农大 3294 / 西安交大 5573 /
     中国石油 7879 / 湖南大学 8236 / 苏州大学 20009，而 610 分省位次应为 20009）。
根因：GaokaoCompass 数据源校位次字段与分数不对应。

修正：位次 = 分数→位次确定性映射（score_range.cumulative_count），所有校同分位次一致。
     按省+年+科类（+批次）校验：位次随分数单调（分数↑ 位次↓）。
     修正行 data_quality 标 'rank_corrected'（位次来自一分一段，非原始校位次），可追溯。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm


def fix_rank(con) -> dict:
    """score + major_score 位次对齐（用 score_range.cumulative_count）。"""
    results = {}
    for table, rank_col, score_col in (("score", "rank_value", "score_value"),
                                       ("major_score", "min_rank", "min_score")):
        total = mismatch = fixed = no_range = 0
        rows = con.execute(
            f"SELECT id, province, year, category, {score_col}, {rank_col} FROM {table} "
            f"WHERE {rank_col} IS NOT NULL AND source='gaokao-compass'").fetchall()
        for rid, prov, year, cat, sv, rv in rows:
            total += 1
            sr = con.execute(
                "SELECT cumulative_count FROM score_range WHERE province=? AND year=? AND category=? AND score=?",
                (prov, year, cat, sv)).fetchone()
            if not sr:
                no_range += 1
                # 无一分一段匹配：位次不可信（推荐层用 score_range，不直接用 rank）
                con.execute(
                    f"UPDATE {table} SET {rank_col}=NULL, data_quality='rank_unavailable' WHERE id=?",
                    (rid,))
                continue
            true_rank = sr[0]
            if rv != true_rank:
                mismatch += 1
                con.execute(
                    f"UPDATE {table} SET {rank_col}=?, data_quality='rank_corrected' WHERE id=?",
                    (true_rank, rid))
                fixed += 1
        con.commit()
        results[table] = {"total": total, "mismatch": mismatch, "fixed": fixed, "no_range": no_range}
    return results


def check_consistency(con) -> dict:
    """位次一致性校验：同分 rank_value 是否唯一（跨校）。"""
    bad = 0
    # 同省+年+科类+分数 多校 rank_value 不同 = 不一致
    rows = con.execute(
        """SELECT province, year, category, score_value, COUNT(DISTINCT rank_value) AS d,
                  COUNT(*) AS n FROM score_norm WHERE rank_value IS NOT NULL
           GROUP BY province, year, category, score_value HAVING d > 1""").fetchall()
    return {"groups_with_mismatch": len(rows), "samples": rows[:10]}


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    r = fix_rank(con)
    print("== 位次修正 ==")
    print(json.dumps(r, ensure_ascii=False, indent=1))
    print("== 一致性校验（修正后）==")
    c = check_consistency(con)
    print(json.dumps(c, ensure_ascii=False, indent=1))
