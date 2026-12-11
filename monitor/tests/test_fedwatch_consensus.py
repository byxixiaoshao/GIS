# -*- coding: utf-8 -*-
"""CME FedWatch 接入（§九）的离线 pytest 用例。

验收（§9.5）：
- 缓存命中返回（无网络请求，二次不抓 CME）；
- price_in_pct ≈ hike_25bp_pct；
- 抓取失败（403/超时）→ 降级宏观日历（wscn_macro 判 gap）；
- Price-in（hike>90% + meet）→ 强制反转 + 三段式 + 利空出尽；
- fail-closed：抓取与降级全失败 → blocked（不 LLM 填补）。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_fedwatch_consensus.py -v
"""
import json

import pytest

import agent_tree as at
import tools_api as t


def _clear_cache():
    conn = t.get_conn()
    try:
        conn.execute("DELETE FROM cache WHERE key=?", (t._FEDWATCH_CACHE_KEY,))
        conn.commit()
    finally:
        conn.close()


def test_fedwatch_cache_hit_no_network(monkeypatch):
    """§9.5：缓存命中直接返回（绝不请求 CME）。"""
    _clear_cache()
    t._consensus_cache_set(t._FEDWATCH_CACHE_KEY,
                           {"status": "ok", "source": "fedwatch",
                            "hike_25bp_pct": 74.6, "hold_pct": 25.4,
                            "next_meeting_date": "27 1月 2027"})
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: (_ for _ in ()).throw(RuntimeError("缓存命中不应抓取 CME")))
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "ok" and r["source"] == "fedwatch"
    assert r["hike_25bp_pct"] == 74.6
    assert "_cache_ts" in r


def test_fedwatch_pricein_equals_hike(monkeypatch):
    """§9.5：price_in_pct ≈ hike_25bp_pct（首次出站成功时）。"""
    _clear_cache()
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: {"next_meeting_date": "27 1月 2027", "hike_25bp_pct": 92.5,
                                 "hold_pct": 6.0, "current_target": "400-425",
                                 "data_as_of": "9 12月 2026"})
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "ok" and r["source"] == "fedwatch"
    assert abs(r["price_in_pct"] - r["hike_25bp_pct"]) < 1e-9
    assert r["hike_25bp_pct"] == 92.5
    assert r["next_meeting_date"] == "27 1月 2027"


def test_fedwatch_fallback_on_fetch_fail(monkeypatch):
    """§9.5.3：抓取失败（403/超时）→ 降级宏观日历（wscn_macro 判 gap，fail-safe）。"""
    _clear_cache()
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: (_ for _ in ()).throw(RuntimeError("403 Forbidden")))
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "ok", "expected_value": 4.125,
                                          "actual_value": 4.125, "consensus_gap": "meet",
                                          "title": "FOMC利率决策(下限)、FOMC利率决策(上限)"})
    # 降级不请求 CME；只走宏观日历
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "ok" and r["source"] == "wscn_macro"
    assert r["consensus_gap"] == "meet" and r["fallback"] == "fedwatch_unavailable"
    assert r["expected_value"] == 4.125 and r["actual_value"] == 4.125


def test_fedwatch_fail_closed_all_fail(monkeypatch):
    """§9.5：抓取与降级全失败 → blocked（绝不 LLM 填补）。"""
    _clear_cache()
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "blocked", "reason": "宏观日历不可得"})
    monkeypatch.setattr("macro_data.get_macro_calendar",
                        lambda *a, **k: {"events": []})
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "blocked" and "均不可得" in r["reason"]


@pytest.fixture
def _mock_chief_tools(monkeypatch):
    monkeypatch.setattr(at.tools, "get_commodities",
                        lambda: json.dumps({"gold": {"price": 3780.0}}))
    monkeypatch.setattr(at.tools, "quant_asset_volatility",
                        lambda *a, **k: json.dumps({"status": "ok", "volatility": 0.012, "n": 100}))
    return at.ChiefAgent()


def test_fedwatch_pricein_forced_reversal(_mock_chief_tools):
    """§9.5.4：Price-in（hike>90% + meet）→ 强制反转 + 三段式 + 利空出尽。"""
    chief = _mock_chief_tools
    results = [{"data": {
        "fedwatch": {"status": "ok", "hike_25bp_pct": 95.0, "consensus_gap": "meet",
                     "price_in_pct": 95.0, "source": "fedwatch"},
        "consensus": {"status": "ok", "consensus_gap": "meet", "expected_value": 4.125,
                      "actual_value": 4.125, "source": "wscn_macro+news"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.03, "vol_multiplier": 1.6}}}]
    sec, ev = chief._monte_carlo_link(results)
    assert "①预期差" in sec and "②参数修正" in sec and "③整合" in sec
    assert "Price-in" in sec and "利空出尽" in sec
    assert "CME FedWatch" in sec and "95.0%" in sec
    assert ev["payload"]["event_shock"]["drift_shift"] == 0.01  # 强制反转（小幅正）
    mc = ev["value"]
    assert mc["median_50pct"] >= 3780.0 * 0.98  # 不单边大跌


def test_fedwatch_no_pricein_below_90(_mock_chief_tools):
    """§9.5：hike<90%（当前实测 74.6%）→ 不强制反转，但按概率普遍加权折减剩余冲击。"""
    chief = _mock_chief_tools
    results = [{"data": {
        "fedwatch": {"status": "ok", "hike_25bp_pct": 74.6, "source": "fedwatch"},
        "consensus": {"status": "ok", "consensus_gap": "meet", "expected_value": 4.125,
                      "actual_value": 4.125, "source": "wscn_macro+news"},
        "expectation_gap": {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                            "reversal_warn": True, "reversal_reason": "利空出尽", "pre_trend": "down"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    assert "Price-in" not in sec
    # 部分计价折减：0.01 * (1 - 0.746) = 0.00254（非阈值也体现“市场已部分计价”）
    assert abs(ev["payload"]["event_shock"]["drift_shift"] - 0.01 * 0.254) < 1e-4
    assert "74.6%" in sec and "部分计价" in sec and "折减" in sec


def test_fedwatch_probability_weighting(_mock_chief_tools):
    """概率普遍加权（用户确认）：非阈值时按计价程度折减剩余冲击 + 事件概率下限=计价概率。"""
    chief = _mock_chief_tools
    # 利空 eg（-0.02）+ hike 74.6% → drift=-0.02*0.254=-0.00508；prob=max(0.9, 0.746)=0.9
    results = [{"data": {
        "fedwatch": {"status": "ok", "hike_25bp_pct": 74.6, "source": "fedwatch"},
        "consensus": {"status": "ok", "consensus_gap": "meet", "expected_value": 4.125,
                      "actual_value": 4.125, "source": "wscn_macro+news"},
        "expectation_gap": {"status": "ok", "drift_shift": -0.02, "vol_multiplier": 1.5,
                            "reversal_warn": False, "pre_trend": "down"},
        "event_shock": {"prob": 0.9, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    sec, ev = chief._monte_carlo_link(results)
    sh = ev["payload"]["event_shock"]
    assert abs(sh["drift_shift"] - (-0.02 * 0.254)) < 1e-4, sh["drift_shift"]
    assert sh["prob"] == 0.9  # max(0.9, 0.746)
    assert "部分计价" in sec
    # prob 下限：事件概率低于计价概率时被抬到计价概率
    results2 = [{"data": {
        "fedwatch": {"status": "ok", "hike_25bp_pct": 74.6, "source": "fedwatch"},
        "consensus": {"status": "ok", "consensus_gap": "meet", "expected_value": 4.125,
                      "actual_value": 4.125, "source": "wscn_macro+news"},
        "expectation_gap": {"status": "ok", "drift_shift": -0.02, "vol_multiplier": 1.5,
                            "reversal_warn": False, "pre_trend": "down"},
        "event_shock": {"prob": 0.5, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    _, ev2 = chief._monte_carlo_link(results2)
    assert ev2["payload"]["event_shock"]["prob"] == 0.746  # 抬到计价概率
    # 无 fedwatch → 不折减、不抬
    results3 = [{"data": {
        "consensus": {"status": "ok", "consensus_gap": "meet", "expected_value": 4.125,
                      "actual_value": 4.125, "source": "wscn_macro+news"},
        "expectation_gap": {"status": "ok", "drift_shift": -0.02, "vol_multiplier": 1.5,
                            "reversal_warn": False, "pre_trend": "down"},
        "event_shock": {"prob": 0.5, "drift_shift": -0.02, "vol_multiplier": 1.5}}}]
    _, ev3 = chief._monte_carlo_link(results3)
    sh3 = ev3["payload"]["event_shock"]
    assert sh3["drift_shift"] == -0.02 and sh3["prob"] == 0.5
    assert "部分计价" not in ev3["value"] and "折减" not in str(ev3)
    print("OK")
