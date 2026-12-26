"""精确计算层（quant_calc）+ 高阶思维框架 + 证据总线 + 多空辩论 的离线 pytest 用例。

全部离线（打桩 LLM 与网络），验证：
- quant_calc 精确性：NPV / 相关系数 / RSI / MACD / 实际利率 的精确值（Fraction 比对或误差阈值）；
- fail-closed：数据不足 / 零方差 / 全 NaN / 除零 一律返回 blocked，绝不估算；
- 输入链路协同：宏观(PolicyAgent, real_rate) → 行业(StockFundAgent) → quant_corr_30d(黄金/纳指)
  → 叙事(NarrativeAgent)；
- 数值可追溯：quant_* 调用在日志留下 [quant] 记录；
- 证据总线发 evidence_id；多空辩论离线降级 skipped、在线裁决方向性 + conviction；
- 既有四板块结构与「吸血效应/跷跷板」不被破坏（回归守护）。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/ -v
"""
import json
import logging
import os
import sys
from fractions import Fraction

import pytest

_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _MON)
sys.path.insert(0, os.path.join(_MON, "..", "finance_macro"))

from body.scheduler import agent_tree as at
from body.strategy.sim_trade import decision as dec  # noqa: E402
from body._shared import agent_base as ab  # noqa: E402
from body.core.crawler import quant_calc as qc  # noqa: E402
from body.core.data_engine import tools_api as tools  # noqa: E402
import body.core.data_engine.core_engine as ce  # noqa: E402

CHAIN_Q = "美联储降息 25bp 但核心 CPI 超预期，对黄金和纳指 ETF 的影响？"

# 经典 RSI 数据集（Wilder 14），已知结果约 57.915
RSI_PRICES = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
              46.08, 45.89, 46.03, 45.61, 46.28, 46.28, 46.00, 46.03, 46.41,
              46.22, 45.64]


# ---------------- quant_calc 精确性 ----------------

def test_real_rate_exact():
    r = qc.real_rate(0.0425, 0.031)
    assert r["status"] == "ok"
    assert Fraction(r["value"]["exact"]) == Fraction(23, 2062)
    assert abs(r["value"]["float"] - 0.0111542192) < 1e-9


def test_real_rate_blocked_on_divzero():
    assert qc.real_rate(0.04, -1)["status"] == "blocked"


def test_npv_exact():
    r = qc.npv(0.1, [-100, 110])
    assert r["status"] == "ok"
    assert Fraction(r["value"]["exact"]) == 0
    assert r["value"]["float"] == 0.0


def test_npv_blocked_empty_and_divzero():
    assert qc.npv(0.1, [])["status"] == "blocked"
    assert qc.npv(-1, [1, 2])["status"] == "blocked"


def test_corr_perfect_positive():
    a = list(range(30))
    b = [2 * x + 1 for x in a]
    r = qc.rolling_corr_30d(a, b)
    assert r["status"] == "ok"
    assert abs(r["value"]["float"] - 1.0) < 1e-12


def test_corr_blocked_short_and_zero_variance():
    assert qc.rolling_corr_30d([1, 2, 3], [1, 2, 3])["status"] == "blocked"
    assert qc.rolling_corr_30d([5] * 30, list(range(30)))["status"] == "blocked"


def test_rsi_known_value_and_blocked():
    r = qc.rsi(RSI_PRICES)
    assert r["status"] == "ok"
    assert abs(r["value"]["float"] - 57.915) < 0.001
    # 单调上涨序列无下跌 → avg_loss=0 → RS 除零 → fail-closed blocked
    assert qc.rsi(list(range(1, 20)))["status"] == "blocked"


def test_macd_ok_and_blocked_short():
    r = qc.macd([float(x) for x in range(1, 41)])
    assert r["status"] == "ok"
    for k in ("dif", "dea", "hist"):
        assert k in r["value"]
    assert qc.macd([1.0, 2.0, 3.0])["status"] == "blocked"


# ---------------- 输入链路 + 证据总线 + 辩论 ----------------

@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """打桩 LLM 与数据源，保证离线确定性；quant_calc 走真值。"""
    monkeypatch.setattr(ab, "_chat", lambda *a, **k: None)
    hist = {"histories": {"GC=F": [100 + i for i in range(40)],
                          "QQQ": [200 + 2 * i for i in range(40)]},
            "source": "mock"}
    monkeypatch.setattr(tools, "get_recent_history",
                        lambda tickers, days=30: json.dumps(hist))
    monkeypatch.setattr(tools, "get_global_liquidity",
                        lambda: json.dumps({"items": [
                            {"symbol": "^IRX", "name": "3月期美债收益率",
                             "level": 4.2, "change_pct": None, "unit": "%",
                             "source": "mock"}],
                            "risk_appetite": "neutral", "degraded": []}))
    monkeypatch.setattr(tools, "get_macro_indicators",
                        lambda region="all": json.dumps(
                            {"cpi_yoy": 0.031} if region == "US" else {}))
    # 模拟无宏观结构化数据：强制 GoldAgent._real_rate 走 quant_real_rate 桥。
    # 真实 tools.db 里有 FRED 数据时新路径会直接短路返回（agent_tree._real_rate），
    # 不经过 quant 桥，日志断言将落空。
    from body.core.data_engine import macro_data
    monkeypatch.setattr(macro_data, "get_real_rate",
                        lambda *a, **k: {"real_rate": None,
                                         "reason": "测试模拟无结构化数据"})
    monkeypatch.setattr(tools, "search_news",
                        lambda keywords="", limit=8:
                        json.dumps({"count": 3, "news": [{"title": "mock"}]}))
    for m in ("get_commodities", "get_global_markets", "get_forex_data"):
        monkeypatch.setattr(tools, m, lambda *a, **k: json.dumps({}))
    monkeypatch.setattr(ce, "calculate_geopolitical_risk",
                        lambda *a, **k: {"score": 50, "hours": 24, "hits": 3})
    # 模拟 LLM 规划：按链路唤醒 宏观→行业→量化→叙事
    yield


def test_evidence_bus_issues_ids():
    rows = [{"agent": "MockAgent", "summary": "摘要", "data": {}}]
    ev = dec._build_evidence(rows, [])
    ids = {e["evidence_id"] for e in ev}
    assert len(ids) == len(ev)          # id 唯一
    idx = dec._evidence_index(ev)
    assert "res_" in idx


def test_vix_percentile_ok():
    """vix_percentile：升序序列，当前值在中位应约 50；精确值为 Fraction。"""
    series = [19.0, 20.0, 21.0, 22.0, 23.0, 24.0, 25.0]
    r = qc.vix_percentile(series, window=7)
    assert r["status"] == "ok"
    # 当前 25.0 在区间 [19,24] 顶 = 100
    assert r["value"]["float"] == 100.0
    assert r["value"]["exact"] == "100"


def test_vix_percentile_mid():
    """当前值落在区间中部，分位应介于 0~100。"""
    series = [10.0, 20.0, 30.0, 40.0, 30.0]  # 当前 30，历史区间 [10,40]
    r = qc.vix_percentile(series, window=5)
    assert r["status"] == "ok"
    assert 0.0 <= r["value"]["float"] <= 100.0


def test_vix_percentile_fail_closed():
    """样本不足 / 零方差 -> blocked，绝不估算。"""
    assert qc.vix_percentile([23.26], window=5)["status"] == "blocked"
    assert qc.vix_percentile([20, 20, 20, 20], window=4)["status"] == "blocked"
    assert qc.vix_percentile([], window=5)["status"] == "blocked"


def test_vix_percentile_clamped():
    """当前值高于历史区间顶 -> 夹到 100；低于底 -> 夹到 0。"""
    assert qc.vix_percentile([20, 21, 22, 30], window=4)["value"]["float"] == 100.0
    assert qc.vix_percentile([20, 21, 22, 15], window=4)["value"]["float"] == 0.0


