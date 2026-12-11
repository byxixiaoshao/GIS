# -*- coding: utf-8 -*-
"""GBM 无漂移基准（#3）测试：纯随机 ~50% 上涨概率不得解读为「市场无方向/五五开」。

细则用例：①纯随机→baseline_pct≈50/event_shock_applied=False/报告含「不构成方向判断」；
②有 shock→event_shock_applied=True、方向用叠加后概率；③|baseline_pct-50|>3 时按常规方向（不误伤）。
"""
import json

import agent_tree as at
import tools_api as t

MC_ASSET = "GC=F"
MC_DAYS = 7


def _mock_chief_tools(monkeypatch):
    vol = {"status": "ok", "volatility": 0.012, "n": 120}
    monkeypatch.setattr(at.tools, "get_commodities",
                        lambda *a, **k: json.dumps({"gold": {"price": 3300.0}}, ensure_ascii=False))
    monkeypatch.setattr(at.tools, "quant_asset_volatility",
                        lambda *a, **k: json.dumps(vol, ensure_ascii=False))
    return at.ChiefAgent()


def test_quant_mc_baseline_fields_no_shock():
    r = json.loads(t.quant_monte_carlo(3300.0, 0.012, days=MC_DAYS, simulations=2000))
    assert "baseline_pct" in r and "event_shock_applied" in r
    assert r["event_shock_applied"] is False
    # 纯随机（无漂移/无事件）基准上涨概率≈50%（数学结果，非估计）
    assert abs(r["baseline_pct"] * 100 - 50.0) <= 3.0


def test_quant_mc_baseline_fields_with_shock():
    r = json.loads(t.quant_monte_carlo(3300.0, 0.012, days=MC_DAYS, simulations=2000,
                            event_shock={"prob": 0.9, "drift_shift": -0.02,
                                         "vol_multiplier": 1.5}))
    assert r["event_shock_applied"] is True
    assert r["probability_up"] < r["baseline_pct"]


def test_report_pure_random_no_direction_claim(monkeypatch):
    agent = _mock_chief_tools(monkeypatch)
    report, _ = agent._monte_carlo_link(results=[])
    assert report
    assert "纯随机基准" in report
    assert "不构成方向判断" in report
    # 铁律：禁止把纯随机 ~50% 解读为方向
    assert "市场无方向" not in report
    assert "五五开" not in report


def test_report_with_shock_uses_post_shock_direction(monkeypatch):
    agent = _mock_chief_tools(monkeypatch)
    results = [{"data": {"event_shock": {"prob": 0.9, "drift_shift": -0.02,
                                         "vol_multiplier": 1.5}}}]
    report, _ = agent._monte_carlo_link(results=results)
    assert report
    assert "方向判断基于叠加事件冲击后" in report
    assert "不构成方向判断" not in report


def test_report_baseline_far_from_50_not_mishandled(monkeypatch):
    agent = _mock_chief_tools(monkeypatch)
    # 无 shock 但 baseline 偏离 50%（如偏态 bootstrap）→ 不套「纯随机/不构成方向判断」
    crafted = json.dumps({
        "status": "ok", "probability_up": 0.65, "baseline_pct": 0.65,
        "worst_case_5pct": 3100.0, "median_50pct": 3400.0, "best_case_95pct": 3700.0,
        "sigma_path": [0.012] * (MC_DAYS + 1), "vol_model": "hist",
        "event_shock_applied": False, "current_price": 3300.0, "days": MC_DAYS,
        "chart_path": None}, ensure_ascii=False)
    monkeypatch.setattr(at.tools, "quant_monte_carlo", lambda *a, **k: crafted)
    report, _ = agent._monte_carlo_link(results=[])
    assert report
    assert "不构成方向判断" not in report
    assert "65" in report
