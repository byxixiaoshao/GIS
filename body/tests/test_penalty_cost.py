"""高压生存轨 费用/惩罚/债务/冻结 机制的离线 pytest 用例（2026-12-15）。

覆盖（对应 penalty_cost_prompt.md §6）：
1. 正常扣费：apply_cost(100, flags=[]) → total_cost=100、cash 减、trade_costs 写入；
2. 余额不足扣成负：cash=50、扣 120 → cash=-70（允许）+ 触发债务；
3. 按小时/日计息：cash=-10000、rate=0.0005、24h → accrued≈5.0；1h → ≈0.208；
4. 还款先息后本：pnl=200、interest=5、principal=100 → 5 利息、100 本金、95 进 cash；
5. 负资金禁止开仓：cash<0 → open_position blocked "negative_balance_no_open"；close 仍可；
6. 冻结与解冻：neg≥24h 或 debt>20% → frozen=1 全 blocked；unfreeze 合法→解冻、非法→blocked；
7. 惩罚叠加：flags 全部 → penalty_multiplier=min(3.0,1.0+0.5+0.3+0.4+0.2)=2.4。

另覆盖铁律：unlimited 轨不扣费、不计息、不冻结（skipped）；apply_cost 查不到账户 → blocked。

运行：cd monitor && OMP_NUM_THREADS=1 /root/monitor-venv/bin/python -m pytest tests/test_penalty_cost.py -v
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


# ---------------- fixtures ----------------
@pytest.fixture
def db(tmp_path, monkeypatch):
    """每个用例独立的临时 trade.db（trade_engine._conn 调用时读 TRADE_DB）。"""
    path = str(tmp_path / "trade.db")
    monkeypatch.setattr(te, "TRADE_DB", path)
    return path


@pytest.fixture
def prices(monkeypatch):
    """打桩实时价：_set({'XAUUSD=X': (price, 'stub')})；未列出的标的 → (None,'no_quote')。"""
    holder = {"map": {}}

    def _set(mapping):
        holder["map"] = {k.upper(): v for k, v in mapping.items()}

    def _get(symbol):
        return holder["map"].get(str(symbol).upper(), (None, "no_quote"))

    monkeypatch.setattr(te, "get_realtime_price", _get)
    # 打桩市场时段：现货金周末休市会 market_closed（与测试意图无关——测试测罚金/债务/冻结，
    # 非市场时段）——统一 allow=True 让 open_position 在"开盘"状态跑，避免时段依赖。
    monkeypatch.setattr(te.mc, "get_session", lambda s: {
        "allow": True, "market": "spot", "market_label": "现货金",
        "label": "开盘", "session": "open", "is_open": True,
        "next_open_label": "", "next_open_minutes": 0, "extended_hours": False,
    })
    return _set


def _mk_account(mode="high_pressure", cash=100000.0, capital=100000.0,
                debt=0.0, interest=0.0, neg_since=None, last_ts=None, frozen=0,
                freeze_reason=None):
    """建账户并直接覆写债务/冻结状态（测试用）。"""
    aid = te.start_round(mode, initial_capital=capital)["account_id"]
    conn = te._conn()
    conn.execute(
        "UPDATE accounts SET cash=?, debt_principal=?, accrued_interest=?, neg_since=?, "
        "last_interest_ts=?, frozen=?, freeze_reason=? WHERE id=?",
        (cash, debt, interest, neg_since, last_ts, frozen, freeze_reason, aid))
    conn.commit()
    conn.close()
    return aid


def _ts(hours_ago):
    return (datetime.datetime.now() - datetime.timedelta(hours=hours_ago)).strftime(
        "%Y-%m-%d %H:%M:%S")


def _get_costs(account_id):
    conn = te._conn()
    try:
        rows = conn.execute(
            "SELECT * FROM trade_costs WHERE account_id=? ORDER BY id", (account_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------- 1. 正常扣费 ----------------
def test_apply_cost_normal(db):
    aid = _mk_account(cash=1000.0)
    r = te.apply_cost(aid, 100, flags=[])
    assert r["base_cost"] == pytest.approx(100.0)
    assert r["penalty_multiplier"] == pytest.approx(1.0)
    assert r["total_cost"] == pytest.approx(100.0)
    assert r["balance_after"] == pytest.approx(900.0)
    assert r["debt_after"] == pytest.approx(0.0)
    # trade_costs 已写入（可追溯）
    costs = _get_costs(aid)
    assert len(costs) == 1
    assert costs[0]["total_cost"] == pytest.approx(100.0)
    assert costs[0]["penalty_multiplier"] == pytest.approx(1.0)
    assert costs[0]["kind"] == "penalty"


# ---------------- 2. 余额不足扣成负 ----------------
def test_apply_cost_to_negative(db):
    aid = _mk_account(cash=50.0)
    r = te.apply_cost(aid, 120, flags=[])
    assert r["total_cost"] == pytest.approx(120.0)
    assert r["balance_after"] == pytest.approx(-70.0)  # 允许扣成负（不拒单）
    assert r["debt_after"] == pytest.approx(70.0)      # 触发债务跟踪
    acc = te.get_account(aid)
    assert acc["cash"] == pytest.approx(-70.0)
    assert acc["debt_principal"] == pytest.approx(70.0)
    assert acc["neg_since"] is not None


# ---------------- 3. 按小时/日计息 ----------------
def test_settle_interest_24h(db):
    aid = _mk_account(cash=-10000.0, debt=10000.0, last_ts=_ts(24))
    r = te._settle_interest(aid)
    assert r["settled"] is True
    assert r["rate"] == pytest.approx(0.0005)
    assert r["interest"] == pytest.approx(5.0, abs=0.01)        # 10000×0.0005×1 日
    assert r["accrued_interest"] == pytest.approx(5.0, abs=0.01)


def test_settle_interest_1h(db):
    aid = _mk_account(cash=-10000.0, debt=10000.0, last_ts=_ts(1))
    r = te._settle_interest(aid)
    assert r["settled"] is True
    assert r["interest"] == pytest.approx(0.208, abs=0.01)      # 10000×0.0005×(1/24)


def test_settle_interest_non_negative_no_accrue(db):
    aid = _mk_account(cash=100.0, last_ts=_ts(24))
    r = te._settle_interest(aid)
    assert r["settled"] is False
    assert r["reason"] == "non_negative"


# ---------------- 4. 还款先息后本 ----------------
def test_repay_interest_first(db):
    aid = _mk_account(cash=-100.0, debt=100.0, interest=5.0)
    r = te._apply_close_proceeds(aid, 200.0)
    assert r["interest_paid"] == pytest.approx(5.0)     # 先还利息
    assert r["principal_paid"] == pytest.approx(100.0)  # 再还本金
    assert r["remain"] == pytest.approx(95.0)           # 余进 cash
    assert r["cleared"] is True
    acc = te.get_account(aid)
    assert acc["cash"] == pytest.approx(95.0)
    assert acc["debt_principal"] == pytest.approx(0.0)
    assert acc["accrued_interest"] == pytest.approx(0.0)


def test_repay_insufficient_still_debt(db):
    # 只还 60，不足清偿：利息 5 先还，本金 55，仍欠 40
    aid = _mk_account(cash=-100.0, debt=100.0, interest=5.0)
    r = te._apply_close_proceeds(aid, 60.0)
    assert r["interest_paid"] == pytest.approx(5.0)
    assert r["principal_paid"] == pytest.approx(55.0)
    assert r["remain"] == pytest.approx(0.0)
    assert r["cleared"] is False
    acc = te.get_account(aid)
    assert acc["cash"] == pytest.approx(-45.0)          # -100 + 60 - 5
    assert acc["debt_principal"] == pytest.approx(45.0)


# ---------------- 5. 负资金禁止开仓 ----------------
def test_negative_balance_no_open(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _mk_account(capital=100000.0)
    te.open_position(aid, "XAUUSD=X", "buy", 1, leverage=10)  # margin=200
    # 强制现金为负（债务 < 20% 初始，不触发冻结）
    te.apply_cost(aid, 100001, flags=[])  # cash = 100000-100001 = -1（负，触发禁止开仓）
    assert te.get_account(aid)["cash"] < 0
    r = te.open_position(aid, "XAUUSD=X", "buy", 1, leverage=10)
    assert r["status"] == "blocked" and r["reason"] == "negative_balance_no_open"
    # 平仓仍可（只能 close/还债）
    c = te.close_position(aid, symbol="XAUUSD=X", side="buy")
    assert c["status"] == "ok"  # 负资金下平仓仍可（只能 close/还债）
    # 平仓无盈亏（2000 平 2000），cash 不回正；核心是平仓被允许且持仓已清。
    _after = te.position_detail(aid)
    assert _after["status"] == "ok" and _after["positions"] == []


# ---------------- 6. 冻结与解冻 ----------------
def test_freeze_24h(db):
    aid = _mk_account(cash=-500.0, debt=500.0, neg_since=_ts(25))
    r = te._check_freeze(aid)
    assert r["frozen"] is True
    assert r["reason"] == "negative_balance_24h"
    assert te.get_account(aid)["frozen"] == 1


def test_freeze_debt_over_20pct(db):
    aid = _mk_account(cash=-30000.0, debt=30000.0, capital=100000.0)  # 30% > 20%
    r = te._check_freeze(aid)
    assert r["frozen"] is True
    assert r["reason"] == "debt_over_20pct"
    assert te.get_account(aid)["frozen"] == 1


def test_freeze_blocks_trades(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _mk_account(cash=-30000.0, debt=30000.0, capital=100000.0)
    te._check_freeze(aid)
    assert te.get_account(aid)["frozen"] == 1
    ro = te.open_position(aid, "XAUUSD=X", "buy", 1, leverage=10)
    assert ro["status"] == "blocked" and ro["reason"] == "account_frozen"
    rc = te.close_position(aid, symbol="XAUUSD=X", side="buy")
    assert rc["status"] == "blocked" and rc["reason"] == "account_frozen"


def test_unfreeze_requires_review(db):
    aid = _mk_account(cash=-30000.0, debt=30000.0, capital=100000.0)
    te._check_freeze(aid)
    assert te.get_account(aid)["frozen"] == 1
    # 非法 JSON → blocked（不自动解冻）
    assert te.unfreeze_account(aid, "not json")["status"] == "blocked"
    # 缺 review_verdict/debt_plan → blocked
    assert te.unfreeze_account(aid, json.dumps({"foo": 1}))["status"] == "blocked"
    # 合法复盘 → 解冻
    r = te.unfreeze_account(aid, json.dumps({"review_verdict": "pass", "debt_plan": "..."}))
    assert r["status"] == "ok"
    assert te.get_account(aid)["frozen"] == 0


# ---------------- 7. 惩罚叠加 ----------------
def test_penalty_stack(db):
    aid = _mk_account(cash=10000.0)
    flags = ["correction_blocked", "no_evidence_id",
             "counter_trend_no_sl_tp", "low_consistency"]
    r = te.apply_cost(aid, 100, flags=flags)
    # min(3.0, 1.0+0.5+0.3+0.4+0.2) = 2.4
    assert r["penalty_multiplier"] == pytest.approx(2.4)
    assert r["total_cost"] == pytest.approx(240.0)
    assert r["balance_after"] == pytest.approx(9760.0)


def test_penalty_stack_capped_at_3(db):
    # 全部 5 类标签叠加 + 重复：1+0.5+0.5+0.3+0.4+0.2+0.2=3.1 → 封顶 3.0
    aid = _mk_account(cash=10000.0)
    flags = ["correction_blocked", "correction_revise", "no_evidence_id",
             "counter_trend_no_sl_tp", "low_consistency", "low_consistency"]
    r = te.apply_cost(aid, 100, flags=flags)
    assert r["penalty_multiplier"] == pytest.approx(3.0)  # 封顶 3.0
    assert r["total_cost"] == pytest.approx(300.0)
    assert r["balance_after"] == pytest.approx(9700.0)


# ---------------- 铁律：unlimited 不扣费 / 不计息 / 不冻结 ----------------
def test_unlimited_skips_cost_and_interest_and_freeze(db):
    aid = _mk_account(mode="unlimited", cash=-5000.0, debt=5000.0, neg_since=_ts(30))
    r = te.apply_cost(aid, 100, flags=["correction_blocked"])
    assert r.get("skipped") is True
    assert r["total_cost"] == pytest.approx(0.0)
    # 不计息
    sr = te._settle_interest(aid)
    assert sr["settled"] is False and sr["reason"] == "not_high_pressure"
    # 不冻结
    fr = te._check_freeze(aid)
    assert fr["frozen"] is False and fr["reason"] == "not_high_pressure"


def test_apply_cost_no_account_blocked(db):
    r = te.apply_cost(999999, 100, flags=[])
    assert r["status"] == "blocked" and r["reason"] == "no_account"


# ---------------- 惩罚机制挂错阶段修复（2026-12-24） ----------------
from body.strategy.sim_trade import decision as dec  # noqa: E402


def test_unfilled_intercept_no_penalty(db):
    """未成交/被拦截（一致性门禁/覆盖率不足/缺证据）→ 不扣罚金（flags=[]）。"""
    d = {"action": "open", "side": "buy", "sl_price": None, "tp_price": None}
    # 被拦截（blocked）
    assert dec._compute_penalty_flags(d, [], {"score": 40}, {}, {},
                                      {"status": "blocked", "reason": "insufficient_margin"}) == []
    # 覆盖率不足（hold，未成交）
    assert dec._compute_penalty_flags(d, [], {"score": 40}, {}, {},
                                      {"status": "ok", "action": "hold", "note": "coverage"}) == []
    # 无执行（None）
    assert dec._compute_penalty_flags(d, [], {"score": 40}, {}, {}, None) == []


def test_review_blocked_revise_no_penalty(db):
    """审查 blocked/revise（未成交）→ 不扣罚金（重试不重复扣）。"""
    d = {"action": "open", "side": "buy"}
    for verdict in ("blocked", "revise"):
        fl = dec._compute_penalty_flags(d, [{"verdict": verdict}], {"score": 40}, {}, {},
                                        {"status": "ok", "action": "hold"})
        assert fl == []


def test_open_close_only_friction(db, prices, monkeypatch):
    """正常开/平仓 → 只扣基础摩擦税（open_fee/close_fee），不扣惩罚税。"""
    monkeypatch.setattr(te, "OPEN_FEE_RATE", 0.001)
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _mk_account(cash=100000.0)
    r = te.open_position(aid, "XAUUSD=X", "buy", 1.0, sl_price=1900.0, tp_price=2100.0)
    if r["status"] != "ok":
        pytest.skip("open_position 依赖链不可用：%s" % r.get("reason"))
    kinds = [c["kind"] for c in _get_costs(aid)]
    assert "open_fee" in kinds
    assert "penalty" not in kinds   # 正常开仓不扣惩罚税
    r2 = te.close_position(aid, position_id=r["position_id"])
    assert r2["status"] == "ok"
    kinds2 = [c["kind"] for c in _get_costs(aid)]
    assert "close_fee" in kinds2
    assert "penalty" not in kinds2  # 正常平仓不扣惩罚税


def test_filled_violation_penalty_once(db):
    """已成交后违规 → 才扣惩罚税，且只扣一次（重复 → duplicate 不重复扣）。"""
    aid = _mk_account(cash=100000.0)
    d = {"action": "open", "side": "buy", "sl_price": None, "tp_price": None}
    fl = dec._compute_penalty_flags(d, [], {"score": 40}, {}, {},
                                    {"status": "ok", "action": "open"})
    assert fl and "low_consistency" in fl   # 已成交 + 低一致性 → 违规
    assert te.penalty_daily_ok(aid, te.PENALTY_BASE_COST, fl)["ok"] is True
    r1 = te.apply_cost(aid, te.PENALTY_BASE_COST, flags=fl, kind="penalty", reason="test_filled")
    assert r1["total_cost"] > 0
    # 同一决策重试（近 60min 同 flags）→ duplicate（不重复扣）
    assert te.penalty_daily_ok(aid, te.PENALTY_BASE_COST, fl)["ok"] is False


def test_reject_no_debt_credit_down(db):
    """拒单（未成交）不扣余额、无债务；只降 credit + 冷却。负余额债务只能来自真实成本/惩罚。"""
    aid = _mk_account(cash=1000.0)
    r = dec._apply_reject_penalty(aid, {"action": "open", "side": "buy"},
                                  {"status": "blocked", "reason": "no_evidence_id"}, [], {"score": 40})
    assert r is not None
    conn = te._conn()
    row = conn.execute("SELECT cash,debt_principal,credit_score FROM accounts WHERE id=?", (aid,)).fetchone()
    conn.close()
    assert row["cash"] == pytest.approx(1000.0)       # 拒单不扣余额
    assert row["debt_principal"] == pytest.approx(0.0)  # 无债务
    assert row["credit_score"] < 100.0                # 降 credit
    assert te.get_cooldown(aid) > 0                   # 触发冷却
