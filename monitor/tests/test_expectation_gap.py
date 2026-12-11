# -*- coding: utf-8 -*-
"""预期差（Expectation Gap）引擎 的离线 pytest 用例（§五）。

分工（Agents propose / Typed code computes，铁律）：
- 宏观日历（华尔街见闻）定「绝对预期差」（forecast vs actual，typed 判定）；
- 新闻文本定「市场情绪偏向」（鹰/鸽 + FedWatch 加息概率，辅助）；
- 任一真值缺失 → blocked（fail-closed，绝不 LLM 填补）；
- 数值（drift_shift/vol_multiplier）由 quant_expectation_gap 映射表硬编码，LLM 不产数值。

必含用例（§5.1）：「美联储如预期加息 25bp」→ 反转警告 + 不单边大跌 + 小幅正 drift；
对照（§5.2）：同一输入在无预期差引擎（基线，LLM 单边利空 shock）时单边大跌，证明引擎生效。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_expectation_gap.py -v
"""
import json

import pytest

import agent_tree as at
import tools_api as t
import macro_data as md

# 事件前单边下跌（近 7 日累计跌 3.6%，全部同向）——供 pre_trend 真值判定
_DOWN_HIST = [("2026-12-0%d" % (i + 1), 3800.0 - 20.0 * i) for i in range(7)]


def test_quant_expectation_gap_mapping():
    """映射表硬编码：meet+down 小幅正（反转），over+down 利空放大，非法 → blocked。"""
    g = json.loads(t.quant_expectation_gap("meet", "down"))
    assert g["status"] == "ok" and g["drift_shift"] == 0.01 and g["vol_multiplier"] == 1.15
    assert g["reversal_warn"] is True and "利空出尽" in g["reversal_reason"]
    g2 = json.loads(t.quant_expectation_gap("over", "down"))
    assert g2["status"] == "ok" and g2["drift_shift"] == -0.02 and g2["vol_multiplier"] == 1.5
    assert g2["reversal_warn"] is False
    g3 = json.loads(t.quant_expectation_gap("meet", "flat"))
    assert g3["status"] == "ok" and g3["drift_shift"] == 0.0 and g3["vol_multiplier"] == 1.0
    # 非法输入 → blocked
    assert json.loads(t.quant_expectation_gap("bad", "down"))["status"] == "blocked"
    assert json.loads(t.quant_expectation_gap("meet", "sideways"))["status"] == "blocked"


def test_pre_trend_from_history():
    """pre_trend 由历史真值判定（7日/3%/80%），非 LLM 臆断。"""
    assert t._pre_trend_from_history(_DOWN_HIST) == "down"
    up = [(d, 3800.0 + 20.0 * i) for i, d in enumerate(["2026-12-0%d" % (i + 1) for i in range(7)])]
    assert t._pre_trend_from_history(up) == "up"
    flat = [(d, 3800.0 + (i % 2)) for i, d in enumerate(["2026-12-0%d" % (i + 1) for i in range(7)])]
    assert t._pre_trend_from_history(flat) == "flat"
    assert t._pre_trend_from_history(_DOWN_HIST[:2]) is None  # 样本不足


def test_expectation_gap_history_driven(monkeypatch):
    """pre_trend 缺省由 get_commodities_history 真值判定（历史注入），非 LLM。"""
    monkeypatch.setattr(t, "get_commodities_history", lambda *a, **k: _DOWN_HIST)
    g = json.loads(t.quant_expectation_gap("meet"))
    assert g["status"] == "ok" and g["pre_trend"] == "down"
    assert g["pre_trend_source"] == "history"
    assert g["drift_shift"] == 0.01 and g["reversal_warn"] is True


def test_consensus_fail_closed(monkeypatch):
    """fail-closed：事件类型非法 / 宏观日历无真值 / 新闻无情绪 → blocked，不 LLM 填补。"""
    r = json.loads(t.get_market_consensus("unknown_event"))
    assert r["status"] == "blocked" and "无共识规则" in r["reason"]
    # 宏观日历环节失败（无 forecast/actual 真值）
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "blocked", "reason": "宏观日历缺真值"})
    monkeypatch.setattr(t, "_consensus_from_news",
                        lambda rule, et, kw: {"status": "ok", "market_bias": "hawkish",
                                              "price_in_pct": 92.0})
    r2 = json.loads(t.get_market_consensus("cpi"))
    assert r2["status"] == "blocked" and "宏观日历" in r2["reason"]
    # 新闻环节失败（无明确情绪/概率）
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "ok", "expected_value": 3.7,
                                          "actual_value": 3.7, "consensus_gap": "meet"})
    monkeypatch.setattr(t, "_consensus_from_news",
                        lambda rule, et, kw: {"status": "blocked", "reason": "新闻未呈现明确情绪"})
    r3 = json.loads(t.get_market_consensus("cpi"))
    assert r3["status"] == "blocked" and "新闻" in r3["reason"]


@pytest.fixture
def _mock_chief_tools(monkeypatch):
    """隔离 _monte_carlo_link 的取价/波动率（真实 monte_carlo 仍跑，确定性）。"""
    monkeypatch.setattr(at.tools, "get_commodities",
                        lambda: json.dumps({"gold": {"price": 3780.0}}))
    monkeypatch.setattr(at.tools, "quant_asset_volatility",
                        lambda *a, **k: json.dumps({"status": "ok", "volatility": 0.012, "n": 100}))
    return at.ChiefAgent()


def test_fed_hike_as_expected_reversal(_mock_chief_tools):
    """§5.1 必含：「美联储如预期加息 25bp」→ 反转警告 + 不单边大跌 + 小幅正 drift。

    consensus（FedWatch 概率 ~92% + 黄金单边下跌 + 新闻"如预期"）经 quant_expectation_gap
    映射（meet+down → drift +0.01），真实 monte_carlo 中位数不显著低于当前价。
    """
    chief = _mock_chief_tools
    results = [{"data": {
        "consensus": {"status": "ok", "consensus_gap": "meet", "expected_value": 4.125,
                      "actual_value": 4.125, "source": "wscn_macro+news",
                      "market_bias": "hawkish", "price_in_pct": 92.0},
        "expectation_gap": {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                            "reversal_warn": True, "reversal_reason": "利空出尽：符合预期 + 事件前单边下跌 → 空头回补",
                            "pre_trend": "down"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    # 三段式（§8）：①预期差 → ②参数修正 → ③整合
    assert "①预期差" in sec and "符合预期" in sec and "利空出尽" in sec
    assert "②参数修正" in sec and "模拟 10000" in sec
    assert "③整合" in sec
    # typed code 覆盖 LLM：drift 为小幅正（+0.01，非 LLM 的 -0.02）
    assert ev["payload"]["event_shock"]["drift_shift"] == 0.01
    assert ev["payload"]["event_shock"]["vol_multiplier"] == 1.15
    # 中位数不显著低于当前价（不单边大跌）
    mc = ev["value"]
    assert mc["median_50pct"] >= 3780.0 * 0.98, \
        "如预期加息应不单边大跌，median=%.2f" % mc["median_50pct"]


def test_ab_control_no_engine(_mock_chief_tools):
    """§5.2 对照：无预期差引擎（基线，LLM 单边利空 shock）→ 单边大跌，证明引擎生效。"""
    chief = _mock_chief_tools
    results = [{"data": {"event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    assert "未获取一致预期" in sec and "不带反转" in sec
    assert ev["value"]["median_50pct"] < 3780.0 * 0.98, \
        "基线（无引擎）应单边大跌，median=%.2f" % ev["value"]["median_50pct"]


# ===================== §十 核心 CPI 一票否决（分域，不混用） =====================

def test_event_domain_separation():
    """§十.2 分域：通胀(cpi/core cpi/pce) vs FOMC(fomc/rate/fed) vs other，互不混用。"""
    for et in ("cpi", "core cpi", "pce"):
        assert t.event_domain(et) == "inflation", et
    for et in ("fomc", "rate", "fed"):
        assert t.event_domain(et) == "fomc", et
    for et in ("nfp", "ppi", "pmi", "", None):
        assert t.event_domain(et) == "other", et


def test_quant_core_cpi_veto_mapping():
    """§十.4 否决映射：仅 core_cpi_up=True 生效，drift 负∈[-0.05,-0.02]、vol∈[1.5,2.0]、
    reversal 强制 False；强度超预期+走高 > 单信号 > 仅趋势；非 True → blocked。"""
    v = json.loads(t.quant_core_cpi_veto({"core_cpi_up": True, "core_gap": "over", "yoy_trend": "up"}))
    assert v["status"] == "ok" and v["drift_shift"] == -0.05 and v["vol_multiplier"] == 2.0
    assert v["reversal_warn"] is False and "一票否决" in v["reversal_reason"]
    v2 = json.loads(t.quant_core_cpi_veto({"core_cpi_up": True, "core_gap": "meet", "yoy_trend": "up"}))
    assert v2["drift_shift"] == -0.04 and v2["vol_multiplier"] == 1.8 and v2["reversal_warn"] is False
    v3 = json.loads(t.quant_core_cpi_veto({"core_cpi_up": True, "core_gap": "over", "yoy_trend": "flat"}))
    assert v3["drift_shift"] == -0.04
    # 边界：drift 不越 [-0.05,-0.02]、vol 不越 [1.5,2.0]
    assert -0.05 <= v["drift_shift"] <= -0.02 and 1.5 <= v["vol_multiplier"] <= 2.0
    # 非 True（False / None / 缺字段）→ blocked（不启用否决）
    assert json.loads(t.quant_core_cpi_veto({"core_cpi_up": False}))["status"] == "blocked"
    assert json.loads(t.quant_core_cpi_veto({"core_cpi_up": None}))["status"] == "blocked"
    assert json.loads(t.quant_core_cpi_veto("garbage"))["status"] == "blocked"


def test_get_core_cpi_status_up(monkeypatch):
    """core_cpi_up=True（同比走高路径）：日历 gap=meet 但 FRED 同比走高 → True（§十 背景场景）。"""
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "ok", "expected_value": 2.9,
                                          "actual_value": 2.9, "consensus_gap": "meet",
                                          "title": "核心CPI同比"})
    monkeypatch.setattr(md, "get_series_full",
                        lambda sid, max_points=40: {"points": [["2026-08-01", 2.763],
                                                                ["2026-09-01", 2.789],
                                                                ["2026-10-01", 2.87],
                                                                ["2026-11-01", 2.927]]})
    st = json.loads(t.get_core_cpi_status())
    assert st["status"] == "ok" and st["core_cpi_up"] is True
    assert st["core_gap"] == "meet" and st["yoy_trend"] == "up"


def test_get_core_cpi_status_fail_closed(monkeypatch):
    """core_cpi_up=None：日历 + FRED 两者真值均缺 → fail-closed（不估算）。"""
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "blocked", "reason": "无核心CPI真值"})
    monkeypatch.setattr(md, "get_series_full", lambda sid, max_points=40: {"points": []})
    st = json.loads(t.get_core_cpi_status())
    assert st["core_cpi_up"] is None and st["core_gap"] is None and st["yoy_trend"] is None


def test_core_cpi_up_vetoes_reversal(_mock_chief_tools, monkeypatch):
    """§十.5 必含：核心CPI上行 + 总体CPI符合 → 否决「利空出尽」反转，维持偏空。

    即使预期差引擎给出 meet+down 反转（drift +0.01），核心CPI up=True → typed 否决覆盖：
    reversal_warn=False、drift 负、报告含「一票否决」且不含「利空出尽」。"""
    chief = _mock_chief_tools
    monkeypatch.setattr(at.tools, "get_core_cpi_status",
                        lambda: json.dumps({"status": "ok", "core_cpi_up": True, "core_gap": "meet",
                                            "yoy_trend": "up", "yoy_latest": 2.927,
                                            "anchors": "日历核心CPI gap=meet；FRED 同比趋势=up(2.927%)"}))
    monkeypatch.setattr(at.tools, "quant_core_cpi_veto",
                        lambda cs: json.dumps({"status": "ok", "core_cpi_up": True,
                                               "drift_shift": -0.04, "vol_multiplier": 1.8,
                                               "reversal_warn": False,
                                               "reversal_reason": "一票否决：同比走高"}))
    results = [{"data": {
        "consensus": {"status": "ok", "event_type": "cpi", "consensus_gap": "meet",
                      "expected_value": 2.9, "actual_value": 2.9, "source": "wscn_macro+news",
                      "market_bias": "hawkish", "price_in_pct": None},
        # 预期差引擎原本判「meet+down → 利空出尽反转」（drift +0.01）
        "expectation_gap": {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                            "reversal_warn": True, "pre_trend": "down"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    assert "一票否决" in sec
    assert "利空出尽" not in sec  # 反转已被压制
    assert ev["payload"]["event_shock"]["drift_shift"] == -0.04   # 偏空（否决覆盖 +0.01）
    assert ev["payload"]["event_shock"]["vol_multiplier"] == 1.8
    assert ev["payload"]["core_cpi_veto"]["reversal_warn"] is False


def test_core_cpi_stable_keeps_reversal(_mock_chief_tools, monkeypatch):
    """§十.5：核心CPI平稳（up=False）+ 总体符合 + 单边趋势 → 保留既有反转（不误伤）。"""
    chief = _mock_chief_tools
    monkeypatch.setattr(at.tools, "get_core_cpi_status",
                        lambda: json.dumps({"status": "ok", "core_cpi_up": False, "core_gap": "meet",
                                            "yoy_trend": "down", "anchors": "FRED 同比趋势=down"}))
    results = [{"data": {
        "consensus": {"status": "ok", "event_type": "cpi", "consensus_gap": "meet",
                      "expected_value": 2.9, "actual_value": 2.9, "source": "wscn_macro+news",
                      "market_bias": "dovish", "price_in_pct": None},
        "expectation_gap": {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                            "reversal_warn": True, "pre_trend": "down",
                            "reversal_reason": "利空出尽：符合预期 + 单边下跌"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    assert "利空出尽" in sec                      # 反转保留
    assert "一票否决" not in sec
    assert ev["payload"]["event_shock"]["drift_shift"] == 0.01   # 未被否决覆写


def test_core_cpi_unknown_fail_closed(_mock_chief_tools, monkeypatch):
    """§十.3 fail-closed：核心CPI真值不可得(up=None) → 不启用否决，也不得「总体符合→反转」。"""
    chief = _mock_chief_tools
    monkeypatch.setattr(at.tools, "get_core_cpi_status",
                        lambda: json.dumps({"status": "blocked", "core_cpi_up": None}))
    results = [{"data": {
        "consensus": {"status": "ok", "event_type": "cpi", "consensus_gap": "meet",
                      "expected_value": 2.9, "actual_value": 2.9, "source": "wscn_macro+news",
                      "market_bias": "hawkish", "price_in_pct": None},
        "expectation_gap": {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                            "reversal_warn": True, "pre_trend": "down"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    assert "fail-closed" in sec or "真值不可得" in sec
    assert "利空出尽" not in sec                # 不回退为反转
    assert ev["payload"]["expectation_gap"]["reversal_warn"] is False
    assert ev["payload"]["event_shock"]["drift_shift"] == 0.0    # 反转漂移中性化


def test_domain_no_cross_mixing(_mock_chief_tools, monkeypatch):
    """§十.2 分域不混用：FOMC 事件走 Price-in 反转（不看核心CPI否决）。"""
    chief = _mock_chief_tools
    monkeypatch.setattr(at.tools, "get_core_cpi_status",
                        lambda: json.dumps({"status": "ok", "core_cpi_up": True}))
    monkeypatch.setattr(at.tools, "quant_core_cpi_veto",
                        lambda cs: json.dumps({"status": "ok", "drift_shift": -0.04,
                                               "vol_multiplier": 1.8, "reversal_warn": False}))
    results = [{"data": {
        "consensus": {"status": "ok", "event_type": "fomc", "consensus_gap": "meet",
                      "expected_value": 4.125, "actual_value": 4.125, "source": "fedwatch"},
        "expectation_gap": {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                            "reversal_warn": True, "pre_trend": "down"},
        "fedwatch": {"status": "ok", "hike_25bp_pct": 94.6, "consensus_gap": "meet"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    # FOMC 分域：Price-in 反转生效，核心CPI 否决不介入
    assert "Price-in" in sec and "利空出尽" in sec
    assert "一票否决" not in sec
    assert ev["payload"]["event_shock"]["drift_shift"] == 0.01   # Price-in 小幅正，非否决负值
    assert ev["payload"]["core_cpi_veto"] is None
