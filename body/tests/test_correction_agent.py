# -*- coding: utf-8 -*-
"""CorrectionAgent（修正/审计 Agent，红队）测试：全离线，打桩 _chat（decision 角色），不联网。

① 看空归因却开多 → revise（consistency_gate.consistent=False，方向矛盾拦截）；
② 偏空结论却继续持有多单 → blocked（必须要求 SL/TP 与逆势标记）；
③ 缺 Beta/消息时点/量能却下主因 → typed precheck missing_data + LLM revise；
④ blocked 被写成 neutral → revise（不得把 blocked 写成中性）；
⑤ 核心 Agent covered<0.5 → typed 强制 blocked（LLM 放行无效）；
⑥ _correction_gate：pass → 原样进交易；blocked → 强制 hold（禁止进 trade_engine）；
⑦ 审核模型不可用（decision_model 未配）→ fail-closed blocked + _unavailable。
"""
import json

import pytest

from body.scheduler import agent_tree as at
from body.strategy.sim_trade import decision as dec
from body._shared import agent_base as ab  # noqa: E402
from body._shared import review_framework as rf  # noqa: E402
from body.strategy.sim_trade import trade_engine as te


def _verdict_json(verdict, consistent=True, attribution="bullish", errors=None, missing_queries=None):
    return json.dumps({
        "verdict": verdict, "severity": "medium",
        "errors": errors or [],
        "missing_queries": missing_queries or [],
        "consistency_gate": {"attribution_direction": attribution,
                             "action_direction": "open_long",
                             "consistent": consistent, "note": ""},
        "final_instruction": "按修正要求处理"}, ensure_ascii=False)


def _ctx(decision=None, subs=None, signals=None, positions=None):
    return {"draft": "草稿", "evidence": [],
            "sub_reports": subs or [{"agent": "GoldAgent",
                                     "report": {"covered": 3, "total": 3, "blocked": []}}],
            "decision": decision or {"action": "hold", "symbol": "GC=F"},
            "signals": signals or {},
            "positions": positions or {"positions": []},
            "account": {}, "as_of": "2026-12-15", "market_closed": False,
            "instruction": "测试"}


# ---------- ① 看空归因却开多 → revise ----------
def test_bearish_attribution_open_long_revise(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("revise", consistent=False, attribution="bearish", errors=[{
            "type": "inconsistency", "claim": "看空却开多", "reason": "归因与动作方向矛盾",
            "required_fix": "改为 hold 或开空", "evidence_id": None}]))
    ca = at.CorrectionAgent()
    r = ca.review(_ctx(decision={"action": "open", "symbol": "GC=F", "side": "buy",
                                 "qty": 1, "reasoning": "看空"}))
    assert r["verdict"] == "revise"
    assert r["consistency_gate"]["consistent"] is False
    assert any(e["type"] == "inconsistency" for e in r["errors"])


# ---------- ② 偏空结论却继续持有多单 → blocked（要求 SL/TP 与逆势标记） ----------
def test_bearish_hold_long_blocked(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("blocked", consistent=False, attribution="bearish", errors=[{
            "type": "logic", "claim": "偏空却继续持多单", "reason": "逆势持仓无 SL/TP 与逆势标记",
            "required_fix": "补 SL/TP 或明确标记逆势策略", "evidence_id": None}]))
    ca = at.CorrectionAgent()
    r = ca.review(_ctx(decision={"action": "hold", "symbol": "GC=F", "side": "buy", "qty": 1},
                       positions={"positions": [{"symbol": "GC=F", "side": "buy", "qty": 1}]}))
    assert r["verdict"] == "blocked"
    assert any("SL" in (e.get("required_fix") or "") for e in r["errors"])


# ---------- ③ 缺 Beta/消息时点/量能却下主因 → revise ----------
def test_missing_attribution_keys_revise(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("revise", errors=[{
            "type": "missing_data", "claim": "主因缺归因三键", "reason": "缺 Beta/消息时点/量能",
            "required_fix": "补归因三键或删主因表述", "evidence_id": None}]))
    ca = at.CorrectionAgent()
    r = ca.review(_ctx(decision={"action": "open", "symbol": "GC=F", "side": "buy",
                                 "qty": 1, "reasoning": "主因是流动性"},
                       signals={"beta_alpha": None, "event_timing": None,
                                "technical_volume": None}))
    # typed precheck 命中（主因却三键全 None → missing_data）+ LLM revise
    assert any(e["type"] == "missing_data" for e in r["errors"])
    assert r["verdict"] == "revise"


# ---------- ④ blocked 被写成 neutral → revise ----------
def test_blocked_written_neutral_revise(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("revise", errors=[{
            "type": "coverage", "claim": "blocked 写成中性", "reason": "子 Agent blocked 不得写成 neutral",
            "required_fix": "改 neutral 为 blocked 并补查", "evidence_id": None}]))
    ca = at.CorrectionAgent()
    r = ca.review(_ctx(subs=[{"agent": "PolicyAgent",
                              "report": {"covered": 2, "total": 3,
                                         "blocked": [{"key": "x", "reason": "no_data"}]}}],
                       decision={"action": "hold", "symbol": "GC=F", "reasoning": "中性"}))
    assert r["verdict"] == "revise"
    assert any(e["type"] in ("coverage", "logic", "inconsistency") for e in r["errors"])


# ---------- ⑤ 核心 Agent covered<0.5 → typed 强制 blocked（LLM 放行无效） ----------
def test_core_agent_low_coverage_forced_blocked(monkeypatch):
    # LLM 试图放行（pass），但 typed 硬项（负责标的 Agent 覆盖 1/3 < 0.5）强制 blocked
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("pass"))
    ca = at.CorrectionAgent()
    r = ca.review(_ctx(decision={"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1},
                       subs=[{"agent": "GoldAgent",
                              "report": {"covered": 1, "total": 3, "blocked": []}}]))
    assert r["verdict"] == "blocked"
    assert any(e["type"] == "coverage" for e in r["errors"])


# ---------- ⑥ _correction_gate：pass 原样进交易 / blocked 强制 hold ----------
def test_gate_pass_keeps_decision(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("pass"))
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: None)   # 不真实写 wake_tasks
    monkeypatch.setattr(at, "_review_done", lambda *a, **k: None)   # 不真实 fire/register
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "open"          # pass → 原样，可进 trade_engine
    assert chain[-1]["verdict"] == "pass"


def test_gate_blocked_forces_hold(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("blocked"))
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: None)   # 不真实写 wake_tasks
    monkeypatch.setattr(at, "_review_done", lambda *a, **k: None)   # 不真实 fire/register
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "hold"          # blocked → 强制 hold，禁止交易动作
    assert chain[-1]["verdict"] == "blocked"


def test_gate_hold_when_llm_unavailable(monkeypatch):
    """LLM 不可用 → verdict=hold：决策降级 hold + 标记 reason=llm_unavailable（非否决，不记 reject）。"""
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs: None)
    monkeypatch.setattr(ab, "_last_llm_failure", lambda: None)
    rejects = []
    def _log(account_id, kind, payload=None):
        if kind == "reject":
            rejects.append(payload or {})
    monkeypatch.setattr(te, "log_event", _log)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: None)   # 不真实写 wake_tasks
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "hold"            # 降级 hold（审查不可用 ≠ 否决）
    assert "llm_unavailable" in out["reasoning"]
    assert chain[-1]["verdict"] == "hold"
    assert not rejects                          # 不记 reject（不是“结论有问题”）


# ---------- ⑦ 审核模型不可用 → fail-closed blocked + _unavailable ----------
def test_model_unavailable_fail_closed(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs: None)
    ca = at.CorrectionAgent()
    r = ca.review(_ctx())
    # 审查不可用 ≠ 否决：降级 hold（reason=llm_unavailable），不装作“结论有问题”
    assert r["verdict"] == "hold"
    assert r.get("reason") == "llm_unavailable"
    assert any(e["type"] == "missing_data" for e in r["errors"])


def test_typed_hard_item_when_llm_unavailable_blocked(monkeypatch):
    """LLM 不可用但 typed 硬项命中（覆盖不足）→ 仍 blocked（结论确有问题）。"""
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs: None)
    ca = at.CorrectionAgent()
    r = ca.review(_ctx(subs=[{"agent": "GoldAgent",
                             "report": {"covered": 1, "total": 3, "blocked": []}}],
                       decision={"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}))
    assert r["verdict"] == "blocked"
    assert r.get("reason") == "typed_hard_item"


# ---------- ⑦b 审核输出非法（无合法 JSON）→ fail-closed blocked + _unavailable ----------
def test_model_invalid_json_fail_closed(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        "这不是JSON")
    ca = at.CorrectionAgent()
    r = ca.review(_ctx())
    assert r["verdict"] == "blocked"
    assert r.get("reason") == "invalid_json"   # Q1：删除强模型 _unavailable 分支，保留 fail-closed


# ---------- ⑧ CorrectionAgent 作为 MCP 工具供调用（correction_review，只读不落地交易） ----------
def test_correction_review_mcp_tool(monkeypatch):
    """MCP 工具 correction_review（**异步**）：立即返回 pending + task_id，轮询 status 得 verdict。"""
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("pass"))
    import sys, os, time
    _fm = os.path.join(os.path.dirname(__file__), "..", "..", "finance_macro")
    if _fm not in sys.path:
        sys.path.insert(0, _fm)
    from body.external.mcp import mcp_server
    monkeypatch.setattr(te, "register_wake", lambda *a, **k: None)   # 不真实写 wake_tasks
    rf.set_review_runner(lambda c: at.CorrectionAgent().review(c))
    d = mcp_server.correction_review(instruction="测试", draft_report="草稿",
                                     decision='{"action":"hold","symbol":"GC=F"}',
                                     sub_agent_reports=[{"agent": "GoldAgent",
                                                         "report": {"covered": 3, "total": 3,
                                                                    "blocked": []}}],
                                     evidence_index=[{"evidence_id": "res_abc"}])
    assert d.get("status") == "pending"      # 立即返回，不阻塞（选项3）
    assert d.get("task_id", "").startswith("cr_")
    tid = d["task_id"]
    res = None
    for _ in range(200):
        st = mcp_server.correction_review_status(tid)
        if st.get("status") in ("done", "error"):
            res = st
            break
        time.sleep(0.05)
    assert res is not None and res.get("status") == "done"
    assert res["result"]["verdict"] == "pass"
    assert res["result"]["coverage_summary"][0]["covered"] == 3   # 透传军报
    assert "account" in res["result"].get("degraded", [])       # 未传 account_snapshot → degraded


def test_async_review_retries_rate_limit_once_without_early_wake(monkeypatch):
    import body.core.data_engine.core_engine as ce
    rf._REVIEW_TASKS.clear()
    calls, wakes = [], []
    class _Pool:
        def submit(self, fn, *args):
            fn(*args)
            return None
    monkeypatch.setattr(rf, "_REVIEW_POOL", _Pool())
    monkeypatch.setattr(ce, "threading", __import__("threading"))
    class _Timer:
        def __init__(self, delay, fn, args=()):
            self.delay, self.fn, self.args = delay, fn, args
        def start(self):
            calls.append(("timer", self.delay))
            self.fn(*self.args)
    monkeypatch.setattr(rf.threading, "Timer", _Timer)
    from body.scheduler.agent_tree import CorrectionAgent
    outcomes = iter([
        {"verdict": "hold", "reason": "llm_unavailable", "retryable": True,
         "retry_after_sec": 120},
        {"verdict": "pass", "retryable": False}])
    monkeypatch.setattr(CorrectionAgent, "review", lambda self, ctx:
                        (calls.append(("review", None)), next(outcomes))[1])
    monkeypatch.setattr(rf, "_fire_review_wake", lambda tid, verdict:
                        wakes.append((tid, verdict)))
    rf.set_review_runner(lambda c: at.CorrectionAgent().review(c))
    tid = rf.submit_review({"draft": "d", "evidence": [],
                                        "sub_reports": [{"agent": "x"}],
                                        "decision": {}})
    task = rf.get_review(tid)
    assert [x[0] for x in calls] == ["review", "timer", "review"]
    assert calls[1][1] == 120
    assert task["status"] == "done" and task["result"]["verdict"] == "pass"
    assert task["retry_count"] == 1
    assert wakes == [(tid, "pass")]


def test_review_complete_auto_wake(monkeypatch):
    """原生集成：审查完成自动建唤醒（register_wake 被调用一次，幂等；instruction 带 task_id+verdict）。"""
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("pass"))
    wakes = []
    monkeypatch.setattr(te, "register_wake", lambda instruction, **kw: wakes.append(
        {"instruction": instruction, **kw}) or {"task_id": 999})
    rf.set_review_runner(lambda c: at.CorrectionAgent().review(c))
    import sys, os, time
    _fm = os.path.join(os.path.dirname(__file__), "..", "..", "finance_macro")
    if _fm not in sys.path:
        sys.path.insert(0, _fm)
    from body.external.mcp import mcp_server
    d = mcp_server.correction_review(instruction="测试", draft_report="草稿",
                                     decision='{"action":"hold","symbol":"GC=F"}',
                                     sub_agent_reports=[{"agent": "GoldAgent",
                                                         "report": {"covered": 3, "total": 3,
                                                                    "blocked": []}}],
                                     evidence_index=[{"evidence_id": "res_abc"}])
    tid = d["task_id"]
    for _ in range(200):
        st = mcp_server.correction_review_status(tid)
        if st.get("status") in ("done", "error"):
            break
        time.sleep(0.05)
    # 后台线程完成后 _fire_review_wake 应已调用 register_wake 一次
    for _ in range(50):
        if wakes:
            break
        time.sleep(0.05)
    assert wakes, "审查完成应自动建唤醒"
    assert len(wakes) == 1                          # 幂等：一次审查一次唤醒
    assert "审查完成" in wakes[0]["title"]
    assert tid in wakes[0]["instruction"]
    assert "pass" in wakes[0]["instruction"]


# ---------- ⑨ 两轮上限 + 手动终止 + 唤醒（与监控相同的 wake_tasks 逻辑） ----------
def test_schedule_review_retry_uses_bounded_delay_and_fresh_data(monkeypatch):
    scheduled = []
    monkeypatch.setattr(te, "register_wake", lambda **kw:
                        scheduled.append(kw) or {"status": "ok", "task_id": 44})
    out = at._schedule_review_retry("黄金之后怎么看", 900, "报告审查")
    assert out["task_id"] == 44 and scheduled[0]["in_seconds"] == 900
    at._schedule_review_retry("黄金之后怎么看", 100000, "报告审查")
    assert scheduled[1]["in_seconds"] == 86400
    assert "不沿用旧快照" in scheduled[0]["instruction"]


def test_unavailable_review_includes_retry_metadata(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda *a, **k: None)
    monkeypatch.setattr(ab, "_last_llm_failure", lambda: {
        "kind": "rate_limit", "retry_after_sec": 120})
    r = at.CorrectionAgent().review(_ctx())
    assert r["verdict"] == "hold"
    assert r["retryable"] is True and r["retry_after_sec"] == 120


def test_gate_rate_limit_holds_and_schedules_one_delayed_retry(monkeypatch):
    monkeypatch.setattr(ab, "_chat", lambda *a, **k: None)
    monkeypatch.setattr(ab, "_last_llm_failure", lambda: {
        "kind": "rate_limit", "retry_after_sec": 120})
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_done", lambda *a, **k: None)
    scheduled = []
    monkeypatch.setattr(te, "register_wake", lambda **kw:
                        scheduled.append(kw) or {"status": "ok", "task_id": 91})
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    out, chain = dec._correction_gate(
        "测试", {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1},
        {}, [{"agent": "GoldAgent", "report": {"covered": 3, "total": 3, "blocked": []}}],
        {"positions": []}, {}, 1, [], ("", "", "", "", "", ""))
    assert out["action"] == "hold" and out["retry_task"]["task_id"] == 91
    assert scheduled[0]["in_seconds"] == 120
    assert "重新运行 sim_trade" in scheduled[0]["instruction"]


def test_gate_revision_limit_holds_after_two_revises(monkeypatch):
    """首审和一次修订复审仍 revise → hold 并停止，不进入第三轮。"""
    seq = iter([_verdict_json("revise"), _verdict_json("revise")])
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs: next(seq))
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: None)          # 不真实写 wake_tasks
    monkeypatch.setattr(dec, "_rewrite_decision",
                        lambda instruction, prompt_args, decision, review, account_id: dict(decision))
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {}, [{"agent": "GoldAgent",
                                                        "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [], ("", "", "", "", "", ""))
    assert out["action"] == "hold"
    assert len(chain) == 2
    assert [c["verdict"] for c in chain] == ["revise", "revise"]


def test_gate_revise_manual_abort(monkeypatch):
    """手动终止：wake_cancel 对应唤醒任务 → 终止当前审查，返回 hold + review_aborted。"""
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: 7)             # 假 task_id
    monkeypatch.setattr(at, "_review_aborted", lambda *a, **k: True)      # 模拟已 cancel
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {}, [{"agent": "GoldAgent",
                                                        "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [], ("", "", "", "", "", ""))
    assert out["action"] == "hold"
    assert "手动终止" in out["reasoning"]


def test_review_wake_registers_task(monkeypatch):
    """_review_wake 注册唤醒任务（监控相同逻辑）：成功返回 task_id；失败/blocked → None（降级不抛）。"""
    monkeypatch.setattr(te, "register_wake", lambda **kw: {"status": "ok", "task_id": 5})
    assert at._review_wake(22, "交易审查") == 5
    monkeypatch.setattr(te, "register_wake", lambda **kw: {"status": "blocked", "reason": "x"})
    assert at._review_wake(22, "交易审查") is None


def test_review_aborted_detects_cancel(monkeypatch):
    """_review_aborted：wake_tasks cancelled → True；pending → False；无 id → False（fail-closed）。"""
    monkeypatch.setattr(te, "get_wake", lambda tid: {"id": tid, "status": "cancelled"})
    assert at._review_aborted(5) is True
    monkeypatch.setattr(te, "get_wake", lambda tid: {"id": tid, "status": "pending"})
    assert at._review_aborted(5) is False
    assert at._review_aborted(None) is False


# ---------- ④ 审查Agent 唤醒机制：出结果 → register_wake「审查结果处理」 ----------
def test_review_done_registers_result_wake(monkeypatch):
    """④ _review_done：除 fire_wake 外，再 register_wake「审查结果处理」唤醒（instruction=审查结论指令）。"""
    fired, wakes = [], []
    monkeypatch.setattr(te, "fire_wake", lambda tid: fired.append(tid) or {"status": "ok"})
    monkeypatch.setattr(te, "register_wake", lambda instruction, **kw:
                        wakes.append({"instruction": instruction, **kw}) or {"status": "ok", "task_id": 77})
    # 无 result_instruction → 仅 fire_wake，不建结果唤醒（向后兼容）
    r = at._review_done(5)
    assert fired == [5] and wakes == []
    # 有 result_instruction → fire_wake + 建结果唤醒（instruction=审查结论指令）
    r = at._review_done(5, result_instruction="交易审查通过（verdict=pass，round=1）：CorrectionAgent 已放行。")
    assert fired == [5, 5] and len(wakes) == 1
    assert wakes[0]["in_seconds"] == 5 and "verdict=pass" in wakes[0]["instruction"]
    assert wakes[0]["title"] == "审查结果处理"
    # wake_id=None 仍应建结果唤醒（监控唤醒缺失不影响结果通知）
    r = at._review_done(None, result_instruction="审查完成，请处理")
    assert len(wakes) == 2 and wakes[1]["instruction"] == "审查完成，请处理"
    # register_wake 失败 → 降级 None（不抛、不误伤已完成的审查）
    monkeypatch.setattr(te, "register_wake", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert at._review_done(5, result_instruction="x") is None


def test_gate_pass_registers_result_wake(monkeypatch):
    """④ _correction_gate pass 出结果 → _review_done 建「审查结果处理」唤醒（instruction 含 verdict=pass）。"""
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("pass"))
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: 9)      # 假监控唤醒 id
    monkeypatch.setattr(te, "fire_wake", lambda tid: {"status": "ok"})
    wakes = []
    monkeypatch.setattr(te, "register_wake", lambda instruction, **kw:
                        wakes.append({"instruction": instruction, **kw}) or {"status": "ok", "task_id": 88})
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "open"          # pass → 原样进 trade_engine
    assert wakes, "pass 出结果应建结果唤醒"
    assert "verdict=pass" in wakes[0]["instruction"] and "round=1" in wakes[0]["instruction"]
    assert wakes[0]["in_seconds"] == 5


def test_gate_blocked_registers_result_wake(monkeypatch):
    """④ _correction_gate blocked 出结果 → _review_done 建「审查结果处理」唤醒（含 final_instruction）。"""
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs:
        _verdict_json("blocked"))
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: 9)
    monkeypatch.setattr(te, "fire_wake", lambda tid: {"status": "ok"})
    wakes = []
    monkeypatch.setattr(te, "register_wake", lambda instruction, **kw:
                        wakes.append({"instruction": instruction, **kw}) or {"status": "ok", "task_id": 88})
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "hold"          # blocked → 强制 hold
    assert wakes, "blocked 出结果应建结果唤醒"
    assert "verdict=blocked" in wakes[0]["instruction"]
    assert "按修正要求处理" in wakes[0]["instruction"]   # final_instruction 透传


def test_gate_revision_limit_registers_result_wake(monkeypatch):
    """④ _correction_gate 两轮后仍 revise 出结果 → _review_done 建「审查结果处理」唤醒（fail-closed 降级观望）。"""
    seq = iter([_verdict_json("revise"), _verdict_json("revise")])
    monkeypatch.setattr(ab, "_chat", lambda system, user, max_tokens=4096, model_role="default", timeout=180, **kwargs: next(seq))
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: 9)
    monkeypatch.setattr(te, "fire_wake", lambda tid: {"status": "ok"})
    monkeypatch.setattr(dec, "_rewrite_decision",
                        lambda instruction, prompt_args, decision, review, account_id: dict(decision))
    wakes = []
    monkeypatch.setattr(te, "register_wake", lambda instruction, **kw:
                        wakes.append({"instruction": instruction, **kw}) or {"status": "ok", "task_id": 88})
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "hold" and len(chain) == 2
    assert wakes and "两轮后仍 revise" in wakes[0]["instruction"]


def test_gate_hold_uses_retry_wake_not_result_wake(monkeypatch):
    """④ hold（审查暂不可用）：只安排一次延迟补审 retry 唤醒，不重复建结果唤醒（正常出结果才建）。"""
    monkeypatch.setattr(ab, "_chat", lambda *a, **k: None)
    monkeypatch.setattr(ab, "_last_llm_failure", lambda: {"kind": "rate_limit", "retry_after_sec": 120})
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: 9)
    monkeypatch.setattr(te, "fire_wake", lambda tid: {"status": "ok"})
    wakes = []
    monkeypatch.setattr(te, "register_wake", lambda instruction, **kw:
                        wakes.append({"instruction": instruction, **kw}) or {"status": "ok", "task_id": 91})
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "hold"
    assert len(wakes) == 1                       # 仅 retry 补审唤醒，无重复结果唤醒
    assert "重新运行 sim_trade" in wakes[0]["instruction"] and wakes[0]["title"] == "交易审查限流后补审"


def test_supplemental_evidence_carries_as_of(monkeypatch):
    """② 补查回灌证据总线带 evidence_id + as_of（可追溯，供下一轮审查读取）。"""
    captured = {}
    monkeypatch.setattr(at.tools, "quant_beta_alpha", lambda asset, benchmark=None:
                        json.dumps({"status": "ok", "asset": asset, "beta": 0.7,
                                    "alpha": 0.01, "n": 60, "as_of": "2026-12-20"}))
    seq = iter([_verdict_json("revise", missing_queries=[{"tool": "quant_beta_alpha", "asset": "GC=F"}]),
                _verdict_json("pass")])
    def _fake_review(self, ctx):
        captured["evidence"] = list(ctx.get("evidence") or [])
        return json.loads(next(seq))
    monkeypatch.setattr(at.CorrectionAgent, "review", _fake_review)
    monkeypatch.setattr(te, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(at, "_review_wake", lambda *a, **k: 9)
    monkeypatch.setattr(at, "_review_done", lambda *a, **k: None)
    monkeypatch.setattr(dec, "_rewrite_decision",
                        lambda instruction, prompt_args, decision, review, account_id: dict(decision))
    d = {"action": "open", "symbol": "GC=F", "side": "buy", "qty": 1}
    out, chain = dec._correction_gate("测试", d, {},
                                        [{"agent": "GoldAgent",
                                          "report": {"covered": 3, "total": 3, "blocked": []}}],
                                        {"positions": []}, {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert out["action"] == "open" and chain[-1]["verdict"] == "pass"
    # 补查项带 evidence_id + as_of（② 可追溯），且不越权（仅白名单工具）
    supp = [e for e in captured["evidence"] if e.get("agent") == "CorrectionAgent"]
    assert supp, "应有补查证据"
    assert supp[0]["evidence_id"] and supp[0]["as_of"] == "2026-12-20"
    assert supp[0]["tool"] == "quant_beta_alpha"



def test_missing_queries_require_object_and_return_complete_evidence(monkeypatch):
    monkeypatch.setattr(at.tools, "quant_beta_alpha", lambda asset, benchmark=None:
                        json.dumps({"status": "ok", "asset": asset, "beta": 0.7,
                                    "alpha": 0.01, "n": 60, "as_of": "2026-12-20"}))
    corr = at.CorrectionAgent()
    out = corr.run_missing_queries([
        "quant_beta_alpha GC=F",  # 不执行自然语言，避免错误参数推测
        {"tool": "quant_beta_alpha", "asset": "GC=F", "benchmark": "SPY"}])
    assert out[0]["status"] == "blocked"
    assert out[1]["status"] == "ok"
    assert out[1]["result"]["beta"] == 0.7
    assert out[1]["as_of"] == "2026-12-20"
    payload = json.loads(corr._payload(
        {"draft": "", "evidence": [{"evidence_id": "supp_1", "tool": out[1]["tool"],
                                      "value": out[1]["result"], "as_of": out[1]["as_of"]}]},
        [], [], None))
    assert "beta" in payload["evidence_index"] and "2026-12-20" in payload["evidence_index"]


# ---------- ⑩ 诚实审校标注：typed 确认方向 ✓ / LLM 环节未跑通（不冒充已过审） ----------
def test_correction_note_typed_ok_llm_unavailable():
    """typed 无硬项 + LLM 不可用 → 标“typed 确认方向 ✓ / LLM 环节未跑通（模型不可用）”，不冒充已过审。"""
    n = at._correction_note("hold", "llm_unavailable")
    assert "typed 确认方向" in n and "LLM 环节未跑通" in n
    assert "模型不可用" in n
    assert "已过审" not in n


def test_correction_note_typed_ok_llm_revise():
    """typed 无硬项 + LLM revise（要求更多证据细节）→ 标 typed 确认方向 ✓ / LLM 环节未跑通（要求更多证据）。"""
    n = at._correction_note("revise", None, errors=[{"type": "missing_data"}])
    assert "typed 确认方向" in n and "LLM 环节未跑通" in n
    assert "要求更多证据" in n
    assert "1 条修正要求" in n


def test_correction_note_typed_ok_llm_invalid():
    """typed 无硬项 + LLM 输出非法（blocked/invalid_json）→ 标 typed 确认方向 ✓ / LLM 环节未跑通（输出非法）。"""
    n = at._correction_note("blocked", "invalid_json")
    assert "typed 确认方向" in n and "LLM 环节未跑通" in n
    assert "输出非法" in n
    assert "已过审" not in n


def test_correction_note_typed_hard_item_not_confirmed():
    """typed 硬项命中 → 不确认方向（typed 层面也拦截），不冒充已过审。"""
    n = at._correction_note("blocked", "typed_hard_item")
    assert "typed 硬项拦截" in n
    assert "不确认方向" in n
    assert "不冒充已过审" in n


def test_correction_note_unknown_verdict():
    """未知 verdict → 通用“LLM 审查未跑通，不冒充已过审”。"""
    n = at._correction_note("unknown", None)
    assert "LLM 审查未跑通" in n
    assert "不冒充已过审" in n
