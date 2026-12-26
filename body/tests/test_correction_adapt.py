# -*- coding: utf-8 -*-
"""CorrectionAgent / correction_review 适配审计测试（2026-12-12 最小修改指令，全离线打桩）。

① 传参齐全 pass（coverage_summary 非空）；
② 核心上下文缺失 blocked(missing_context) / 增强缺失 degraded 非 blocked；
③ side 由 direction 自动归一化（LLM 未填 side 也可）；
④ LLM 填错 side → side_mismatch + 归一化修正；
⑤ 草稿数字无 evidence_id → unverified；
⑥ 归因偏空却开多单 → contradiction（typed 拦截，LLM 放行无效）；
⑦ 负责标的 Agent 覆盖 <0.5 → force_blocked；
⑧ SL/TP 距现价过近（<1.5×波动率）→ sl_tp_unverified；
⑨ 模型回退：默认 model（lite）跑通非 blocked（删除强模型 _unavailable 分支）。
"""
import json

import pytest

from body.scheduler import agent_tree as at
from body._shared import agent_base as ab  # noqa: E402
from body.core.data_engine import tools_api as tools


def _pass_json():
    return json.dumps({
        "verdict": "pass", "severity": "low", "errors": [],
        "missing_queries": [],
        "consistency_gate": {"attribution_direction": "bullish",
                             "action_direction": "hold", "consistent": True, "note": ""},
        "final_instruction": ""}, ensure_ascii=False)


def _revise_json():
    return json.dumps({
        "verdict": "revise", "severity": "medium", "errors": [],
        "missing_queries": [],
        "consistency_gate": {"attribution_direction": "unknown",
                             "action_direction": "hold", "consistent": True, "note": ""},
        "final_instruction": "按修正要求处理"}, ensure_ascii=False)


def _full_ctx(**over):
    ctx = {"draft": "黄金短线偏多，关注美元与避险。",
           "evidence": [{"evidence_id": "res_abc123", "agent": "GoldAgent",
                         "tool": "get_gold", "status": "ok", "value": 3729}],
           "sub_reports": [{"agent": "GoldAgent",
                            "report": {"covered": 3, "total": 3, "blocked": []}}],
           "decision": {"action": "hold", "symbol": "GC=F"},
           "signals": {"mc_gold": {"probability_up": 0.6}},
           "positions": {"positions": []},
           "account": {"account_id": 1},
           "as_of": "2026-12-15", "market_closed": False,
           "instruction": "黄金短线怎么看"}
    ctx.update(over)
    return ctx


# ---------- ① 传参齐全 pass ----------
def test_full_context_pass(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    r = at.CorrectionAgent().review(_full_ctx())
    assert r["verdict"] == "pass"
    assert r["coverage_summary"] and r["coverage_summary"][0]["covered"] == 3


# ---------- ② 核心上下文缺失 blocked / 增强缺失 degraded ----------
def test_missing_core_context_blocked(monkeypatch):
    # 缺 draft 与 decision → blocked(missing_context)
    r = at.CorrectionAgent().review({"draft": "", "decision": {}, "sub_reports": [],
                                     "evidence": []})
    assert r["verdict"] == "blocked"
    assert r["reason"] == "missing_context"
    assert any(e["type"] == "missing_context" for e in r["errors"])


def test_missing_enhanced_degraded_not_blocked(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    # sub_reports 非空（不触发 4.2），但 evidence/positions/account 缺失 → degraded 非 blocked
    r = at.CorrectionAgent().review(_full_ctx(evidence=[], positions=None, account=None))
    assert r["verdict"] != "blocked"
    assert "evidence" in r.get("degraded", [])
    assert "positions" in r.get("degraded", [])
    assert "account" in r.get("degraded", [])


# ---------- ③ side 由 direction 自动归一化 ----------
def test_side_derived_from_direction(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    ctx = _full_ctx(decision={"action": "open", "symbol": "GC=F",
                              "direction": "open_long", "qty": 1})
    r = at.CorrectionAgent().review(ctx)
    assert ctx["decision"]["side"] == "buy"        # typed 归一化，LLM 未填 side 也可
    assert r["verdict"] == "pass"


# ---------- ④ LLM 填错 side → side_mismatch + 归一化修正 ----------
def test_side_mismatch_revise(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _revise_json())
    ctx = _full_ctx(decision={"action": "open", "symbol": "GC=F",
                              "direction": "open_short", "side": "buy", "qty": 1})
    r = at.CorrectionAgent().review(ctx)
    assert ctx["decision"]["side"] == "sell"       # 归一化为 open_short → sell
    assert any(e["type"] == "side_mismatch" for e in r["errors"])
    assert r["verdict"] == "revise"


# ---------- ⑤ 草稿数字无 evidence_id → unverified ----------
def test_draft_unverified_number(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    r = at.CorrectionAgent().review(_full_ctx(draft="美国CPI 5.2% 超预期，但未绑证据。"))
    assert any(e["type"] == "unverified" for e in r["errors"])
    assert any("5.2%" in (e.get("claim") or "") for e in r["errors"])


# ---------- ⑥ 归因偏空却开多单 → contradiction（typed 拦截） ----------
def test_bearish_attribution_open_long_contradiction(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())   # LLM 想放行，typed 矛盾强制 blocked
    r = at.CorrectionAgent().review(_full_ctx(
        signals={"mc_gold": {"probability_up": 0.4}},   # 偏空
        decision={"action": "open", "symbol": "GC=F", "direction": "open_long", "qty": 1}))
    assert r["verdict"] == "blocked"
    assert any(e["type"] == "contradiction" for e in r["errors"])


# ---------- ⑦ 负责标的 Agent 覆盖 <0.5 → force_blocked ----------
def test_core_coverage_low_forced_blocked(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    r = at.CorrectionAgent().review(_full_ctx(
        sub_reports=[{"agent": "GoldAgent", "report": {"covered": 1, "total": 3, "blocked": []}}],
        decision={"action": "open", "symbol": "GC=F", "direction": "open_long", "qty": 1}))
    assert r["verdict"] == "blocked"
    assert any(e["type"] == "coverage" for e in r["errors"])


# ---------- ⑧ SL/TP 距现价过近 → sl_tp_unverified ----------
def test_sl_tp_too_close_unverified(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    # 波动率 1%（日 std），现价 100，SL=100.5 → dist 0.5% < 1.5% → 过近
    monkeypatch.setattr(tools, "quant_asset_volatility",
                        lambda *a, **k: json.dumps({"status": "ok", "volatility": 0.01}))
    monkeypatch.setattr(tools, "_asset_hist_closes", lambda *a, **k: [100, 100, 100, 100, 100])
    r = at.CorrectionAgent().review(_full_ctx(
        decision={"action": "open", "symbol": "GC=F", "direction": "open_long",
                  "qty": 1, "sl_price": 100.5}))
    assert any(e["type"] == "sl_tp_unverified" for e in r["errors"])


# ---------- ⑨ 模型回退：默认 model（lite）跑通，删除强模型 _unavailable 分支 ----------
def test_model_fallback_no_unavailable(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
                        _pass_json())
    r = at.CorrectionAgent().review(_full_ctx())
    assert r["verdict"] == "pass"                    # 用默认 model（lite）跑通，非 blocked
    assert r.get("_unavailable") is None             # 已删除强模型 _unavailable 分支
