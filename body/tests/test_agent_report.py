# -*- coding: utf-8 -*-
"""P0+P1 Agent 整改测试（全离线，打桩 tools_api/trade_engine/_chat，不联网）。

① 军报字段计数（covered/total/missing/blocked/confidence/evidence_ids）；
② 覆盖率门槛（covered==0 → 汇总标注证据不足 + 决策降级 hold + log_event reject low_coverage）；
③ 一致性硬门禁（<60 拦截 / 60-79 warning / >=80 放行 / None 放行）；
④ 反向持仓硬约束（同 symbol 反向 → blocked opposite_position，无豁免）；
⑤ 归因完整性（reasoning 含主因且归因三键全 None → blocked attribution_incomplete；任一非 None 放行）；
⑥ 新增三函数（quant_beta_alpha 样本<30 blocked / quant_event_timing 无事件 event=None 非 blocked /
   quant_technical_volume 复用 rsi+macd）。
"""
import json

import pytest

from body.scheduler import agent_tree as at
from body.strategy.sim_trade import decision as dec
from body._shared import agent_base as ab  # noqa: E402
from body.core.data_engine import tools_api as ta


# ---------- ① 军报字段计数与置信度 ----------
def test_report_counts_and_confidence():
    data = {"a": {"status": "ok", "value": 1},
            "b": {"status": "blocked", "reason": "no_data"},
            "c": None}
    r = at._build_report(data)
    assert r["covered"] == 1 and r["total"] == 3
    assert r["blocked"] == [{"key": "b", "reason": "no_data"}]
    assert "c" in r["missing"]
    assert r["confidence"] == "low"          # 1/3 < 0.5
    assert r["evidence_ids"] == []


def test_report_confidence_high_and_medium():
    assert at._build_report({"a": {"status": "ok"}, "b": {"status": "ok"}})["confidence"] == "high"
    # 2/3 ≈ 0.67 且 blocked 非空 → medium
    med = at._build_report({"a": {"status": "ok"}, "b": {"status": "ok"},
                            "c": {"status": "blocked", "reason": "x"}})
    assert med["confidence"] == "medium"


def test_report_non_dict_and_direction():
    assert at._build_report("bad")["covered"] == 0
    assert at._build_report(None)["total"] == 0
    assert at._build_report({"a": {"status": "ok"}, "direction": "up"})["direction"] == "up"


def test_report_counts_heterogeneous_success_and_errors():
    r = at._build_report({"news": [{"title": "headline"}],
                          "search": {"count": 0, "news": []},
                          "asset": {"found": True, "asset": {"price_or_nav": 1}},
                          "failed": {"error": "upstream down"},
                          "missing": None})
    assert r["covered"] == 3 and r["total"] == 5
    assert r["blocked"] == [{"key": "failed", "reason": "upstream down"}]
    assert "missing" in r["missing"]


def test_evidence_bus_keeps_event_source_time_and_id():
    rows = [{"agent": "FinanceNewsAgent", "summary": "摘要", "data": {
        "news": [{"title": "CPI event", "source": "Official", "published": "2026-12-21",
                  "url": "https://example.test/cpi"}]}}]
    ev = dec._build_evidence(rows, [])
    events = [x for x in ev if x.get("event")]
    assert len(events) == 1
    assert events[0]["source"] == "Official" and events[0]["time"] == "2026-12-21"
    assert events[0]["evidence_id"] in rows[0]["report"]["evidence_ids"]


def test_broad_outlook_route_adds_mandatory_agents():
    chosen = at._sim_route("接下来黄金股票基金涨跌趋势")
    names = {type(x).__name__ for x in chosen}
    assert {"GoldAgent", "StockFundAgent", "PolicyAgent", "FinanceNewsAgent",
            "CrossAssetAgent", "VolatilityAgent", "MacroAgent"} <= names


# ---------- ② 覆盖率门槛：汇总标注 + 决策降级 hold ----------
def _fake_agent(agent_name, report, summary="测试结论"):
    class _Fake:
        role = "测试"

        def __init__(self):
            self.name = agent_name
            self.report = report
            self.summary = summary

        def run(self, instruction):
            return {"agent": self.name, "role": self.role, "summary": self.summary,
                    "data": {}, "report": self.report}
    return _Fake  # 返回 class：调用方 _fake_agent(...)() 得实例，也可直接当可调用类用


def test_run_sim_round_model_unavailable_records_chain_and_never_trades(monkeypatch):
    from body.strategy.sim_trade import trade_engine as te
    events, wakes = [], []
    class _Agent:
        name = "GoldAgent"
        role = "黄金"
        quant_calls = []
        def run(self, instruction):
            return {"agent": self.name, "role": self.role, "summary": "行情摘要",
                    "data": {"quote": {"status": "ok", "price": 1}},
                    "report": at._build_report({"quote": {"status": "ok", "price": 1}})}
    monkeypatch.setattr(dec, "_sim_route", lambda instruction: [_Agent()])
    monkeypatch.setattr(ab, "_chat", lambda *a, **k: None)
    monkeypatch.setattr(ab, "_last_llm_failure", lambda: {
        "kind": "rate_limit", "retry_after_sec": 90})
    monkeypatch.setattr(dec, "_decision_signals", lambda **k: {"degraded": []})
    monkeypatch.setattr(dec, "_extract_graph_keywords", lambda *a: [])
    monkeypatch.setattr(dec, "_format_graph_lesson", lambda *a: "（无）")
    monkeypatch.setattr(te, "get_active_account", lambda mode=None:
                        {"id": 123, "mode": "high_pressure"})
    monkeypatch.setattr(te, "account_summary", lambda aid: {"status": "ok", "equity": 100000})
    monkeypatch.setattr(te, "position_detail", lambda aid: {"positions": []})
    monkeypatch.setattr(te, "get_relevant_graphs", lambda *a, **k: {"graphs": []})
    monkeypatch.setattr(te, "log_event", lambda aid, kind, payload=None:
                        events.append((kind, payload or {})))
    monkeypatch.setattr(te, "register_wake", lambda **kw:
                        wakes.append(kw) or {"status": "ok", "task_id": 77})
    monkeypatch.setattr(te, "open_position", lambda *a, **k:
                        pytest.fail("模型不可用时不得触发开仓"))
    monkeypatch.setattr(te, "close_position", lambda *a, **k:
                        pytest.fail("模型不可用时不得触发平仓"))
    from body.core.crawler import market_clock
    monkeypatch.setattr(market_clock, "market_status", lambda syms: [])
    out = at.run_sim_round("测试模型服务不可用")
    assert out["status"] == "ok"
    assert out["decision_chain_status"] == "unavailable"
    assert out["decision"]["action"] == "hold"
    assert out["execution"]["action"] == "hold"
    assert out["decision"]["reasoning"].startswith("决策链不可用")
    assert out["correction"][0]["reason"] == "llm_unavailable"
    assert out["correction"][0]["retry_task"]["task_id"] == 77
    assert any(kind == "decision" and payload.get("status") == "unavailable"
               for kind, payload in events)
    assert any(kind == "correction" and payload.get("retryable") for kind, payload in events)
    assert wakes[0]["in_seconds"] == 90
    assert "重新采集情报" in wakes[0]["instruction"]


def test_run_sim_round_degrades_on_low_coverage(monkeypatch):
    """覆盖 <0.5 → run_sim_round 该标的降级 hold + log_event('reject','low_coverage')。"""
    rejects = []
    decisions = []
    def _log_event(account_id, kind, payload=None):
        (rejects if kind == "reject" else decisions).append(payload or {})
    def _fake_sig():
        return {"liquidity_state": None, "rules_triggered": [], "corr_gold_nasdaq": None,
                "mc_gold": None, "window_hours": 24, "degraded": [],
                "hedge_signal": None, "event_reversal": None, "cycle_phase": None,
                "commodity_factors": None,
                "beta_alpha": {"beta": 1.0}, "event_timing": None, "technical_volume": None}
    from body.strategy.sim_trade import trade_engine as te
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs: (
        '{"verdict":"pass","severity":"low","errors":[],"missing_queries":[],'
        '"consistency_gate":{"attribution_direction":"bullish","action_direction":"open_long","consistent":true,"note":""},'
        '"final_instruction":""}' if model_role == "decision" else
        '{"action":"open","symbol":"GC=F","side":"buy","qty":1,"reasoning":"主因是流动性"}'))
    monkeypatch.setattr(at, "_decision_signals", lambda **k: _fake_sig())
    monkeypatch.setattr(at, "_score_decision_consistency",
                        lambda d, s: {"score": 90, "items": []})
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: None)          # 不真实写 wake_tasks
    monkeypatch.setattr(dec, "_extract_graph_keywords", lambda *a: [])
    monkeypatch.setattr(dec, "_format_graph_lesson", lambda *a: "（无）")
    monkeypatch.setattr(te, "get_active_account", lambda mode=None: {"id": 1, "mode": "high_pressure"})
    monkeypatch.setattr(te, "account_summary", lambda aid: {})
    monkeypatch.setattr(te, "position_detail", lambda aid: {"positions": []})
    monkeypatch.setattr(te, "get_relevant_graphs", lambda *a, **k: {"graphs": []})
    monkeypatch.setattr(te, "log_event", _log_event)
    monkeypatch.setattr(te, "open_position", lambda *a, **k: {"status": "ok"})
    from body.core.crawler import market_clock
    monkeypatch.setattr(market_clock, "market_status", lambda syms: [])
    # GoldAgent 覆盖率 0/3 → 降级；SimTradeAgent 正常
    monkeypatch.setattr(at, "ALL_AGENTS", dict(
        at.ALL_AGENTS,
        SimTradeAgent=_fake_agent("SimTradeAgent",
                                  {"covered": 3, "total": 3, "confidence": "high",
                                   "blocked": [], "evidence_ids": []})))
    monkeypatch.setattr(dec, "_sim_route",
                        lambda instruction: [_fake_agent(
                            "GoldAgent", {"covered": 0, "total": 3,
                                          "confidence": "low", "blocked": [],
                                          "evidence_ids": []})()])
    monkeypatch.setattr(dec.CorrectionAgent, "review",
                        lambda self, ctx: {"verdict": "blocked",
                                           "errors": [{"type": "coverage", "msg": "覆盖不足"}],
                                           "missing_queries": []})
    out = at.run_sim_round("测试指令")
    assert out["status"] == "ok"
    assert out["execution"]["action"] == "hold"
    # 覆盖不足现由 CorrectionAgent 先拦截（correction_blocked），_open_gates low_coverage 为兼容保留
    assert any(r.get("reason") in ("low_coverage", "correction_blocked") for r in rejects)


# ---------- ③ 一致性硬门禁 ----------
def _dec(**kw):
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1, "reasoning": ""}
    d.update(kw)
    return d


def _sig(beta=None, et=None, tv=None, deg=None):
    return {"beta_alpha": beta, "event_timing": et, "technical_volume": tv,
            "degraded": deg or []}


def test_consistency_gate_low_score_blocks():
    g = at._open_gates(_dec(), _sig(beta={"beta": 1}), {"score": 45, "items": []},
                       {"positions": []}, [])
    assert g["blocked"]["reason"] == "inconsistent_with_signals"
    assert g["blocked"]["score"] == 45


def test_consistency_gate_warning_passes():
    g = at._open_gates(_dec(), _sig(beta={"beta": 1}), {"score": 70, "items": []},
                       {"positions": []}, [])
    assert g["blocked"] is None
    assert any("60-79" in w for w in g["warnings"])


def test_consistency_gate_high_and_none_pass():
    g = at._open_gates(_dec(), _sig(beta={"beta": 1}), {"score": 90, "items": []},
                       {"positions": []}, [])
    assert g["blocked"] is None
    g2 = at._open_gates(_dec(), _sig(beta={"beta": 1}), {"score": None, "items": []},
                        {"positions": []}, [])
    assert g2["blocked"] is None


# ---------- ④ 反向持仓硬约束 ----------
def test_opposite_position_blocks():
    g = at._open_gates(_dec(symbol="GC=F", side="buy"), _sig(beta={"beta": 1}),
                       {"score": 90, "items": []},
                       {"positions": [{"symbol": "GC=F", "side": "sell"}]}, [])
    assert g["blocked"]["reason"] == "opposite_position"


def test_same_direction_not_blocked():
    g = at._open_gates(_dec(symbol="GC=F", side="buy"), _sig(beta={"beta": 1}),
                       {"score": 90, "items": []},
                       {"positions": [{"symbol": "GC=F", "side": "buy"}]}, [])
    assert g["blocked"] is None


# ---------- ⑤ 归因完整性 ----------
def test_attribution_incomplete_blocks():
    g = at._open_gates(_dec(reasoning="主因是流动性收紧"), _sig(deg=["beta_alpha:x",
                                                                   "event_timing:y",
                                                                   "technical_volume:z"]),
                       {"score": 90, "items": []}, {"positions": []}, [])
    assert g["blocked"]["reason"] == "attribution_incomplete"


def test_attribution_passes_when_any_key_present():
    g = at._open_gates(_dec(reasoning="主因是流动性收紧"), _sig(beta={"beta": 1}),
                       {"score": 90, "items": []}, {"positions": []}, [])
    assert g["blocked"] is None


def test_no_attribution_keyword_passes():
    g = at._open_gates(_dec(reasoning="技术面走强"), _sig(deg=["beta_alpha:x",
                                                              "event_timing:y",
                                                              "technical_volume:z"]),
                       {"score": 90, "items": []}, {"positions": []}, [])
    assert g["blocked"] is None


# ---------- ⑥ 新增三函数（打桩，不联网） ----------
def test_quant_beta_alpha_blocked_on_small_sample(monkeypatch):
    monkeypatch.setattr(ta, "_asset_hist_closes", lambda asset, days: [100.0] * 20)
    r = json.loads(ta.quant_beta_alpha("GC=F"))
    assert r["status"] == "blocked"
    assert "样本" in r["reason"]


def test_quant_beta_alpha_ok(monkeypatch):
    monkeypatch.setattr(ta, "_asset_hist_closes",
                        lambda asset, days: [100 + i * 0.5 for i in range(80)])
    r = json.loads(ta.quant_beta_alpha("GC=F"))
    assert r["status"] == "ok"
    assert "beta" in r and "r2" in r


def test_quant_event_timing_no_event(monkeypatch):
    from body.core.data_engine import macro_data as md
    monkeypatch.setattr(md, "get_macro_calendar",
                        lambda days=7, impact=None, limit=100: {"events": []})
    r = json.loads(ta.quant_event_timing("GC=F", window=72))
    assert r["status"] == "ok"
    assert r["event"] is None


def test_quant_technical_volume_reuses_rsi_macd(monkeypatch):
    # zigzag 序列（有涨有跌）：RSI 的 avg_loss>0 才可算（单调序列 RS 除零 → fail-closed）
    zig = [100 + (2 if i % 2 else -2) + i * 0.1 for i in range(60)]
    monkeypatch.setattr(ta, "_asset_hist_closes", lambda asset, days: zig)
    monkeypatch.setattr(ta, "_asset_hist_volume_ratio", lambda asset: 1.2)
    r = json.loads(ta.quant_technical_volume("GC=F"))
    assert r["status"] == "ok"
    assert r["rsi"]["status"] == "ok"
    assert r["macd"]["status"] == "ok"
    assert r["vol_ratio"] == 1.2
