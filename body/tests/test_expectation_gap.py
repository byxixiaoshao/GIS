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

from body.scheduler import agent_tree as at
from body.core.data_engine import tools_api as t
from body.core.data_engine import macro_data as md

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


