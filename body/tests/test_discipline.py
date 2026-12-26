# -*- coding: utf-8 -*-
"""提交前纪律硬校验 _enforce_decision_discipline（2026-12-24）测试。

①误杀用例：普通背景措辞（参考历史/带 evidence_id/新鲜数据）不拦；
②TTL 分频：日频 7 天（real_rate 8 天拦）、周期 90 天（cycle_phase 95 天拦）、标 lagged/reference 不拦；
③无边际变化：open 无 delta/prev/consensus 拦、含前值不拦、hold 问答不拦；
④hard-block 不扣款：强制 hold + 落地惩罚 flags 空（不扣余额、不滚债）；
⑤审查仍 fail-closed：discipline 拦截后 _correction_gate 仍跑（review 不被吞，CorrectionAgent blocked 更严）。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_discipline.py -v
"""
import datetime
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))
sys.path.insert(0, os.path.join(_HERE, "..", "..", "finance_macro"))
from body.strategy.sim_trade import trade_engine as te  # noqa: E402
from body.strategy.sim_trade import decision as dec  # noqa: E402


def _today():
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _days_ago(n):
    return (datetime.datetime.now() - datetime.timedelta(days=n)).strftime("%Y-%m-%d")


# ---------------- ① 误杀用例 ----------------
def test_no_false_positive_background_history():
    """「参考历史经验」作背景（非主因）→ 不拦（普通措辞误杀防护）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "参考历史经验，黄金通常抗跌。前值 3800 现 3790。"}
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert not any(b["type"] == "hard_block_historical_memory" for b in blocks)


def test_no_false_positive_history_with_evidence():
    """教训被当主因但带 evidence_id → 不拦（有佐证）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "主因是历史教训（evidence_id: ev_123），黄金回撤。前值 3800。"}
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert not any(b["type"] == "hard_block_historical_memory" for b in blocks)


def test_no_false_positive_fresh_data():
    """新鲜数据（as_of 今天）被当主因 → 不拦。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "主因是 real_rate 2.87（较前 2.9 下行），利多黄金。"}
    sig = {"real_rate": {"status": "ok", "value": 2.87, "as_of": _today()}}
    out, blocks = dec._enforce_decision_discipline(d, sig)
    assert not any(b["type"] == "hard_block_stale_data" for b in blocks)


# ---------------- ② TTL 分频 ----------------
def test_ttl_daily_blocks_stale():
    """日频 real_rate 8 天前被当主因 → 拦（TTL 7 天）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "主因是 real_rate 上升（依据 real_rate），利多黄金。"}
    sig = {"real_rate": {"status": "ok", "value": 2.87, "as_of": _days_ago(8)}}
    out, blocks = dec._enforce_decision_discipline(d, sig)
    assert any(b["type"] == "hard_block_stale_data" and b["field"] == "real_rate"
               for b in blocks)


def test_ttl_cycle_90d():
    """周期 cycle_phase 95 天前被当主因 → 拦（TTL 90 天）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "主因是 cycle_phase 上行期（基于 cycle_phase），加仓。"}
    sig = {"cycle_phase": {"status": "ok", "as_of": _days_ago(95)}}
    out, blocks = dec._enforce_decision_discipline(d, sig)
    assert any(b["type"] == "hard_block_stale_data" and b["field"] == "cycle_phase"
               for b in blocks)


def test_ttl_lagged_not_block():
    """陈旧但标 lagged/reference → 不拦（已标背景）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "主因是 real_rate（滞后参考，仅作背景）。"}
    sig = {"real_rate": {"status": "ok", "value": 2.87, "as_of": _days_ago(8)}}
    out, blocks = dec._enforce_decision_discipline(d, sig)
    assert not any(b["type"] == "hard_block_stale_data" for b in blocks)


# ---------------- ③ 无边际变化 ----------------
def test_no_margin_change_blocks_open():
    """open 决策 reasoning 无 delta/prev/consensus → 拦（无边际变化）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "看多黄金。"}
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert any(b["type"] == "hard_block_no_margin_change" for b in blocks)


def test_no_margin_change_with_prev_ok():
    """open 决策 reasoning 含前值/边际 → 不拦。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "看多黄金，前值 3800 现 3790 边际变化。"}
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert not any(b["type"] == "hard_block_no_margin_change" for b in blocks)


def test_no_margin_change_hold_skipped():
    """hold（非交易问答）→ 不拦（非交易不适用）。"""
    d = {"action": "hold", "symbol": "XAUUSD=X", "reasoning": "观望。"}
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert not any(b["type"] == "hard_block_no_margin_change" for b in blocks)


# ---------------- ④ hard-block 不扣款 ----------------
def test_hard_block_forces_hold_and_no_penalty():
    """hard-block → 强制 hold + 落地惩罚 flags 空（不扣余额、不滚债）。"""
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "看多黄金。"}  # 无边际 → discipline 拦
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert blocks
    assert out["action"] == "hold"                 # 强制 hold
    assert out.get("discipline_blocks")
    # 落地为 hold（不交易）→ 惩罚 flags 空（不扣）
    assert dec._compute_penalty_flags(out, [], {"score": 40}, {}, {},
                                      {"status": "ok", "action": "hold"}) == []


# ---------------- ⑤ 审查仍 fail-closed ----------------
def test_discipline_does_not_swallow_gate(monkeypatch):
    """discipline 拦截后 CorrectionAgent 审查仍跑（_correction_gate 不被吞，blocked → 更严）。"""
    calls = []

    def _review(self, ctx):
        calls.append(1)
        return {"verdict": "blocked", "errors": [{"type": "coverage", "msg": "x"}],
                "missing_queries": []}

    monkeypatch.setattr(dec.CorrectionAgent, "review", _review)
    d = {"action": "open", "symbol": "XAUUSD=X", "side": "buy", "qty": 1,
         "reasoning": "看多黄金。"}  # 无边际 → discipline 拦
    out, blocks = dec._enforce_decision_discipline(d, {})
    assert out["action"] == "hold" and blocks
    # _enforce 是纯校验（不吞审查）；审查在 run_sim_round 后续 _correction_gate 调用
    # 此处验证 _correction_gate 在 discipline 拦截后仍被触发（fail-closed 保持严格）
    final, chain = dec._correction_gate("测试", out, {}, [], [], {}, 1, [],
                                        ("", "", "", "", "", ""))
    assert calls == [1]                      # 审查确实被调用
    assert final["action"] == "hold"         # blocked → 更严（仍 hold）
    assert chain[-1]["verdict"] == "blocked"
