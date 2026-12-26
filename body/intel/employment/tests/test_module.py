"""就业情报模块测试：schema / 入库去重 / 检索接口 / 证据完整性。

运行：cd ~/workspace/.就业mod && /root/monitor-venv/bin/python3 -B -m pytest tests/ -v
"""
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_MOD = os.path.dirname(_HERE)
sys.path.insert(0, _MOD)

import pytest

from ingest import db as dbm
from ingest import query as q
from ingest.ingest_common import ingest, valid_date
from ingest.evidence import make_evidence_id, row_digest


@pytest.fixture
def conn(tmp_path):
    return dbm.connect(str(tmp_path / "test.db"))


def test_schema_tables(conn):
    """schema 全表存在。"""
    ts = dbm.tables(conn)
    for t in ("evidence", "policy_events", "industry_trends", "occupation_skills",
              "major_employment", "recruitment_demand", "regional_industry"):
        assert t in ts, "缺表 %s" % t


def test_ingest_dedup(conn):
    """同 evidence_id 去重（重复入库只 1 条）。"""
    row = {"title": "测试政策", "doc_no": "发改测试〔2026〕1号", "publish_date": "2026-01-01",
           "policy_type": "产业", "level": "部委", "region": "全国"}
    r1 = ingest(conn, "policy_events", [dict(row)], "test")
    r2 = ingest(conn, "policy_events", [dict(row)], "test")
    assert r1["inserted"] == 1
    assert r2["skipped_dup"] == 1
    assert dbm.count(conn, "policy_events") == 1


def test_ingest_degraded_no_date(conn):
    """缺 publish_date → degraded（不估算）。"""
    row = {"title": "无日期政策", "policy_type": "就业"}
    r = ingest(conn, "policy_events", [dict(row)], "test")
    assert r["degraded"] == 1
    got = conn.execute("SELECT data_quality FROM policy_events").fetchone()
    assert got["data_quality"] == "degraded"


def test_evidence_fields(conn):
    """每条业务数据带 evidence_id/source/source_url/as_of/status。"""
    row = {"title": "就业政策测试", "source_url": "https://example.gov.cn/a.html",
           "publish_date": "2026-03-01", "policy_type": "就业", "region": "全国"}
    ingest(conn, "policy_events", [dict(row)], "moe")
    ev = conn.execute(
        "SELECT evidence_id, source, source_url, as_of, status, data_quality FROM policy_events").fetchone()
    assert ev["evidence_id"]
    assert ev["source"] == "moe"
    assert ev["source_url"].startswith("http")
    assert ev["as_of"]
    assert ev["status"] == "ok"


def test_search_policy(conn):
    ingest(conn, "policy_events",
           [{"title": "人工智能产业发展行动方案", "publish_date": "2026-02-01",
             "policy_type": "产业", "region": "全国", "industry": "人工智能"}], "ndrc")
    res = q.search_policy(conn, keyword="人工智能")
    assert len(res) == 1
    assert res[0]["industry"] == "人工智能"


def test_search_industry(conn):
    ingest(conn, "industry_trends",
           [{"industry": "新能源", "metric": "太阳能发电增速", "value": 13.4,
             "unit": "%", "publish_date": "2026-12-15"}], "stats")
    res = q.search_industry(conn, industry="新能源")
    assert len(res) == 1
    assert res[0]["value"] == 13.4


def test_valid_date():
    assert valid_date("2026年12月15日") == "2026-12-15"
    assert valid_date("2026-12-15") == "2026-12-15"
    assert valid_date("") is None
    assert valid_date("2026-12") == "2026-12"


def test_evidence_deterministic():
    """evidence_id 确定性（同输入同 ID）。"""
    d1 = row_digest({"a": 1, "b": "x"})
    d2 = row_digest({"b": "x", "a": 1})
    assert d1 == d2
    e1 = make_evidence_id("stats", "industry_trends", d1)
    e2 = make_evidence_id("stats", "industry_trends", d2)
    assert e1 == e2


def test_summary(conn):
    ingest(conn, "policy_events", [{"title": "x", "publish_date": "2026-01-01"}], "ndrc")
    s = q.summary(conn)
    assert s["total"] >= 1
    assert s["tables"]["policy_events"] >= 1


# ---------- v3 收口回归测试（用户 6 点） ----------

def test_mapping_traceability(conn):
    """① occupation_major_map 逐条带 source_url/evidence_id/as_of/mapping_basis（非关键词硬配）。"""
    ingest(conn, "occupation_major_map", [
        {"occupation": "一级建造师", "major": "土木工程", "industry": "建筑",
         "relation_type": "职业→专业", "mapping_basis": "官方职业标准/专业目录",
         "source_url": "https://www.mohrss.gov.cn/xxgk2020/t20240731.html",
         "publish_date": "2025-01-01", "confidence": "high"}], "occupation-map")
    r = conn.execute("SELECT mapping_basis, source_url, evidence_id, as_of FROM occupation_major_map").fetchone()
    assert r and r[0] and r[1] and r[2] and r[3]  # 溯源四要素非空


def test_major_coverage_scope(conn):
    """② major_outcome 去重口径：专业名去重 vs (校,专业)去重，标注样本偏向。"""
    for u, m in [("A大学", "计算机"), ("A大学", "金融"), ("B大学", "计算机"), ("B大学", "临床"), ("C大学", "金融")]:
        ingest(conn, "major_outcome", [
            {"major": m, "university": u, "value": 90.0, "就业率": 90.0,
             "publish_date": "2025-01-01", "period": "2024届"}], "univ")
    cov = q.major_coverage(conn)
    assert cov["去重专业"] == 3          # 专业名去重：计算机/金融/临床
    assert cov["去重(校,专业)"] == 5     # (校,专业)去重
    assert cov["学校"] == 3
    assert cov["样本偏向"]  # 标注 top 校


def test_recruit_major_classify(conn):
    """③ 岗位明细专业覆盖分类：明确专业/不限/大类/无，排除虚高。"""
    for occ in ["软件工程", "金融学类（0203）", "不限专业", None, "新闻学"]:
        ingest(conn, "recruitment_demand", [
            {"category": "岗位明细", "region": "河南", "occupation": occ or "",
             "recruit_type": "省考", "publish_date": "2025-01-01"}], "recruit")
    c = q.recruit_major_classify(conn)
    assert c["岗位明细"] == 5
    assert c["明确专业"] == 2 and c["不限专业"] == 1 and c["专业大类"] == 1 and c["无专业要求"] == 1


def test_recruit_region_bias(conn):
    """③ 岗位明细区域偏差标注（top2 占大头 → 不得全国结论）。"""
    for reg, n in [("河南", 3), ("江苏", 2), ("山东", 1)]:
        for i in range(n):
            ingest(conn, "recruitment_demand", [
                {"category": "岗位明细", "region": reg, "occupation": "软件工程%d" % i,
                 "recruit_type": "省考", "publish_date": "2025-01-01"}], "recruit")
    b = q.recruit_region_bias(conn)
    assert b["省份数"] == 3 and b["top2"] == ["河南", "江苏"]
    assert b["top2占比"] >= 80 and b["note"]


def test_evidence_consistency(conn):
    """④ evidence 与业务行一一对应（无孤儿/残留）。"""
    ingest(conn, "policy_events", [
        {"title": "就业优先", "publish_date": "2026-01-01"}], "ndrc")
    ingest(conn, "policy_events", [
        {"title": "技能人才", "publish_date": "2026-01-02"}], "ndrc")
    biz = conn.execute("SELECT COUNT(*) FROM policy_events").fetchone()[0]
    ev = conn.execute("SELECT COUNT(*) FROM evidence WHERE table_name='policy_events'").fetchone()[0]
    valid = conn.execute("""SELECT COUNT(*) FROM evidence e WHERE e.table_name='policy_events'
                             AND EXISTS(SELECT 1 FROM policy_events b WHERE b.evidence_id=e.evidence_id)""").fetchone()[0]
    assert biz == ev == valid == 2  # 一一对应，无孤儿


def test_recommendation_locked(conn):
    """⑤ 推荐层硬锁定：高校参考层未解锁 → recommendation_allowed=False（联合推荐 blocked）。"""
    g = q.quality_gate(conn)
    assert g["college_reference"]["unlocked"] is False
    assert g["recommendation_allowed"] is False
    assert "blocked" in g["note"]


def test_recruit_clear_major_gate(conn):
    """⑥ 口径备注：recruitment 硬门槛以'明确专业要求'≥50%为准；96.8% 含大类/不限只作辅助；
    明确专业未达50 → 硬门槛未达（ok=False），但因高校参考层未解锁 → recommendation_allowed 仍 False，不阻塞封版。"""
    for occ in ["软件工程", "金融学类（0203）", "不限专业", "新闻学"]:  # 明确 2/4=50%
        ingest(conn, "recruitment_demand", [
            {"category": "岗位明细", "region": "河南", "occupation": occ,
             "recruit_type": "省考", "publish_date": "2025-01-01"}], "recruit")
    g = q.quality_gate(conn)
    assert g["recruitment_demand"]["明确专业要求占比"] <= 50
    assert g["recruitment_demand"]["ok"] is False          # 明确专业未达50 → 硬门槛未达
    assert "只作辅助" in g["recruitment_demand"]["note"]   # 96.8% 只作辅助
    assert g["recommendation_allowed"] is False            # 高校未解锁 → 仍 blocked（不阻塞封版）
