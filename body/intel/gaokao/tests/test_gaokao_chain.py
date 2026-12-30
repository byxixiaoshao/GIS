"""只读联查 + 参考交付模板测试（缺口 fail-closed / 口径 / 特殊批次 / 免责声明 / 不含推荐结论）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # .../gaokao

from scripts.query_chain import query_chain  # noqa: E402
from scripts.reference_template import gen_reference_html  # noqa: E402


def test_school_not_found_blocked():
    """不存在学校 → blocked school_not_found（fail-closed）。"""
    r = query_chain("不存在学校XYZ")
    assert r["status"] == "blocked"
    assert r["reason"] == "school_not_found"


def test_chain_ok_or_blocked_and_caliber():
    """北大河北：status ok/blocked（数据驱动）；unlocked=False；口径齐全。"""
    r = query_chain("北京大学", "河北")
    assert r["status"] in ("ok", "blocked")
    assert r["unlocked"] is False
    assert r["school"]["university_name"] == "北京大学"
    for m in r["majors"]:
        for f in ("province", "year", "category", "batch", "evidence_id", "special_batch",
                  "subject_req", "min_score", "data_quality"):
            assert f in m, f"缺口径字段 {f}"


def test_special_batch_flag():
    """特殊批次单列标识（普通批/提前批等，不混普通批）。"""
    r = query_chain("北京大学")
    batches = {m.get("special_batch") for m in r["majors"]}
    assert batches
    assert any(b in ("普通批", "提前批", "专项", "中外合作", "预科", "民族班") for b in batches)


def test_reference_template_disclaimer_no_recommend():
    """参考模板：参考层未解锁标识 + 不含推荐结论（无冲稳保）。"""
    html = gen_reference_html("北京大学", "河北")
    assert "参考层未解锁" in html
    assert "不构成报考建议" in html
    assert "冲稳保" not in html  # 不含推荐结论
    assert "院校参考表" in html and "专业参考表" in html


def test_reference_template_missing_blocked():
    """缺项 → 参考模板标 blocked（fail-closed，不伪造）。"""
    html = gen_reference_html("不存在学校XYZ")
    assert "school_not_found" in html or "blocked" in html
