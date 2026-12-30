"""模拟交易引擎 · repay 模块（trade_engine/ 包拆分，行为零改动）。"""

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


def _repay_allocation(proceeds, interest, principal):
    """先息后本分配（纯函数）：从 proceeds 先抵 interest 再抵 principal。

    返回 (interest_paid, principal_paid, remain)。proceeds<=0 → 全零。
    """
    proceeds = max(0.0, float(proceeds or 0.0))
    interest = max(0.0, float(interest or 0.0))
    principal = max(0.0, float(principal or 0.0))
    pay_i = min(interest, proceeds)
    remain = proceeds - pay_i
    pay_p = min(principal, remain)
    remain -= pay_p
    return (pay_i, pay_p, remain)

def _apply_close_proceeds(account_id, proceeds):
    """平仓盈利/入金还款：先还利息再还本金，余下进 cash。仅 high_pressure。

    proceeds: 可用于还款的金额（如 close 的 pnl>0 / 外部入金）。
    记账（typed code）：pay_i 抵利息、pay_p 抵本金（减少 debt_principal，即减少负 cash 的
    名义敞口）、remain 进 cash；cash>=0 时债务清零停止计息。
    返回 {"interest_paid","principal_paid","remain","cash_after","cleared"}。
    proceeds<=0 或非 high_pressure → 不还款（remain=proceeds 原样返回）。
    """
    row = _pkg()._get_account_row(account_id)
    if not row or row['mode'] != 'high_pressure':
        return {'interest_paid': 0.0, 'principal_paid': 0.0, 'remain': float(proceeds or 0.0), 'cash_after': row['cash'] if row else 0.0, 'cleared': False}
    if not proceeds or proceeds <= 0:
        return {'interest_paid': 0.0, 'principal_paid': 0.0, 'remain': float(proceeds or 0.0), 'cash_after': round(row['cash'] or 0.0, 6), 'cleared': (row['cash'] or 0.0) >= 0}
    interest = row['accrued_interest'] or 0.0
    principal = row['debt_principal'] or 0.0
    pay_i, pay_p, remain = _repay_allocation(proceeds, interest, principal)
    new_cash = round((row['cash'] or 0.0) + proceeds - pay_i, 6)
    new_int = round(interest - pay_i, 6)
    new_pri = round(principal - pay_p, 6)
    cleared = new_cash >= 0
    conn = _pkg()._conn()
    try:
        if cleared:
            conn.execute('UPDATE accounts SET cash=?, accrued_interest=0, debt_principal=0, last_interest_ts=NULL, neg_since=NULL WHERE id=?', (new_cash, account_id))
        else:
            conn.execute('UPDATE accounts SET cash=?, accrued_interest=?, debt_principal=?, last_interest_ts=?, neg_since=COALESCE(neg_since, ?) WHERE id=?', (new_cash, new_int, max(0.0, abs(new_cash)), _pkg()._now(), _pkg()._now(), account_id))
        conn.commit()
    finally:
        conn.close()
    if pay_i > 0:
        _pkg()._record_debt_event(account_id, 'repay_interest', amount=pay_i, interest_paid=pay_i, balance_after=new_int, reason='close_proceeds')
    if pay_p > 0:
        _pkg()._record_debt_event(account_id, 'repay_principal', amount=pay_p, principal_paid=pay_p, balance_after=new_pri, reason='close_proceeds')
    if cleared:
        _pkg()._record_debt_event(account_id, 'clear', amount=remain, balance_after=0.0, reason='close_proceeds_cleared')
    return {'interest_paid': round(pay_i, 6), 'principal_paid': round(pay_p, 6), 'remain': round(remain, 6), 'cash_after': new_cash, 'cleared': cleared}

def unfreeze_account(account_id, review_json):
    """人工解冻：需复盘 JSON（含 review_verdict/debt_plan），typed code 校验。

    非法/无复盘 → blocked（不自动解冻）。成功 → frozen=0 + log_event("unfreeze")。
    """
    if isinstance(review_json, str):
        try:
            review = json.loads(review_json)
        except Exception as e:
            return {'status': 'blocked', 'reason': 'invalid_review:非法 JSON: %s' % e}
    elif isinstance(review_json, dict):
        review = review_json
    else:
        return {'status': 'blocked', 'reason': 'invalid_review:review_json 必须为对象或 JSON 字符串'}
    if not (review.get('review_verdict') and review.get('debt_plan')):
        return {'status': 'blocked', 'reason': 'invalid_review:缺少 review_verdict/debt_plan'}
    row = _pkg()._get_account_row(account_id)
    if not row:
        return {'status': 'blocked', 'reason': 'no_account'}
    conn = _pkg()._conn()
    try:
        conn.execute('UPDATE accounts SET frozen=0, frozen_at=NULL, freeze_reason=NULL WHERE id=?', (account_id,))
        conn.commit()
    finally:
        conn.close()
    _pkg()._record_debt_event(account_id, 'unfreeze', amount=0.0, balance_after=round(row['cash'] or 0.0, 6), reason='manual_review')
    _pkg().log_event(account_id, 'unfreeze', {'review_verdict': review.get('review_verdict'), 'debt_plan': review.get('debt_plan')})
    return {'status': 'ok'}

def settle_all_active():
    """后台定时结算：遍历全部未结束的 high_pressure 账户，结算利息 + 冻结判定。

    供后台线程每 ≤1 小时调用一次（_settle_interest 幂等，重复调用安全）。
    返回 {"settled": n, "accounts": [account_id,...]}。
    """
    conn = _pkg()._conn()
    try:
        rows = conn.execute("SELECT id FROM accounts WHERE status='open' AND mode='high_pressure'").fetchall()
    finally:
        conn.close()
    ids = [r['id'] for r in rows]
    for aid in ids:
        try:
            _pkg()._settle_interest(aid)
            _pkg()._check_freeze(aid)
            _pkg().check_round(aid)
        except Exception:
            pass
    return {'settled': len(ids), 'accounts': ids}

__all__ = ['_repay_allocation', '_apply_close_proceeds', 'unfreeze_account', 'settle_all_active']
