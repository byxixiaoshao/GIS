"""模拟交易引擎 · trades 模块（trade_engine/ 包拆分，行为零改动）。"""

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


def position_trades(account_id, position_id):
    """持仓买入明细：逐笔买入（时间/数量/成交价/花费）+累计投入，供「买入详情」页展示。

    花费=成交价×数量×乘数（无限轨=全款成本；高压轨=名义敞口，实际占用保证金=名义/杠杆）。
    """
    conn = _pkg()._conn()
    try:
        pos = conn.execute('SELECT * FROM positions WHERE id=? AND account_id=?', (position_id, account_id)).fetchone()
        if not pos:
            return {'status': 'blocked', 'reason': 'position_not_found'}
        pos = dict(pos)
        mult = pos['multiplier'] or 1.0
        lev = pos['leverage'] or 1.0
        rows = conn.execute("SELECT price, qty, created_at FROM trades WHERE account_id=? AND position_id=? AND action='open' ORDER BY id", (account_id, position_id)).fetchall()
        buys, buy_qty_sum, buy_cost_sum = ([], 0.0, 0.0)
        for r in rows:
            qty = r['qty'] or 0.0
            cost = (r['price'] or 0.0) * qty * mult / lev
            buy_qty_sum += qty
            buy_cost_sum += cost
            buys.append({'time': r['created_at'], 'qty': qty, 'price': r['price'], 'cost': round(cost, 2)})
        sells = conn.execute("SELECT price, qty, pnl, created_at FROM trades WHERE account_id=? AND position_id=? AND action='close' ORDER BY id", (account_id, position_id)).fetchall()
        sell_list = [{'time': s['created_at'], 'qty': s['qty'], 'price': s['price'], 'realized_pnl': round(s['pnl'] or 0.0, 2)} for s in sells]
    finally:
        conn.close()
    return {'status': 'ok', 'position': pos, 'buys': buys, 'sells': sell_list, 'buy_qty_sum': round(buy_qty_sum, 8), 'buy_cost_sum': round(buy_cost_sum, 2), 'current_qty': pos['qty'], 'avg_entry_price': pos['entry_price'], 'current_cost': round(pos['margin'], 2), 'multiplier': mult, 'leverage': lev}

def start_round(mode, initial_capital=100000.0, leverage=None, profit_target_ratio=None, deadline=None):
    """开启一局：新建 account + sim_run。mode ∈ {unlimited, high_pressure}。

    deadline 为高压轨的日期限制（'YYYY-MM-DD HH:MM:SS'，可空）：到点 check_round 自动平仓结束
    （result='deadline'）。unlimited 轨无 deadline。
    """
    if mode not in ('unlimited', 'high_pressure'):
        return {'status': 'blocked', 'reason': 'invalid_mode'}
    if initial_capital <= 0:
        return {'status': 'blocked', 'reason': 'invalid_initial_capital'}
    if profit_target_ratio is None:
        profit_target_ratio = _pkg().PROFIT_TARGET_RATIO
    lev = _pkg().clamp_leverage(leverage) if leverage else None
    conn = _pkg()._conn()
    try:
        ts = _pkg()._now()
        cur = conn.execute("INSERT INTO accounts(mode, initial_capital, cash, leverage, profit_target_ratio, deadline, status, created_at) VALUES(?,?,?,?,?,?,'open',?)", (mode, float(initial_capital), float(initial_capital), lev, float(profit_target_ratio), deadline, ts))
        acc_id = cur.lastrowid
        conn.execute("INSERT INTO sim_runs(account_id, mode, initial_capital, leverage, deadline, result, trigger_reason, started_at) VALUES(?,?,?,?,?, 'open', 'round_started', ?)", (acc_id, mode, float(initial_capital), lev, deadline, ts))
        conn.commit()
        _pkg().log_event(acc_id, 'round', {'action': 'start_round', 'mode': mode, 'initial_capital': initial_capital, 'leverage': lev, 'profit_target_ratio': profit_target_ratio, 'deadline': deadline})
        return {'status': 'ok', 'account_id': acc_id, 'mode': mode, 'initial_capital': initial_capital, 'leverage': lev, 'profit_target_ratio': profit_target_ratio, 'deadline': deadline}
    finally:
        conn.close()

def check_round(account_id):
    """高压模式：净值 ≤0.8×初始 → 强平+结束(stop_loss)；净值 ≥盈利目标 → 结束(target_reached)。

    unlimited 不做止损强平。price_ok=False（有持仓取不到价）→ 跳过判断（不据缺失数据强平）。
    入口先做 T51 逐笔 SL/TP（触发即平仓），再账户级强平。
    """
    acc = _pkg().get_account(account_id)
    if not acc or acc['status'] != 'open':
        return {'checked': False, 'reason': 'no_open_account'}
    stops = _pkg()._check_position_stops(account_id)
    eq = _pkg().compute_equity(account_id)
    if eq is None:
        return {'checked': False, 'reason': 'account_not_found'}
    if not eq['price_ok']:
        _pkg().log_event(account_id, 'risk', {'action': 'check_round_skipped', 'reason': 'price_unavailable'})
        return {'checked': False, 'reason': 'price_unavailable', 'equity': eq['equity']}
    initial = acc['initial_capital']
    equity = eq['equity']
    if acc['mode'] == 'high_pressure':
        dl = acc.get('deadline')
        if dl and _pkg()._now() >= dl:
            if _claim_end(account_id):
                _pkg().force_close_all(account_id, 'deadline_reached: now >= %s' % dl)
                end_round(account_id, 'deadline', 'deadline %s reached' % dl)
            return {'checked': False, 'reason': 'already_ending', 'triggered': 'deadline', 'equity': equity, 'deadline': dl}
        stop_line = initial * _pkg().STOP_LOSS_RATIO
        if equity <= stop_line:
            if _claim_end(account_id):
                _pkg().force_close_all(account_id, f'stop_loss: equity {equity} <= {stop_line}')
                end_round(account_id, 'stop_loss', f'equity {equity} <= stop_line {stop_line}')
            return {'checked': False, 'reason': 'already_ending', 'triggered': 'stop_loss', 'equity': equity, 'stop_line': stop_line}
        target = initial * (acc['profit_target_ratio'] or _pkg().PROFIT_TARGET_RATIO)
        if equity - initial >= target:
            if _claim_end(account_id):
                _pkg().force_close_all(account_id, f'take_profit: profit {round(equity - initial, 2)} >= target {target}')
                end_round(account_id, 'target_reached', f'profit {round(equity - initial, 2)} >= target {target}')
            return {'checked': False, 'reason': 'already_ending', 'triggered': 'target_reached', 'equity': equity, 'target': target}
    return {'checked': True, 'triggered': None, 'equity': equity, 'stops': stops}

def end_round(account_id, result, reason):
    """结束一局：accounts.status=ended，写 sim_runs 结果/胜率。

    幂等：sim_runs 已结束（无 ended_at IS NULL 行）→ 不重复写（防高频/并发重复）。
    """
    conn = _pkg()._conn()
    try:
        r = conn.execute('SELECT 1 FROM sim_runs WHERE account_id=? AND ended_at IS NULL LIMIT 1', (account_id,)).fetchone()
        if not r:
            return {'status': 'blocked', 'reason': 'already_ended'}
        ts = _pkg()._now()
        eq = _pkg().compute_equity(account_id)
        wr = _pkg().win_rate(account_id)
        conn.execute("UPDATE accounts SET status='ended' WHERE id=?", (account_id,))
        conn.execute('UPDATE sim_runs SET result=?, trigger_reason=?, win_rate=?, closed_count=?, final_equity=?, ended_at=? WHERE account_id=? AND ended_at IS NULL', (result, reason, wr['win_rate'], wr['closed_count'], eq['equity'] if eq else None, ts, account_id))
        conn.commit()
        _pkg().log_event(account_id, 'round', {'action': 'end_round', 'result': result, 'reason': reason, 'win_rate': wr['win_rate'], 'final_equity': eq['equity'] if eq else None})
        return {'status': 'ok', 'result': result, 'reason': reason}
    finally:
        conn.close()

def _claim_end(account_id):
    """原子认领结束：status open→ended（条件更新）。返回 True 表示本次认领成功（唯一结束者）。

    防高频/并发重复：第一个认领者执行 force_close_all + end_round；后续认领失败（已 ended）
    不重复，check_round 因 status != open 不再判定（循环停止）。
    """
    conn = _pkg()._conn()
    try:
        cur = conn.execute("UPDATE accounts SET status='ended' WHERE id=? AND status='open'", (account_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()

__all__ = ['position_trades', 'start_round', 'check_round', 'end_round', '_claim_end']
