#!/usr/bin/env python3
"""参考层 v3 回归测试（用户 2026-12-22 封版）。

锁定 4 项（解锁前置未满足前禁止正式推荐）：
1. unlocked=False + level 含"参考层"（参考层未解锁）。
2. 河北缺专业组字段 → 专业级全部 blocked（冲稳保空 + blocked_warning）。
3. 山东 code_status=待考试院核实（方向参考，不作正式代码）。
4. 展示项必带证据字段（缺项不展示）。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

from ingest import db as dbm  # noqa: E402
from scripts.recommend_reference import recommend  # noqa: E402


def _con():
    con = dbm.connect()
    dbm.init_db(con)
    return con


def test_unlocked_false():
    con = _con()
    r = recommend(con, "山东", 2025, "综合", 580)
    assert r["unlocked"] is False
    assert "参考层" in r["level"]


def test_hebei_major_blocked():
    con = _con()
    r = recommend(con, "河北", 2025, "物理类", 600)
    # 置顶永久阻断警告（缺 major_group）
    assert r.get("blocked_warning")
    assert "major_group" in r["blocked_warning"]["reason"]
    # 专业级全部 blocked（缺专业组字段）→ 冲稳保全空
    for band in ("大冲", "小冲", "稳", "保", "垫"):
        assert len(r["bands"].get(band, [])) == 0
    # 院校线参考存在（仅参考，不作推荐）
    assert r.get("college_lines")


def test_shandong_dai_verify():
    con = _con()
    r = recommend(con, "山东", 2025, "综合", 580)
    items = r["bands"].get("稳", [])
    assert items
    # 山东全部"待考试院核实"（方向参考，不作正式代码）
    assert all(it["code_status"] == "待考试院核实" for it in items)


def test_missing_field_not_displayed():
    con = _con()
    r = recommend(con, "山东", 2025, "综合", 580)
    items = r["bands"].get("稳", [])
    assert items
    # 展示项必带证据字段（缺任一 → blocked_rows，不展示）
    for it in items[:5]:
        assert it["evidence_id"]
        assert it["row_digest"]
        assert it["dataset"]
        assert it["data_year"]
        assert it["fetched_at"]
        assert it["subject_req"]
        assert it["code_status"]
        assert it["batch"]
    # 缺项（证据缺失）进入 blocked_rows（不展示）
    if r.get("blocked_rows"):
        for b in r["blocked_rows"]:
            assert "missing" in b


def test_recent_years_degraded_hebei():
    con = _con()
    r = recommend(con, "河北", 2025, "物理类", 600)
    # 河北近 3 可用年 [2023,2025]（2<3）→ degraded，不正式推荐
    assert r["degraded_recent"] is True
    assert r["missing_years"] == [2024]
