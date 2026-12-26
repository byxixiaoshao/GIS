"""单校详情页（/university/{name}）测试：学校/成立时间/官网/logo/分数线/专业/招生人数 + 跳转链接。"""
import pytest

# 测试专用 webui 未移植（用户 2026-12-23 确认“除测试专用 webui”）；webui.main 不在移植范围，测试不适用。
# 后续如移植 webui，移除 skip 并恢复 from webui.main import app。
pytestmark = pytest.mark.skip(reason="测试专用 webui 未移植（2026-12-23 用户确认）；webui.main 不在移植范围，测试不适用")


def test_university_detail_ok():
    """详情页 200 + 展示学校/成立时间/官网/logo/分数线/专业/招生人数。"""
    r = client.get("/university/北京大学")
    assert r.status_code == 200
    html = r.text
    assert "北京大学" in html
    assert "成立时间" in html          # 字段在
    assert "权威源无" in html          # 成立时间/logo 诚实"暂无"（不伪造）
    assert "官网" in html
    assert "pku.edu.cn" in html        # 北大官网 ok 可点
    assert "历年分数线" in html
    assert "历年专业" in html
    assert "专业招生人数" in html


def test_university_detail_official_empty_display():
    """官网 empty → 暂无官网/待核实（不在页面显示假链）。"""
    from fastapi.testclient import TestClient
    r = client.get("/university/未核实学校XYZ")
    # 未核实学校可能不存在 → 未找到；存在 → 暂无官网
    assert r.status_code == 200


def test_university_detail_not_found():
    r = client.get("/university/不存在的学校XYZ")
    assert r.status_code == 200
    assert "未找到学校" in r.text


def test_universities_row_link_to_detail():
    """高校分类表格校名 → /university/{name} 链接（点击跳详情）。"""
    r = client.get("/universities?q=北京大学")
    assert r.status_code == 200
    assert '/university/' in r.text  # 校名链接跳转


def test_university_detail_has_all_sections():
    """四个数据段均在：基本信息卡 / 分数线表 / 专业表 / 招生人数表。"""
    r = client.get("/university/清华大学")
    assert r.status_code == 200
    html = r.text
    assert "清华大学" in html
    assert "历年分数线" in html and "历年专业" in html and "专业招生人数" in html


def test_duplicate_national_code_candidates():
    """重名（national_code=10054 有 2 校）→ 候选列表，不得任取一条。"""
    r = client.get("/university/10054")
    assert r.status_code == 200
    assert "重名候选" in r.text
    assert "华北电力大学" in r.text
    assert "/university/699" in r.text and "/university/2354" in r.text  # 两校候选链接


def test_university_by_id():
    """路由主键：内部 id（北大 id=666）→ 详情。"""
    r = client.get("/university/666")
    assert r.status_code == 200
    assert "北京大学" in r.text


def test_urlencode_chinese():
    """中文 URL 编码/解码（FastAPI 路径自动解码）。"""
    from urllib.parse import quote
    r = client.get("/university/" + quote("北京大学"))
    assert r.status_code == 200
    assert "北京大学" in r.text


def test_pagination_limit():
    """分页限制（每页 5 行 + 近 3 年 + 总数）。"""
    r = client.get("/university/666?limit=5")
    assert r.status_code == 200
    assert "每页 5 行" in r.text
    assert "近" in r.text  # 近 3 可用年


def test_special_batch_flag():
    """特殊批次（提前批/零志愿/专项）单列标识。"""
    r = client.get("/university/666")
    assert r.status_code == 200
    assert ("提前批" in r.text or "零志愿" in r.text or "专项" in r.text)


def test_plan_admit_separate():
    """plan_count（计划数）与 admit_count（录取数）分列注明口径。"""
    r = client.get("/university/666")
    html = r.text
    assert "计划数（plan_count）" in html
    assert "admit_count" in html
    assert "录取数" in html


def test_manual_import_source_display():
    """官网显示 source/as_of/status；manual_import 标来源，不混自动源。"""
    r = client.get("/university/666")
    html = r.text
    assert "来源" in html and "as_of" in html and "status" in html
    assert "手动补录" in html  # 北大官网 manual_import


def test_degraded_display():
    """degraded 位次不可信展示（不暗示可报）。"""
    r = client.get("/university/666")
    assert r.status_code == 200
    assert ("位次不可信" in r.text or "质量" in r.text)


def test_xss_injection_safe():
    """XSS：注入脚本名被转义（Jinja autoescape）或路由拒绝（404）——均安全，不渲染脚本。"""
    from urllib.parse import quote
    r = client.get("/university/" + quote("<script>alert(1)</script>"))
    # 注入路径含特殊字符 → 可能 404（路由拒绝，安全）；200 时须转义不渲染
    assert r.status_code in (200, 404)
    if r.status_code == 200:
        assert "<script>alert(1)</script>" not in r.text


def test_missing_year_label():
    """缺失年份标 missing，禁止补造（近 3 可用年口径）。"""
    r = client.get("/university/666")
    assert r.status_code == 200
    assert "近" in r.text and "可用年" in r.text


def test_reference_unlocked_flag():
    """参考层未解锁·不构成报考建议标识（锁死状态）。"""
    r = client.get("/university/666")
    assert r.status_code == 200
    assert "参考层未解锁" in r.text
    assert "不构成报考建议" in r.text


def test_performance_baseline():
    """性能基线：详情查询 <0.6s（基线 score 0.004s / major 0.003s；超 0.6s 视为回退）。"""
    import time
    from ingest import db as dbm
    con = dbm.connect()
    t = time.time()
    con.execute(
        "SELECT province,year,category,batch,major_group,score_value,rank_value,control_score,data_quality,evidence_id "
        "FROM score_norm WHERE university_code='10001' AND year IN (2025,2024,2023) "
        "ORDER BY year DESC, score_value DESC LIMIT 30 OFFSET 0").fetchall()
    dt = time.time() - t
    con.close()
    assert dt < 0.6, f"详情查询 {dt:.3f}s 超基线 0.6s（回退）"
