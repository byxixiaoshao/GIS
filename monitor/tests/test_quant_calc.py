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

import agent_tree as at  # noqa: E402
import quant_calc as qc  # noqa: E402
import tools_api as tools  # noqa: E402
import core_engine as ce  # noqa: E402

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
    monkeypatch.setattr(at, "_chat", lambda *a, **k: None)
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
    import macro_data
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
    monkeypatch.setattr(
        at.ChiefAgent, "_llm_route",
        lambda self, instr: [at.PolicyAgent(), at.StockFundAgent(),
                             at.GoldAgent(), at.NarrativeAgent()])
    yield


def test_chain_routes_macro_industry_quant_narrative():
    out = at.ChiefAgent().run(CHAIN_Q)
    assert "PolicyAgent" in out["agents_used"]      # 宏观（利率/实际利率）
    assert "StockFundAgent" in out["agents_used"]    # 行业（纳指 ETF）
    assert "NarrativeAgent" in out["agents_used"]    # 叙事（长线资金）
    # 量化工具：黄金/纳指相关性
    assert any(c["tool"] == "quant_corr_30d" for c in out["quant_calls"])


def test_quant_traceable_in_logs(caplog):
    with caplog.at_level(logging.INFO):
        out = at.ChiefAgent().run(CHAIN_Q)
    assert "[quant] call quant_corr_30d" in caplog.text
    assert "[quant] call quant_real_rate" in caplog.text
    # 报告层拿到的相关性真值来自工具，而非编造
    corr = [c for c in out["quant_calls"] if c["tool"] == "quant_corr_30d"][0]
    assert corr["status"] == "ok"
    assert abs(corr["value"]["float"] - 1.0) < 1e-12


def test_evidence_bus_issues_ids():
    out = at.ChiefAgent().run(CHAIN_Q)
    ids = {e["evidence_id"] for e in out["evidence"]}
    assert len(ids) == len(out["evidence"])          # id 唯一
    assert any(e.get("deterministic") for e in out["evidence"])  # 量化证据在册
    # 报告生成时把证据索引喂给 LLM（离线走规则降级，但索引已构建）
    idx = at.ChiefAgent()._evidence_index(out["evidence"])
    assert "quant_" in idx


def test_debate_skips_offline_and_reports():
    out = at.ChiefAgent().run(CHAIN_Q, debate=True)
    assert out["debate"]["status"] == "skipped"
    assert "多空辩论" in out["report"]


def test_debate_verdict_when_llm_available(monkeypatch):
    def fake_chat(system, user, max_tokens=1024, **k):
        if "多头分析师" in system:
            return "看多：相关性高[quant_a]。"
        if "空头分析师" in system:
            return "看空：避险转向[quant_b]。"
        if "裁判" in system:
            return ('{"direction":"neutral","conviction":"medium",'
                    '"reason":"证据不足","cited_evidence_ids":["quant_a"]}')
        return None
    monkeypatch.setattr(at, "_chat", fake_chat)
    out = at.ChiefAgent().run(CHAIN_Q, debate=True)
    v = out["debate"]["verdict"]
    assert out["debate"]["status"] == "ok"
    assert v["direction"] == "neutral"
    assert v["conviction"] == "medium"
    assert "多空辩论裁决" in out["report"]


def test_four_sectors_and_siphon_preserved():
    """回归守护：四板块结构 + 科技吸血效应/跷跷板 不被新代码破坏。"""
    results = [
        {"agent": "TechInnovationAgent", "role": "科技产业与算力分析师",
         "summary": "算力突破推动科技股走强。"},
        {"agent": "GoldAgent", "role": "黄金与宏观政策分析师",
         "summary": "风险偏好迁移，黄金承压。"},
        {"agent": "StockFundAgent", "role": "全球股票与基金行情分析师",
         "summary": "A股科技板块受益，资金流入。"},
    ]
    report = at.ChiefAgent()._aggregate(CHAIN_Q, results)
    for sec in ("宏观与政策", "地缘与汇率", "科技与产业", "大类资产推演"):
        assert sec in report
    assert "吸血效应" in report
    assert "跷跷板" in report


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


def test_report_sectors_include_factor_agents():
    """规则降级报告：宏观因子 Agent 结论应被归置进对应板块，不丢失。"""
    results = [
        {"agent": "MacroAgent", "role": "宏观数据因子分析师",
         "summary": "CPI 同比 4.081% 粘性。"},
        {"agent": "VolatilityAgent", "role": "波动率因子分析师",
         "summary": "VIX 23.26，分位 41.7%。"},
        {"agent": "LiquidityAgent", "role": "流动性因子分析师",
         "summary": "DXY 104.78，risk-on。"},
    ]
    report = at.ChiefAgent()._sector_report(results)
    assert "CPI 同比 4.081%" in report
    assert "VIX 23.26" in report
    assert "DXY 104.78" in report
    # 三因子结论都应进入各自板块文本（宏观/大类资产/地缘）
    assert "宏观与政策" in report
    assert "大类资产推演" in report
    assert "地缘与汇率" in report
