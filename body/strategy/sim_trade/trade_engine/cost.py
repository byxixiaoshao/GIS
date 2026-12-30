"""模拟交易引擎 · cost 模块（trade_engine/ 包拆分，行为零改动）。"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta


log = logging.getLogger("trade_engine")

def _pkg():
    """经包查找：测试 monkeypatch te.X 时调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.trade_engine as _t
    return _t

_FLAG_PENALTY = {
    "correction_blocked": 0.5,
    "correction_revise": 0.5,
    "no_evidence_id": 0.3,
    "counter_trend_no_sl_tp": 0.4,
    "low_consistency": 0.2,
}


_PENALTY_MAX_MULTIPLIER = 3.0


_DEBT_RATE_DEFAULT = 0.0005


_DEBT_RATE_FROZEN = 0.001


_FREEZE_HOURS = 24


_FREEZE_DEBT_RATIO = 0.20


OPEN_FEE_RATE = 0.0          # 开/平仓摩擦税（可配，0=关闭摩擦税；如 0.001=0.1%×名义价值）


PENALTY_BASE_COST = 100.0    # 门禁/审查惩罚基础金额（可配）


PENALTY_DAILY_CAP = 300.0    # 惩罚税每日上限（可配）；单次封顶 PENALTY_BASE_COST×3.0


_REJECT_FLAGS = {"correction_blocked", "correction_revise", "no_evidence_id"}



def apply_cost(account_id, amount, flags=None, kind='penalty', reason=''):
    """统一扣款入口（高压轨）。允许扣成负；明细写 trade_costs。

    amount: 基础摩擦税（如 0.1%×名义价值，可配）；flags: 惩罚标签列表。
    倍率 = min(3.0, 1.0 + Σ FLAG_PENALTY[f])；total = amount × 倍率；cash -= total。
    cash<0 → 触发债务（debt_principal 跟踪 + neg_since）；cash>=0 → 债务清零停止计息。
    unlimited 轨不扣费（skipped=True）。fail-closed：查不到账户 → blocked。
    返回 {"base_cost","penalty_multiplier","total_cost","balance_after","debt_after"[,"skipped"][,"status"]}。
    """
    row = _pkg()._get_account_row(account_id)
    if not row:
        return {'status': 'blocked', 'reason': 'no_account'}
    if row['mode'] != 'high_pressure':
        return {'base_cost': 0.0, 'penalty_multiplier': 1.0, 'total_cost': 0.0, 'balance_after': round(row['cash'] or 0.0, 6), 'debt_after': 0.0, 'skipped': True}
    flags = flags or []
    mult, total, cash = _apply_cost_math(amount, flags, row['cash'] or 0.0)
    debt = row['debt_principal'] or 0.0
    neg_since = row['neg_since']
    conn = _pkg()._conn()
    try:
        debt = _apply_cost_update_account(conn, account_id, cash, debt, neg_since)
        conn.commit()
    finally:
        conn.close()
    conn = _pkg()._conn()
    try:
        _apply_cost_insert_cost(conn, account_id, kind, amount, mult, total, cash, debt, flags, reason)
        conn.commit()
    finally:
        conn.close()
    _apply_cost_finalize(account_id, cash, total, debt, amount, mult, kind, flags, reason)
    return {'base_cost': round(float(amount or 0.0), 6), 'penalty_multiplier': mult, 'total_cost': total, 'balance_after': cash, 'debt_after': debt}

def _apply_cost_math(amount, flags, cash_before):
    """惩罚倍率 + 成本核算（纯计算，typed code）。返回 (mult, total, cash)。"""
    mult = 1.0
    for f in flags:
        mult += _FLAG_PENALTY.get(f, 0.0)
    mult = min(_PENALTY_MAX_MULTIPLIER, mult)
    total = round(float(amount or 0.0) * mult, 6)
    cash = round(cash_before - total, 6)
    return (mult, total, cash)

def _apply_cost_update_account(conn, account_id, cash, debt, neg_since):
    """更新账户现金/债务（cash<0 记 neg_since；>=0 清债）。返回更新后 debt。"""
    if cash < 0:
        debt = max(debt, abs(cash))
        if not neg_since:
            conn.execute('UPDATE accounts SET cash=?, debt_principal=?, neg_since=? WHERE id=?', (cash, debt, _pkg()._now(), account_id))
        else:
            conn.execute('UPDATE accounts SET cash=?, debt_principal=? WHERE id=?', (cash, debt, account_id))
    else:
        conn.execute('UPDATE accounts SET cash=?, debt_principal=0, accrued_interest=0, last_interest_ts=NULL, neg_since=NULL WHERE id=?', (cash, account_id))
    return debt

def _apply_cost_insert_cost(conn, account_id, kind, amount, mult, total, cash, debt, flags, reason):
    """写 trade_costs 明细（可追溯）。"""
    conn.execute('INSERT INTO trade_costs(account_id, ts, kind, base_cost, penalty_multiplier, total_cost, balance_after, debt_after, flags, reason) VALUES(?,?,?,?,?,?,?,?,?,?)', (account_id, _pkg()._now(), kind, round(float(amount or 0.0), 6), mult, total, cash, debt, json.dumps(flags, ensure_ascii=False) if flags else '', reason))

def _apply_cost_finalize(account_id, cash, total, debt, amount, mult, kind, flags, reason):
    """债务/日志/冻结收尾（记账明细 + 冻结判定）。"""
    _pkg()._record_debt_event(account_id, 'incur' if cash < 0 else 'clear', amount=total, balance_after=cash, reason=reason or kind)
    _pkg().log_event(account_id, 'cost', {'kind': kind, 'base_cost': amount, 'multiplier': mult, 'total_cost': total, 'balance_after': cash, 'debt_after': debt, 'flags': flags, 'reason': reason})
    _pkg()._check_freeze(account_id)

def demote_credit(account_id, amount=5, reason=''):
    """拒单降 credit_score（下限0），不扣余额。写 log。返回新 credit_score。"""
    conn = _pkg()._conn()
    try:
        row = conn.execute('SELECT credit_score FROM accounts WHERE id=?', (account_id,)).fetchone()
        if not row:
            return None
        cur = float(row['credit_score'] or 100.0)
        new = max(0.0, cur - float(amount or 5))
        conn.execute('UPDATE accounts SET credit_score=? WHERE id=?', (new, account_id))
        conn.commit()
    finally:
        conn.close()
    _pkg().log_event(account_id, 'reject', {'action': 'demote_credit', 'credit_before': cur, 'credit_after': new, 'amount': amount, 'reason': reason})
    return new

def set_cooldown(account_id, seconds=1800, reason=''):
    """触发冷却（禁开）：cooldown_until = now + seconds。写 log。返回 cooldown_until。"""
    until = _pkg()._now_plus(seconds)
    conn = _pkg()._conn()
    try:
        conn.execute('UPDATE accounts SET cooldown_until=? WHERE id=?', (until, account_id))
        conn.commit()
    finally:
        conn.close()
    _pkg().log_event(account_id, 'cooldown', {'cooldown_until': until, 'seconds': seconds, 'reason': reason})
    return until

def get_cooldown(account_id):
    """剩余冷却秒（>0 禁开）。0=无冷却。"""
    conn = _pkg()._conn()
    row = conn.execute('SELECT cooldown_until FROM accounts WHERE id=?', (account_id,)).fetchone()
    if not row or not row['cooldown_until']:
        return 0
    try:
        end = _pkg()._parse_ts(row['cooldown_until'])
    except Exception:
        return 0
    if not end:
        return 0
    remain = (end - datetime.now()).total_seconds()
    return remain if remain > 0 else 0

def penalty_daily_ok(account_id, base_cost, flags, daily_cap=None, dup_window_min=60):
    """惩罚税每日上限 + 同一决策去重：

    - 当日（自然日）kind=penalty 累计 + 本次 > daily_cap → ok=False reason=daily_cap（不扣）
    - 近 dup_window_min 分钟已有一笔同 flags penalty → ok=False reason=duplicate（不重复扣）
    返回 {"ok": bool, "reason": ""|"daily_cap"|"duplicate"}。
    """
    cap = daily_cap if daily_cap is not None else PENALTY_DAILY_CAP
    conn = _pkg()._conn()
    try:
        today = _pkg()._now()[:10]
        tot = conn.execute("SELECT COALESCE(SUM(total_cost),0) FROM trade_costs WHERE account_id=? AND kind='penalty' AND ts LIKE ?", (account_id, today + '%')).fetchone()[0] or 0
        if float(tot) + float(base_cost or 0) > cap:
            return {'ok': False, 'reason': 'daily_cap'}
        since = _pkg()._now_plus(-dup_window_min * 60)
        rows = conn.execute("SELECT flags FROM trade_costs WHERE account_id=? AND kind='penalty' AND ts>=?", (account_id, since)).fetchall()
        fset = set(flags or [])
        for r in rows:
            try:
                if set(json.loads(r['flags'] or '[]')) == fset:
                    return {'ok': False, 'reason': 'duplicate'}
            except Exception:
                continue
    finally:
        conn.close()
    return {'ok': True, 'reason': ''}

def refund_unfilled_penalties(account_id):
    """冲正未成交罚金（2026-12-24 修正惩罚机制挂错阶段）：

    退回 kind=penalty 中全部为"未成交/拦截"类 flags（correction_*/no_evidence_id）的扣款——
    这些是审查 blocked|revise / 缺 evidence_id / 覆盖不足 / 一致性门禁拦截（未实际开仓）被误扣；
    恢复余额，清除由此产生的负余额债务/利息，写修正日志。

    已成交后违规的 penalty（flags 含 counter_trend_no_sl_tp / low_consistency 且已成交）不冲正。
    返回 {"refunded", "count", "items":[{id,ts,amount,flags}]}。
    """
    conn = _pkg()._conn()
    rows = conn.execute("SELECT id,ts,total_cost,flags FROM trade_costs WHERE account_id=? AND kind='penalty' ORDER BY id", (account_id,)).fetchall()
    refund = []
    for r in rows:
        try:
            fl = set(json.loads(r['flags'] or '[]'))
        except Exception:
            fl = set()
        if fl and fl.issubset(_REJECT_FLAGS):
            refund.append({'id': r['id'], 'ts': r['ts'], 'amount': float(r['total_cost'] or 0), 'flags': r['flags']})
    total = sum((x['amount'] for x in refund))
    row = conn.execute('SELECT cash,debt_principal,accrued_interest FROM accounts WHERE id=?', (account_id,)).fetchone()
    if total <= 0 or not row:
        conn.close()
        return {'refunded': 0.0, 'count': 0, 'items': []}
    cash_before = float(row['cash'] or 0.0)
    cash_after = cash_before + total
    conn.execute('UPDATE accounts SET cash=?, debt_principal=0, accrued_interest=0, last_interest_ts=NULL, neg_since=NULL WHERE id=?', (cash_after, account_id))
    conn.commit()
    _pkg().log_event(account_id, 'correction', {'action': 'refund_unfilled_penalties', 'count': len(refund), 'total': total, 'items': refund, 'balance_before': cash_before, 'balance_after': cash_after, 'note': '冲正未成交罚金（惩罚机制挂错阶段修正）'})
    conn.close()
    return {'refunded': total, 'count': len(refund), 'items': refund}

__all__ = ['apply_cost', '_apply_cost_math', '_apply_cost_update_account', '_apply_cost_insert_cost', '_apply_cost_finalize', 'demote_credit', 'set_cooldown', 'get_cooldown', 'penalty_daily_ok', 'refund_unfilled_penalties', '_FLAG_PENALTY', '_PENALTY_MAX_MULTIPLIER', '_DEBT_RATE_DEFAULT', '_DEBT_RATE_FROZEN', '_FREEZE_HOURS', '_FREEZE_DEBT_RATIO', 'OPEN_FEE_RATE', 'PENALTY_BASE_COST', 'PENALTY_DAILY_CAP', '_REJECT_FLAGS']
