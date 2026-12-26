"""双轨制模拟交易系统（trade_engine + 权限隔离）的离线 pytest 用例。

覆盖（对应规范验收清单）：
- 权限铁律：子 Agent 白名单只含只读函数；调 open/close/mcp_trade_* 抛 PermissionError；
  全局扫描所有子 Agent 白名单无交易写函数。
- 开平仓/净值：开仓占保证金、平仓结算已实现盈亏、净值随之变动。
- 保证金核算：notional = qty×合约乘数×price；margin = notional/杠杆（外汇/期货/现货/股票）。
- 参数校验：invalid_side / invalid_qty / unknown_contract / insufficient_margin。
- fail-closed 价格：取不到实时价 → blocked no_quote，绝不估算。
- 高压强平：净值 ≤ 0.8×初始资金 → 强平全部 + 结束该局（stop_loss）。
- 盈利目标：净值 ≥ 1.2×初始资金 → 达标止盈结束（target_reached）。
- 胜率：盈利平仓数/已平仓数（仅已实现）。
- USDCNY=X / CL=F 链路：外汇乘数 100000 / 期货乘数 1000，杠杆默认 20/10。

运行：cd monitor && OMP_NUM_THREADS=1 /root/monitor-venv/bin/python -m pytest tests/test_trade_engine.py -v
"""
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))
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
    """打桩实时价并固定测试交易时段，避免测试随真实盘中/闭市时间变化。"""
    holder = {"map": {}}
    monkeypatch.setattr(te.mc, "get_session", lambda symbol: {
        "market": "test", "market_label": "测试市场", "session": "open",
        "is_open": True, "allow": True, "label": "测试时段放行",
        "extended_hours": False, "detail": {}, "next_open_minutes": None,
        "next_open_label": None})

    def _set(mapping):
        holder["map"] = {k.upper(): v for k, v in mapping.items()}

    def _get(symbol):
        return holder["map"].get(str(symbol).upper(), (None, "no_quote"))

    monkeypatch.setattr(te, "get_realtime_price", _get)
    return _set


def _new_round(mode="high_pressure", capital=100000.0, profit_target_ratio=None):
    return te.start_round(mode, initial_capital=capital,
                          profit_target_ratio=profit_target_ratio)["account_id"]


# ---------------- 权限铁律 ----------------
def test_sub_agent_whitelist_is_readonly():
    at = _import_agent_tree()
    sta = at.SimTradeAgent()
    assert set(sta.tools) == {"get_account_summary", "get_position_detail"}


def test_sub_agent_cannot_trade():
    at = _import_agent_tree()
    sta = at.SimTradeAgent()
    for fn in ("open_position", "close_position", "mcp_trade_open", "mcp_trade_close"):
        with pytest.raises(PermissionError):
            sta._allowed(fn)


def test_no_write_function_in_any_whitelist():
    at = _import_agent_tree()
    write_markers = ("open_position", "close_position", "mcp_trade", "force_close")
    bad = []
    for name, cls in at.ALL_AGENTS.items():
        for t in getattr(cls, "tools", []):
            if any(m in t.lower() for m in write_markers):
                bad.append((name, t))
    assert bad == [], "子 Agent 白名单出现交易写函数：%s" % bad


def _import_agent_tree():
    from body.scheduler import agent_tree as at
    return at


# ---------------- 开平仓 / 净值 ----------------
def test_open_close_and_equity(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round()
    r = te.open_position(aid, "XAUUSD=X", "buy", 10, leverage=10)
    assert r["status"] == "ok"
    assert r["margin"] == pytest.approx(2000.0)  # 10×1×2000/10
    eq = te.compute_equity(aid)
    assert eq["cash"] == pytest.approx(98000.0)
    assert eq["margin_total"] == pytest.approx(2000.0)
    assert eq["equity"] == pytest.approx(100000.0)  # 无浮动时净值=初始
    # 价格上涨后平仓 → 已实现盈利入现金
    prices({"XAUUSD=X": (2100.0, "stub")})
    c = te.close_position(aid, symbol="XAUUSD=X", side="buy")
    assert c["status"] == "ok"
    assert c["closed"][0]["realized_pnl"] == pytest.approx(1000.0)  # 10×(2100-2000)
    eq2 = te.compute_equity(aid)
    assert eq2["cash"] == pytest.approx(101000.0)
    assert eq2["equity"] == pytest.approx(101000.0)  # 初始 + 已实现盈利 1000
    assert te.get_active_account() is not None  # 仍在局中


# ---------------- 保证金核算（合约乘数） ----------------
def test_margin_by_contract_class(db, prices):
    prices({"USDCNY=X": (7.2, "stub"), "CL=F": (80.0, "stub"), "AAPL": (200.0, "stub")})
    aid = _new_round(capital=10_000_000.0)
    # 外汇：notional = 1×100000×7.2 = 720000，杠杆默认 20 → margin 36000
    fx = te.open_position(aid, "USDCNY=X", "buy", 1, leverage=20,
                          sl_price=7.0, tp_price=7.5)
    assert fx["status"] == "ok"
    assert fx["notional"] == pytest.approx(720000.0)
    assert fx["margin"] == pytest.approx(36000.0)
    # 期货：notional = 1×1000×80 = 80000，杠杆默认 10 → margin 8000
    fu = te.open_position(aid, "CL=F", "buy", 1, leverage=10,
                          sl_price=70.0, tp_price=100.0)
    assert fu["notional"] == pytest.approx(80000.0)
    assert fu["margin"] == pytest.approx(8000.0)
    # 股票：乘数 1，杠杆默认 1 → margin = notional
    st = te.open_position(aid, "AAPL", "buy", 10, leverage=1,
                          sl_price=180.0, tp_price=240.0)
    assert st["notional"] == pytest.approx(2000.0)
    assert st["margin"] == pytest.approx(2000.0)


def test_leverage_default_and_clamp(db, prices):
    prices({"GC=F": (2000.0, "stub")})
    aid = _new_round(capital=10_000_000.0)  # 资金充足，避免连开保证金不足
    # 未给杠杆 → 期货默认 10；越界 clamp 到 [1,30]
    assert te.open_position(aid, "GC=F", "buy", 1)["leverage"] == 10
    assert te.open_position(aid, "GC=F", "buy", 1, leverage=50)["leverage"] == 30
    assert te.open_position(aid, "GC=F", "buy", 1, leverage=1)["leverage"] == 1


# ---------------- 参数校验 / fail-closed ----------------
def test_invalid_side(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round()
    r = te.open_position(aid, "XAUUSD=X", "hold", 1)
    assert r["status"] == "blocked" and r["reason"] == "invalid_side"


def test_invalid_qty(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round()
    for bad in (0, -1):
        r = te.open_position(aid, "XAUUSD=X", "buy", bad)
        assert r["status"] == "blocked" and r["reason"] == "invalid_qty"


def test_unknown_contract(db, prices):
    prices({"NG=F": (3.0, "stub")})
    aid = _new_round()
    r = te.open_position(aid, "NG=F", "buy", 1)
    assert r["status"] == "blocked" and r["reason"] == "unknown_contract"


def test_fail_closed_no_quote(db, prices):
    prices({})  # 无价
    aid = _new_round()
    r = te.open_position(aid, "XAUUSD=X", "buy", 1)
    assert r["status"] == "blocked" and r["reason"] == "no_quote"


def test_insufficient_margin(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round(capital=10000.0)
    # 1 手黄金名义 2000、杠杆 1 → 保证金 2000；qty=100 → 名义 200000/杠杆1 → 超出净值
    r = te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=1)
    assert r["status"] == "blocked" and r["reason"] == "insufficient_margin"


# ---------------- 高压强平 / 盈利目标 ----------------
def test_high_pressure_stop_loss(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round("high_pressure")
    te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=10)
    # 价格暴跌 → 净值 < 80% 初始 → 强平并结束
    prices({"XAUUSD=X": (1750.0, "stub")})
    res = te.check_round(aid)
    assert res["triggered"] == "stop_loss"
    assert te.get_active_account() is None  # 局已结束
    assert te.recent_runs()[-1]["result"] == "stop_loss"


def test_high_pressure_target_reached(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    # 指定 20% 利润目标（净值达初始资金的 1.2 倍）；默认 1.2 表示利润目标为初始资金的 120%。
    aid = _new_round("high_pressure", profit_target_ratio=0.2)
    te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=10,
                     sl_price=1900.0, tp_price=2500.0)
    prices({"XAUUSD=X": (2250.0, "stub")})
    res = te.check_round(aid)
    assert res["triggered"] == "target_reached"
    assert te.get_active_account() is None
    assert te.recent_runs()[-1]["result"] == "target_reached"


def test_no_trigger_in_band(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round("high_pressure")
    te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=10)
    prices({"XAUUSD=X": (2020.0, "stub")})  # 小幅波动，不触及 0.8/1.2
    res = te.check_round(aid)
    assert res["triggered"] is None
    assert te.get_active_account() is not None


def test_unlimited_no_force_close(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = _new_round("unlimited")
    te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=10)
    prices({"XAUUSD=X": (500.0, "stub")})  # 巨亏但不强平（无限资金轨）
    res = te.check_round(aid)
    assert res["triggered"] is None
    assert te.get_active_account() is not None


# ---------------- 胜率 ----------------
def test_win_rate(db, prices):
    prices({"XAUUSD=X": (2000.0, "stub"), "CL=F": (80.0, "stub")})
    aid = _new_round()
    te.open_position(aid, "XAUUSD=X", "buy", 10, leverage=10)
    prices({"XAUUSD=X": (2100.0, "stub"), "CL=F": (80.0, "stub")})
    te.close_position(aid, symbol="XAUUSD=X", side="buy")  # 赢 1000
    te.open_position(aid, "CL=F", "buy", 1, leverage=10)
    prices({"XAUUSD=X": (2100.0, "stub"), "CL=F": (70.0, "stub")})
    te.close_position(aid, symbol="CL=F", side="buy")  # 亏 10000
    wr = te.win_rate(aid)
    assert wr["closed_count"] == 2 and wr["wins"] == 1
    assert wr["win_rate"] == pytest.approx(0.5)


# ---------------- BUG-4：settle_all_active 周期触发逐笔 TP 自动平仓 ----------------
def test_settle_all_active_triggers_tp(db, prices):
    """BUG-4：价越 TP → settle_all_active（30 分钟周期）触发逐笔 TP 自动平仓。

    此前 check_round 仅在开/平仓时调用，价越 TP 不自动平仓（利润回吐风险）；
    settle_all_active 现调用 check_round，周期触发 SL/TP/强平/止盈。
    """
    prices({"CL=F": (80.0, "stub")})
    aid = _new_round("high_pressure")
    r = te.open_position(aid, "CL=F", "buy", 1, leverage=10, tp_price=83.5)
    assert r["status"] == "ok", r
    # 价越 TP（用户报告 84.412 > TP 83.5）
    prices({"CL=F": (84.412, "stub")})
    res = te.settle_all_active()
    assert res["settled"] >= 1
    summ = te.account_summary(aid)
    assert summ["open_positions"] == 0, "价越 TP 后 settle_all_active 应自动平仓"


def test_settle_all_active_triggers_sl(db, prices):
    """BUG-4：价越 SL → settle_all_active 触发逐笔 SL 自动平仓。"""
    prices({"CL=F": (80.0, "stub")})
    aid = _new_round("high_pressure")
    r = te.open_position(aid, "CL=F", "buy", 1, leverage=10, sl_price=78.0)
    assert r["status"] == "ok", r
    prices({"CL=F": (77.0, "stub")})
    res = te.settle_all_active()
    assert res["settled"] >= 1
    summ = te.account_summary(aid)
    assert summ["open_positions"] == 0, "价越 SL 后 settle_all_active 应自动平仓"


# ---------------- BUG-5：wake_list 直接读 wake_tasks 表（与 DB 一致） ----------------
def test_wake_list_matches_db(db):
    """BUG-5：wake_list 直接读 wake_tasks 表，与 DB pending 一致（无内存任务混入/无垃圾标题）。"""
    r = te.register_wake(instruction="BUG-5 测试唤醒", in_seconds=3600, title="BUG-5测试")
    assert r["status"] == "ok", r
    lw = te.list_wakes("pending")
    assert any(t.get("id") == r["task_id"] for t in lw), "wake_list 应包含刚注册的 pending 任务"
    assert all(t["status"] == "pending" for t in lw), "wake_list pending 过滤正确"
    assert all("限流补审" not in (t.get("title") or "") for t in lw), "无垃圾标题"
