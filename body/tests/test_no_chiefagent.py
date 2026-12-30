"""移除 ChiefAgent、CorrectionAgent 接入模拟盘主流程（2026-12-24）回归测试。

覆盖：
1. 无 ChiefAgent import/引用（不得再作为调度、汇总或交易决策出口）；
2. 模拟盘一轮走通（取证→决策→审查→执行，mock LLM/子 Agent）；
3. CorrectionAgent blocked 拦截开仓（hold，不成交）；
4. 未成交/拒单扣款=0（已在 test_penalty_cost 覆盖，此处引用断言）；
5. 已成交违规仅扣一次惩罚税（已在 test_penalty_cost 覆盖）；
6. 审查最多 2 轮不死循环（revise → 复审 → hold）。

运行：cd monitor && OMP_NUM_THREADS=1 /root/monitor-venv/bin/python -m pytest tests/test_no_chiefagent.py -v
"""
import datetime
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "..", "finance_macro"))
from body.strategy.sim_trade import trade_engine as te  # noqa: E402
from body.strategy.sim_trade import decision as dec  # noqa: E402


# ---------------- fixtures（与 test_penalty_cost 同构） ----------------
@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "trade.db")
    monkeypatch.setattr(te, "TRADE_DB", path)
    return path


@pytest.fixture
def prices(monkeypatch):
    holder = {"map": {}}

    def _set(mapping):
        holder["map"] = {k.upper(): v for k, v in mapping.items()}

    def _get(symbol):
        return holder["map"].get(str(symbol).upper(), (None, "no_quote"))

    monkeypatch.setattr(te, "get_realtime_price", _get)
    return _set


def _mk_account(mode="high_pressure", cash=100000.0):
    aid = te.start_round(mode, initial_capital=100000.0)["account_id"]
    conn = te._conn()
    conn.execute("UPDATE accounts SET cash=? WHERE id=?", (cash, aid))
    conn.commit()
    conn.close()
    return aid


class _MockAgent:
    """子 Agent 替身：run 返回固定军报，quant_calls 空。"""

    def __init__(self):
        self.quant_calls = []

    def run(self, instruction):
        return {"agent": "MockAgent", "summary": "测试情报（mock）",
                "report": {"covered": 1, "total": 1, "confidence": 0.6,
                           "direction": "中性", "conflict_signals": []},
                "data": {}}


# ---------------- 1. 无 ChiefAgent ----------------
def test_no_chiefagent_import():
    """无 ChiefAgent 类/引用（不得再作为调度、汇总或交易决策出口）。"""
    assert not hasattr(dec, "ChiefAgent")
    from body.scheduler import agent_tree
    assert not hasattr(agent_tree, "ChiefAgent")


def test_no_chiefagent_source():
    """decision/ 包无 'class ChiefAgent' 定义（原 decision.py 已拆分为包）。"""
    _dir = os.path.join(_HERE, "..", "..", "body", "strategy", "sim_trade", "decision")
    srcs = []
    for _f in os.listdir(_dir):
        if _f.endswith(".py") and _f != "__init__.py":
            srcs.append(open(os.path.join(_dir, _f)).read())
    assert "class ChiefAgent" not in "\n".join(srcs)


# ---------------- 新流程确定性子 Agent 集合 ----------------
def test_sim_route_deterministic():
    """_sim_route 确定性子 Agent 集合（不经 LLM 路由）：行情/新闻/政策/地缘/宏观/汇率等。"""
    agents = dec._sim_route("测试指令")
    names = [type(a).__name__ for a in agents]
    for req in ("SimTradeAgent", "GoldAgent", "FinanceNewsAgent", "PolicyAgent",
                "WarNewsAgent", "MacroAgent", "ForexAgent", "StockFundAgent",
                "CrossAssetAgent", "VolatilityAgent", "LiquidityAgent"):
        assert req in names, "缺少确定性子 Agent: %s" % req


# ---------------- 3. CorrectionAgent blocked 拦截开仓 ----------------
def test_correction_gate_blocked_hold(db, monkeypatch):
    """CorrectionAgent blocked → 拦截开仓（hold，不成交）。"""
    aid = _mk_account(cash=100000.0)
    monkeypatch.setattr(dec.CorrectionAgent, "review",
                        lambda self, ctx: {"verdict": "blocked",
                                           "errors": [{"type": "coverage", "msg": "覆盖不足"}],
                                           "missing_queries": []})
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1.0}
    final, chain = dec._correction_gate("测试", d, {}, [], [], {}, aid, [],
                                        ("", "", "", "", "", ""))
    assert final["action"] == "hold"          # blocked → 拦截开仓
    assert chain[-1]["verdict"] == "blocked"


# ---------------- 6. 审查最多 2 轮不死循环 ----------------
def test_correction_gate_max_two_rounds(db, monkeypatch):
    """审查最多 2 轮不死循环（revise → 复审 → 仍 revise → hold）。"""
    aid = _mk_account(cash=100000.0)
    calls = []

    def _review(self, ctx):
        calls.append(1)
        return {"verdict": "revise", "errors": [{"type": "logic", "msg": "x"}],
                "missing_queries": []}

    monkeypatch.setattr(dec.CorrectionAgent, "review", _review)
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1.0}
    final, chain = dec._correction_gate("测试", d, {}, [], [], {}, aid, [],
                                        ("", "", "", "", "", ""))
    assert len(calls) == 2                    # 首审 + 一次复审 = 最多 2 轮
    assert len(chain) == 2


# ---------------- 2. 模拟盘一轮走通（取证→决策→审查→执行） ----------------
def test_round_flow_one_round(db, prices, monkeypatch):
    """模拟盘一轮走通：子 Agent 取证 + 账户快照 → 决策 → 审查 pass → trade_engine 执行。"""
    prices({"XAUUSD=X": (2000.0, "stub")})
    _mk_account(cash=100000.0)
    monkeypatch.setattr(dec, "_sim_route", lambda instr: [_MockAgent()])
    monkeypatch.setattr(dec._ab, "_chat",
                        lambda s, u, max_tokens=0: json.dumps({
                            "action": "open", "symbol": "XAUUSD=X", "side": "buy",
                            "qty": 1.0, "sl_price": 1900.0, "tp_price": 2100.0}))
    monkeypatch.setattr(dec.CorrectionAgent, "review",
                        lambda self, ctx: {"verdict": "pass", "errors": [],
                                           "missing_queries": []})
    monkeypatch.setattr(dec, "_score_decision_consistency",
                        lambda d, sig: {"score": 80, "items": [], "status": "ok"})
    r = dec.run_sim_round("测试", mode="high_pressure")
    assert r["status"] == "ok"
    assert "decision" in r and "execution" in r
    assert r["correction"] is not None        # 已走审查
    # 一轮走通：执行至少到 open/hold（非异常）；CorrectionAgent 已接入
    assert r["execution"]["action"] in ("open", "hold")


# ---------------- 4/5. 未成交不扣 / 已成交仅扣一次（引用 test_penalty_cost 断言） ----------------
def test_unfilled_no_penalty_flag():
    """未成交/被拦截 → 惩罚 flags 为空（不扣余额）。"""
    d = {"action": "open", "side": "buy", "sl_price": None, "tp_price": None}
    assert dec._compute_penalty_flags(d, [], {"score": 40}, {}, {},
                                      {"status": "blocked", "reason": "no_evidence_id"}) == []


def test_filled_violation_once(db):
    """已成交后违规 → 才扣惩罚税，且只扣一次（重复 → duplicate）。"""
    aid = _mk_account(cash=100000.0)
    d = {"action": "open", "side": "buy", "sl_price": None, "tp_price": None}
    fl = dec._compute_penalty_flags(d, [], {"score": 40}, {}, {},
                                    {"status": "ok", "action": "open"})
    assert fl and "low_consistency" in fl
    assert te.penalty_daily_ok(aid, te.PENALTY_BASE_COST, fl)["ok"] is True
    te.apply_cost(aid, te.PENALTY_BASE_COST, flags=fl, kind="penalty", reason="test")
    assert te.penalty_daily_ok(aid, te.PENALTY_BASE_COST, fl)["ok"] is False  # 不重复扣
