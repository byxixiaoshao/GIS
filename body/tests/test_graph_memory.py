"""经验微图（Graph Memory）离线 pytest 用例。

覆盖（对应 §5 验收清单）：
- 落库合法：save_experience_graph 写入合法 JSON（四字段，json.loads 通过）。
- 非法 JSON 拒绝：invalid_graph:<原因>，不写入、不静默（fail-closed）。
- 检索命中与无命中：get_relevant_graphs 命中 / 空结果不编造 / 空关键词 blocked。
- 注入文本：_format_graph_lesson 可读教训段 + 强约束提示；无命中占位。
- ReflectionAgent：LLM 输出抽取合法图谱 JSON；非法 → None。
- 注册：ALL_AGENTS + ROUTE_RULES 含 ReflectionAgent。
- 页面路由：GET /trade-journal 200（依赖 TestClient，可 import 才跑）。

运行：cd monitor && OMP_NUM_THREADS=1 /root/monitor-venv/bin/python -m pytest tests/test_graph_memory.py -v
"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "..", "finance_macro"))

from body.strategy.sim_trade import trade_engine as te  # noqa: E402
from body.scheduler import agent_tree as at  # noqa: E402
from body._shared import agent_base as ab  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    """每个用例独立的临时 trade.db（trade_engine._conn 调用时读 TRADE_DB）。"""
    path = str(tmp_path / "trade.db")
    monkeypatch.setattr(te, "TRADE_DB", path)
    return path


VALID_GRAPH = {
    "trigger_event": "美国9月核心CPI超预期",
    "transmission_chain": [
        {"node": "核心通胀黏性", "relation": "导致", "target": "美联储降息预期降温"},
        {"node": "降息预期降温", "relation": "推高", "target": "美债实际收益率"},
        {"node": "实际收益率上行", "relation": "利空", "target": "黄金(GC=F)"},
    ],
    "core_lesson": "在核心CPI同比走高时，任何'利空出尽'的反弹逻辑都不可信，坚决做空黄金。",
    "is_hard_rule": True,
}


def test_save_valid_graph(db):
    r = te.save_experience_graph("美国9月核心CPI超预期", VALID_GRAPH)
    assert r["status"] == "ok" and r["id"] > 0
    lst = te.list_experience_graphs(limit=5)
    assert lst["status"] == "ok" and len(lst["graphs"]) == 1
    d = json.loads(lst["graphs"][0]["graph_json"])
    assert d["trigger_event"] and d["transmission_chain"] and d["core_lesson"]


def test_save_invalid_graph_rejected(db):
    # 非法 JSON 字符串
    r = te.save_experience_graph("x", "{not json")
    assert r["status"] == "blocked" and "invalid_graph" in r["reason"]
    # 缺 core_lesson
    bad = {"trigger_event": "t", "transmission_chain": [{"node": "a", "relation": "b", "target": "c"}]}
    r2 = te.save_experience_graph("x", bad)
    assert r2["status"] == "blocked" and "core_lesson" in r2["reason"]
    # 空 transmission_chain
    bad2 = {"trigger_event": "t", "transmission_chain": [], "core_lesson": "l"}
    r3 = te.save_experience_graph("x", bad2)
    assert r3["status"] == "blocked"
    # 均不写入
    assert len(te.list_experience_graphs().get("graphs")) == 0


def test_search_hit_and_miss(db):
    te.save_experience_graph("美国9月核心CPI超预期", VALID_GRAPH)
    hit = te.get_relevant_graphs("核心CPI")
    assert hit["status"] == "ok" and len(hit["graphs"]) >= 1
    miss = te.get_relevant_graphs("完全不存在的关键词xyz")
    assert miss["status"] == "ok" and miss["graphs"] == []  # 不编造
    blocked = te.get_relevant_graphs("")
    assert blocked["status"] == "blocked"  # 空关键词 → blocked


def test_format_graph_lesson(db):
    te.save_experience_graph("美国9月核心CPI超预期", VALID_GRAPH)
    graphs = te.list_experience_graphs().get("graphs")
    txt = at._format_graph_lesson(graphs)
    assert "系统检测到历史相似教训" in txt
    assert "核心CPI" in txt and "强约束" in txt
    assert at._format_graph_lesson([]) == "（无历史图谱命中）"  # 无命中占位，不编造


def test_reflection_json_extract(monkeypatch):
    """ReflectionAgent._generate_graph：抽取 LLM 输出的合法图谱 JSON；非法 → None。"""
    agent = at.ReflectionAgent()
    monkeypatch.setattr(ab, "_chat",
                        lambda system, user, max_tokens=4096: json.dumps(VALID_GRAPH, ensure_ascii=False))
    g = agent._generate_graph("复盘", {"account": {}})
    assert isinstance(g, dict) and g["core_lesson"]
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096: "没有JSON")
    assert agent._generate_graph("复盘", {"account": {}}) is None


def test_registered():
    assert "ReflectionAgent" in at.ALL_AGENTS
    assert any(n == "ReflectionAgent" for n, _ in at.ROUTE_RULES)


def test_trade_journal_route(db):
    """GET /trade-journal 返回 200（不触发 lifespan，避免后台线程拉网络）。"""
    try:
        from fastapi.testclient import TestClient
        from body.external.webui.main import app
    except Exception as e:  # 环境缺依赖 → 跳过，不阻断核心用例
        pytest.skip("webapp.main 不可导入: %s" % e)
    client = TestClient(app)  # 不触发 lifespan（避免后台抓取线程拉网络）
    try:
        r = client.get("/trade-journal")
    finally:
        client.close()
    assert r.status_code == 200
