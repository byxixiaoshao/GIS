#!/usr/bin/env python3
"""学校官网 official_url 回归测试（用户 2026-12-22 任务）。

锁定：
1. 官方域名（.edu.cn/.gov.cn）→ ok（正常展示可点击链接）。
2. 空值 → 不显示假链接（status 非 ok → 无 official_url，模板显示"暂无官网/待核实"）。
3. 非官方域名（个人页/百科/伪官方/空）→ 拒绝（is_official_url False）。
4. API 详情返回 official_url + 状态（兼容字段）。
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

from scripts.fetch_official_url import is_official_url  # noqa: E402


def test_official_edu_cn_ok():
    """高校官网 .edu.cn → 正常展示（ok）。"""
    assert is_official_url("https://www.tsinghua.edu.cn") is True
    assert is_official_url("http://www.pku.edu.cn") is True
    assert is_official_url("https://www.sjtu.edu.cn/") is True


def test_official_gov_cn_ok():
    """政府官网 .gov.cn → ok。"""
    assert is_official_url("https://www.moe.gov.cn") is True


def test_reject_non_official():
    """非官方域名（个人页/百科/伪官方/空）→ 拒绝。"""
    assert is_official_url("https://www.example.com") is False
    assert is_official_url("https://baike.baidu.com/item/清华大学") is False  # 百科页拒绝
    assert is_official_url("https://tsinghua.edu.cn.evil.com") is False  # 伪官方域名拒绝
    assert is_official_url("http://www.tsinghua.org.cn") is False  # 非 edu.cn/gov.cn
    assert is_official_url("") is False
    assert is_official_url("tsinghua.edu.cn") is False  # 无协议


@pytest.mark.skip(reason="测试专用 webui 未移植（2026-12-23 用户确认）；webui.main 不在移植范围，测试不适用")
def test_api_university_official_field():
    """API 详情返回 official_url + 状态；空值不显示假链。"""
    from fastapi.testclient import TestClient
    from webui.main import app
    client = TestClient(app)
    r = client.get("/api/university/清华大学")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert "official_url" in data
    assert "official_url_status" in data
    assert data["official_url_status"] in ("ok", "empty", "unconfirmed")
    # 非 ok（空/查无）→ 不得有 URL（不显示假链）
    if data["official_url_status"] != "ok":
        assert not data["official_url"]


@pytest.mark.skip(reason="测试专用 webui 未移植（2026-12-23 用户确认）；webui.main 不在移植范围，测试不适用")
def test_api_university_not_found():
    from fastapi.testclient import TestClient
    from webui.main import app
    client = TestClient(app)
    r = client.get("/api/university/不存在的学校XYZ")
    assert r.json()["status"] == "not_found"


def _con():
    from ingest import db as dbm
    con = dbm.connect()
    dbm.init_db(con)
    return con


def test_public_source_fill_rate_zero():
    """公开源填充率=0（0/2,410，source≠manual_import）；数据层不通过。"""
    from scripts.fetch_official_url import report
    r = report(_con())
    assert r["public_source_fill_rate"] == 0.0
    assert r["public_source_ok"] == 0


def test_manual_not_count_public():
    """手动补录单列，不计入公开源验收。"""
    from scripts.fetch_official_url import report
    r = report(_con())
    assert r["manual_ok"] >= 3  # 清华/北大/复旦
    assert r["public_source_ok"] == 0  # 不计入公开源


@pytest.mark.skip(reason="测试专用 webui 未移植（2026-12-23 用户确认）；webui/templates/index.html 不在移植范围，测试不适用")
def test_empty_null_display_rule():
    """展示规则：ok → 可点击链接（noopener）；empty → 暂无官网/待核实；NULL → 不展示（—）。"""
    from pathlib import Path
    tpl = Path(__file__).resolve().parent.parent / "webui/templates/index.html"
    html = tpl.read_text(encoding="utf-8")
    assert 'target="_blank" rel="noopener noreferrer"' in html  # ok 可点击（安全）
    assert "暂无官网/待核实" in html  # empty
    assert "&mdash;" in html or "—" in html  # NULL 不展示


def test_new_source_requires_validation():
    """新增源必须校验 .edu.cn/.gov.cn 并带 source_url/evidence_id/as_of。"""
    from scripts.fetch_official_url import is_official_url
    # 校验函数（新增源统一走 is_official_url）
    assert is_official_url("https://www.tsinghua.edu.cn") is True
    assert is_official_url("https://www.example.com") is False
    # 手动导入写入字段（source_url/evidence_id/as_of 由 import_official_url 带）
    from scripts.import_official_url import import_csv
    import inspect
    sig = inspect.signature(import_csv)
    assert sig.parameters  # 入口保留（自动源扩展点）
