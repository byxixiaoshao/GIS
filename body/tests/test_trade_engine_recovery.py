"""临时验证：A（early_close 检查平仓结果）+ B（end_round 幂等）+ C（check_round 原子认领）。

避开 get_recent_history 限流（mock _atr_price），独立验证修复逻辑正确性。验证后删除。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from body.strategy.sim_trade import trade_engine as te  # noqa: E402

import pytest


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


def _closed_session(symbol):
    return {"allow": False, "market": "fx", "session": "break",
            "label": "结算暂停", "market_label": "外汇",
            "next_open_label": "约 30 分钟后开盘"}


def _open_session(symbol):
    return {"allow": True, "market": "fx", "session": "open",
            "label": "交易中", "market_label": "外汇"}


def test_check_round_claim_once(db, prices, monkeypatch):
    """C：target_reached 原子认领一次，第二次不再判定（防高频循环）。"""
    monkeypatch.setattr(te, "_atr_price", lambda symbol, price: 600.0)
    monkeypatch.setattr(te.mc, "get_session", _open_session)
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = te.start_round("high_pressure", initial_capital=100000.0)["account_id"]
    r = te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=10)
    assert r["status"] == "ok"
    prices({"XAUUSD=X": (3500.0, "stub")})
    res1 = te.check_round(aid)
    assert res1.get("triggered") == "target_reached"
    # 认领后账户 ended → 第二次不再判定（防高频循环）
    res2 = te.check_round(aid)
    assert res2.get("triggered") != "target_reached"
    assert te.get_account(aid)["status"] == "ended"


def test_end_round_idempotent(db, prices, monkeypatch):
    """B：end_round 第二次 → already_ended（不重复写）。"""
    monkeypatch.setattr(te, "_atr_price", lambda symbol, price: 600.0)
    monkeypatch.setattr(te.mc, "get_session", _open_session)
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = te.start_round("high_pressure", initial_capital=100000.0)["account_id"]
    te.open_position(aid, "XAUUSD=X", "buy", 100, leverage=10)
    prices({"XAUUSD=X": (3500.0, "stub")})
    te.check_round(aid)
    r = te.end_round(aid, "target_reached", "dup")
    assert r.get("status") == "blocked" and r.get("reason") == "already_ended"


def test_early_close_blocked_when_market_closed(db, prices, monkeypatch):
    """A：闭市提前结束平仓失败 → 不 end_round（账户保持 open，防「ended 但持仓残留」）。"""
    monkeypatch.setattr(te, "_atr_price", lambda symbol, price: 100.0)
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = te.start_round("high_pressure", initial_capital=100000.0)["account_id"]
    te.open_position(aid, "XAUUSD=X", "buy", 1, leverage=10)
    monkeypatch.setattr(te.mc, "get_session", _closed_session)
    r = te.early_close_round(aid)
    assert r.get("status") == "blocked" and r.get("reason") == "close_failed"
    assert te.get_account(aid)["status"] == "open"   # 未结束，持仓残留防护


def test_early_close_force_settle(db, prices, monkeypatch):
    """A+force：闭市强制结算（force=True）绕过闭市 → 平仓成功 + 结束。"""
    monkeypatch.setattr(te, "_atr_price", lambda symbol, price: 100.0)
    monkeypatch.setattr(te.mc, "get_session", _open_session)
    prices({"XAUUSD=X": (2000.0, "stub")})
    aid = te.start_round("high_pressure", initial_capital=100000.0)["account_id"]
    te.open_position(aid, "XAUUSD=X", "buy", 1, leverage=10)
    monkeypatch.setattr(te.mc, "get_session", _closed_session)
    r = te.early_close_round(aid, force=True)
    assert r.get("status") == "ok"
    assert te.get_account(aid)["status"] == "ended"
    # 持仓应清空
    import sqlite3
    conn = sqlite3.connect(te.TRADE_DB)
    n = conn.execute("SELECT COUNT(*) FROM positions WHERE account_id=? AND status='open'",
                     (aid,)).fetchone()[0]
    conn.close()
    assert n == 0
