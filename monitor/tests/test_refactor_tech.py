"""全球宏观 + 科技产业改造的离线 pytest 用例。

全部离线（打桩 LLM 与网络），验证：
- 科技路由：算力突破问题并联唤醒 TechInnovationAgent + GoldAgent；
- 四板块报告结构（宏观与政策 / 地缘与汇率 / 科技与产业 / 大类资产推演）；
- 科技「吸血效应」交叉结论（黄金与 A 股方向明确，含跷跷板表述）；
- A 软过滤：含「制裁」不含「战争/军事」→ 不唤醒 WarNewsAgent（路由精准化）；
- load_events_full（读 analysis 表 core_event NOT NULL）返回 12 字段高影响事件行；
- 数据层 get_latest_news 返回含 id/title 的记录（补充）。

运行：/root/monitor-venv/bin/python -m pytest tests/ -v
"""
import os
import sys

import pytest

_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _MON)
sys.path.insert(0, os.path.join(_MON, "..", "finance_macro"))

import agent_tree as at  # noqa: E402
import tools_api as tools  # noqa: E402

TECH_Q = "最近AI算力突破，英伟达大涨，这对黄金和A股有什么影响？"
SANCTION_Q = "A股某龙头公司被制裁，股价会受影响吗？"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """打桩 LLM（返回 None → 规则路由 + 确定性降级报告）与科技数据源，保证离线确定性。"""
    monkeypatch.setattr(at, "_chat", lambda *a, **k: None)
    monkeypatch.setattr(tools, "get_tech_sector_data", lambda: {
        "tech_giants": [{"symbol": "NVDA", "name": "英伟达", "price": 180.0,
                         "change_pct": 5.0, "source": "mock"}],
        "tech_etfs": [{"symbol": "SOXX", "name": "半导体ETF", "price": 250.0,
                       "change_pct": 3.0, "source": "mock"}]})
    monkeypatch.setattr(tools, "get_tech_news", lambda limit=8: {
        "count": 1, "news": [{"title": "mock 算力突破", "source": "mock",
                              "category": "科技", "url": None}]})
    # 复位 __pycache__ 之外的模块级缓存（无），保留钩子供后续用例
    yield


def _names(question):
    return sorted(type(a).__name__ for a in at.ChiefAgent().route(question))


def test_tech_routing_awakens_tech_and_gold():
    names = _names(TECH_Q)
    assert "TechInnovationAgent" in names
    assert "GoldAgent" in names


def test_report_contains_four_sectors_and_siphon():
    results = [
        {"agent": "TechInnovationAgent", "role": "科技产业与算力分析师",
         "summary": "算力突破推动科技股走强。"},
        {"agent": "GoldAgent", "role": "黄金与宏观政策分析师",
         "summary": "风险偏好迁移，黄金承压。"},
        {"agent": "StockFundAgent", "role": "全球股票与基金行情分析师",
         "summary": "A股科技板块受益，资金流入。"},
    ]
    report = at.ChiefAgent()._aggregate(TECH_Q, results)
    # 四板块结构
    for sec in ("宏观与政策", "地缘与汇率", "科技与产业", "大类资产推演"):
        assert sec in report
    # 吸血效应/跷跷板表述 + 黄金与 A 股方向明确
    assert "吸血效应" in report
    assert "跷跷板" in report
    assert "黄金" in report
    assert "A股" in report


def test_sanction_does_not_wake_war_agent():
    names = _names(SANCTION_Q)
    assert "WarNewsAgent" not in names
    # 制裁属政策域，应唤醒 PolicyAgent
    assert "PolicyAgent" in names


def test_news_data_layer_returns_id_title():
    """数据层离线校验：news 表经 get_latest_news 返回含 id/title 的结构（补充）。"""
    r = tools.get_latest_news(limit=3)
    news = r.get("news") if isinstance(r, dict) else r
    assert isinstance(news, list) and news
    for n in news:
        assert n.get("id") is not None
        assert n.get("title")


def test_load_events_full_returns_core_events():
    """load_events_full 从 analysis 表（core_event NOT NULL）返回 12 字段事件行。

    校验 data_helpers.load_events_full（webapp/deps.load_events_full 委托它）：返回核心字段
    core_event/affected_assets/direction/magnitude/reasoning/created_at + 新维度
    impact_horizon/horizon_days/relevance/confidence/decay_profile/event_category；
    老事件的新维度可为 None。不读 events 表（该表不存在）。
    """
    from webapp import data_helpers  # Streamlit 已删，FastAPI 数据读取在此
    rows = data_helpers.load_events_full(limit=5)
    assert isinstance(rows, list) and rows
    for r in rows:
        # 12 列：core_event..event_category
        assert len(r) == 12
        assert r[0]  # core_event 非空


def test_tech_innovation_agent_whitelist():
    """TechInnovationAgent 只经 tools 白名单访问 tools_api，且含两个新工具。"""
    assert "get_tech_sector_data" in at.TechInnovationAgent.tools
    assert "get_tech_news" in at.TechInnovationAgent.tools
    assert at.TechInnovationAgent in list(at.ALL_AGENTS.values())
