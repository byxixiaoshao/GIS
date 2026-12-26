"""冒烟查询：按大学查历年分数线 / 按分数查可报 / 分类标签。

用法：/root/monitor-venv/bin/python -B scripts/smoke_query.py [univ名] [考生分] [年份] [科类]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import db as dbm  # noqa: E402

ZH = "河北"


def univ_scores(con, name, limit=12):
    """按大学查历年分数线（score 表），返回列表。"""
    rows = con.execute(
        """SELECT s.year,s.category,s.batch,u.university_name,s.major_group,s.score_value,s.rank_value,
                  s.control_score,s.data_quality
           FROM score_norm s JOIN university u ON u.id=s.university_id
           WHERE s.province=? AND u.university_name=? ORDER BY s.year DESC LIMIT ?""",
        (ZH, name, limit)).fetchall()
    print(f"\n[1] {name} 历年投档线（河北，{len(rows)} 条）:")
    for r in rows:
        print(f"    {r[0]} {r[1]} {r[2]} {r[3]} 最低分={r[5]} 位次={r[6]} 省控线={r[7]} [{r[8]}]")
    return rows


def schools_by_score(con, score, year, category="物理类", limit=20):
    """按分数查可报院校（白名单+分数段）。"""
    rows = con.execute(
        """SELECT u.university_name,s.major_group,s.score_value,s.rank_value,s.data_quality
           FROM score_norm s JOIN university u ON u.id=s.university_id
           WHERE s.province=? AND s.year=? AND s.category=? AND s.score_value<=?
           ORDER BY s.score_value DESC LIMIT ?""",
        (ZH, year, category, score, limit)).fetchall()
    print(f"\n[2] {year} {category} 考生 {score} 分可报（河北，{len(rows)} 条）:")
    for r in rows:
        print(f"    {r[0]} 专业组{r[1]} 投档线={r[2]} 位次={r[3]} [{r[4]}]")
    return rows


def classify_query(con, limit=15):
    """分类标签查询（各 tag 计数）。"""
    rows = con.execute(
        """SELECT university_name,province,nature,is_985,is_211,tag_source
           FROM university WHERE is_985=1 OR is_211=1 ORDER BY is_985 DESC, is_211 DESC LIMIT ?""",
        (limit,)).fetchall()
    print(f"\n[3] 985/211 高校分类（{len(rows)} 条）:")
    for r in rows:
        print(f"    {r[0]} [{r[1]}] {r[2]} 985={r[3]} 211={r[4]} src={r[5]}")
    return rows


if __name__ == "__main__":
    con = dbm.connect()
    name = sys.argv[1] if len(sys.argv) > 1 else "北京大学"
    score = int(sys.argv[2]) if len(sys.argv) > 2 else 600
    year = int(sys.argv[3]) if len(sys.argv) > 3 else 2025
    category = sys.argv[4] if len(sys.argv) > 4 else "物理类"
    univ_scores(con, name)
    schools_by_score(con, score, year, category)
    classify_query(con)
