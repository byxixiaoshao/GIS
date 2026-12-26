"""MVP 测试：约束校验 + 冒烟查询 + 分类（读 db/gaokao.db，需先跑 run_mvp）。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import db as dbm, validate  # noqa: E402
from scripts import smoke_query  # noqa: E402

ZH = "河北"


@pytest.fixture(scope="module")
def con():
    c = dbm.connect()
    yield c
    c.close()


def test_schema_init(con):
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert {"score_norm", "major_score_norm", "plan_norm", "score_range",
            "university", "notice", "evidence", "major"} <= tables


def test_validate_no_violation(con):
    import yaml
    cfg = yaml.safe_load(open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yml"), encoding="utf-8"))
    res = validate.validate_all(con, cfg["province_zh"])
    for t, r in res.items():
        assert r.get("bad", 0) == 0, f"{t} 违规: {r}"
        assert r.get("dup", 0) == 0, f"{t} content_hash 重复: {r}"


def test_score_has_data(con):
    n = con.execute("SELECT COUNT(*) FROM score_norm").fetchone()[0]
    assert n > 1000, f"score 行数过少: {n}"


def test_score_all_has_source_fields(con):
    bad = con.execute(
        """SELECT COUNT(*) FROM score_norm WHERE province IS NULL OR year IS NULL
           OR category IS NULL OR batch IS NULL OR source IS NULL
           OR evidence_id IS NULL OR as_of IS NULL""").fetchone()[0]
    assert bad == 0, f"约束1 违规 {bad} 行"


def test_score_degraded_marks(con):
    # 位次空必须标 degraded（约束2）
    bad = con.execute(
        """SELECT COUNT(*) FROM score_norm WHERE rank_value IS NULL AND data_quality!='degraded'"""
    ).fetchone()[0]
    assert bad == 0, f"约束2 违规 {bad} 行"


def test_classify_has_985(con):
    n = con.execute("SELECT COUNT(*) FROM university WHERE is_985=1").fetchone()[0]
    assert n >= 20, f"985 高校过少: {n}"


def test_smoke_univ(con):
    rows = smoke_query.univ_scores(con, "北京大学")
    assert len(rows) > 0


def test_smoke_by_score(con):
    rows = smoke_query.schools_by_score(con, 600, 2025, "物理类")
    assert len(rows) > 0
