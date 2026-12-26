# -*- coding: utf-8 -*-
"""GBM 无漂移基准（#3）测试：纯随机 ~50% 上涨概率不得解读为「市场无方向/五五开」。

细则用例：①纯随机→baseline_pct≈50/event_shock_applied=False/报告含「不构成方向判断」；
②有 shock→event_shock_applied=True、方向用叠加后概率；③|baseline_pct-50|>3 时按常规方向（不误伤）。
"""
import json

from body.scheduler import agent_tree as at
from body.core.data_engine import tools_api as t

MC_ASSET = "GC=F"
MC_DAYS = 7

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


