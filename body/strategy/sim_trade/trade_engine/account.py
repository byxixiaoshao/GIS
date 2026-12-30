"""模拟交易引擎 · account 模块（trade_engine/ 包拆分，行为零改动）。"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from body.core.crawler import market_clock as mc


log = logging.getLogger("trade_engine")

def _pkg():
    """经包查找：测试 monkeypatch te.X 时调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.trade_engine as _t
    return _t


def _get_account_row(account_id):
    """读 accounts 行（row_factory=Row）。查不到返回 None。"""
    conn = _pkg()._conn()
    try:
        return conn.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
    finally:
        conn.close()

def _record_debt_event(account_id, kind, amount=0.0, interest_paid=0.0, principal_paid=0.0, balance_after=0.0, reason=''):
    """写 debt_events 明细（可追溯）。"""
    conn = _pkg()._conn()
    try:
        conn.execute('INSERT INTO debt_events(account_id, ts, kind, amount, interest_paid, principal_paid, balance_after, reason) VALUES(?,?,?,?,?,?,?,?)', (account_id, _pkg()._now(), kind, amount, interest_paid, principal_paid, balance_after, reason))
        conn.commit()
    finally:
        conn.close()

def _settle_interest(account_id):
    """结算负资金利息（仅 high_pressure 且 cash<0）。fail-closed：rate 非法→默认；
    last_ts 缺失→created_at 起算；冻结后惩罚等级提至 0.1%/日。

    返回 {"settled","interest","accrued_interest","rate","elapsed_sec"[,reason]}。
    cash>=0 或非 high_pressure → 不累计。
    """
    row = _get_account_row(account_id)
    if not row:
        return {'settled': False, 'reason': 'no_account'}
    if row['mode'] != 'high_pressure':
        return {'settled': False, 'reason': 'not_high_pressure'}
    cash = row['cash'] or 0.0
    if cash >= 0:
        return {'settled': False, 'reason': 'non_negative'}
    rate = row['debt_rate_daily']
    try:
        rate = float(rate)
    except Exception:
        rate = None
    if not rate or rate <= 0:
        rate = _pkg()._DEBT_RATE_DEFAULT
    if row['frozen'] or 0:
        rate = max(rate, _pkg()._DEBT_RATE_FROZEN)
    last_ts = _pkg()._parse_ts(row['last_interest_ts'])
    if last_ts is None:
        last_ts = _pkg()._parse_ts(row['created_at']) or datetime.now()
    now = datetime.now()
    elapsed = max(0.0, (now - last_ts).total_seconds())
    interest = abs(cash) * rate * elapsed / 86400.0
    accrued = (row['accrued_interest'] or 0.0) + interest
    new_debt = max(row['debt_principal'] or 0.0, abs(cash))
    neg_since = row['neg_since']
    if not neg_since:
        neg_since = _pkg()._now()
    conn = _pkg()._conn()
    try:
        conn.execute('UPDATE accounts SET accrued_interest=?, last_interest_ts=?, debt_principal=?, neg_since=COALESCE(neg_since, ?) WHERE id=?', (accrued, _pkg()._now(), new_debt, neg_since, account_id))
        conn.commit()
    finally:
        conn.close()
    if interest > 0:
        _record_debt_event(account_id, 'interest', amount=round(interest, 6), balance_after=round(accrued, 6), reason='accrued')
    return {'settled': True, 'interest': round(interest, 6), 'accrued_interest': round(accrued, 6), 'rate': rate, 'elapsed_sec': int(elapsed)}

def _check_freeze(account_id):
    """冻结判定：连续负资金≥24h 或 debt>初始资金×20%，任一先到 → frozen=1（只读）。

    返回 {"frozen","reason"}。非 high_pressure → 不冻结。
    """
    row = _get_account_row(account_id)
    if not row:
        return {'frozen': False, 'reason': 'no_account'}
    if row['mode'] != 'high_pressure':
        return {'frozen': False, 'reason': 'not_high_pressure'}
    if row['frozen'] or 0:
        return {'frozen': True, 'reason': row['freeze_reason'] or 'frozen'}
    cash = row['cash'] or 0.0
    debt = row['debt_principal'] or 0.0
    neg_since = _pkg()._parse_ts(row['neg_since'])
    reason = ''
    frozen = False
    if neg_since is not None:
        elapsed_h = (datetime.now() - neg_since).total_seconds() / 3600.0
        if elapsed_h >= _pkg()._FREEZE_HOURS:
            frozen = True
            reason = 'negative_balance_24h'
    if not frozen and debt > (row['initial_capital'] or 0.0) * _pkg()._FREEZE_DEBT_RATIO:
        frozen = True
        reason = 'debt_over_20pct'
    if frozen:
        conn = _pkg()._conn()
        try:
            conn.execute('UPDATE accounts SET frozen=1, frozen_at=?, freeze_reason=? WHERE id=?', (_pkg()._now(), reason, account_id))
            conn.commit()
        finally:
            conn.close()
        _record_debt_event(account_id, 'freeze', amount=round(debt, 6), balance_after=round(cash, 6), reason=reason)
        _pkg().log_event(account_id, 'freeze', {'reason': reason, 'debt_principal': debt, 'cash': cash, 'frozen_at': _pkg()._now()})
    return {'frozen': frozen, 'reason': reason}

def get_account(account_id):
    """按 id 读账户；不存在返回 None。"""
    conn = _pkg()._conn()
    try:
        r = conn.execute('SELECT * FROM accounts WHERE id=?', (account_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()

def get_active_account(mode=None):
    """最近一个未结束的账户（页面/守护操作对象）；无则 None。

    mode 给定时只取该轨（unlimited / high_pressure）的活跃账户，使两条轨可同时各自进行、互不干扰。
    """
    conn = _pkg()._conn()
    try:
        if mode in ('unlimited', 'high_pressure'):
            r = conn.execute("SELECT * FROM accounts WHERE status='open' AND mode=? ORDER BY id DESC LIMIT 1", (mode,)).fetchone()
        else:
            r = conn.execute("SELECT * FROM accounts WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
        return dict(r) if r else None
    finally:
        conn.close()

def get_account_debt(account_id):
    """只读：高压轨债务/冻结快照（供 MCP/页面展示）。

    返回 {"status","cash","debt_principal","accrued_interest","neg_since","frozen","freeze_reason","freeze_at"}。
    查不到账户 → blocked（fail-closed）。
    """
    row = _get_account_row(account_id)
    if not row:
        return {'status': 'blocked', 'reason': 'no_account'}
    return {'status': 'ok', 'account_id': account_id, 'mode': row['mode'], 'cash': round(row['cash'] or 0.0, 6), 'debt_principal': round(row['debt_principal'] or 0.0, 6), 'accrued_interest': round(row['accrued_interest'] or 0.0, 6), 'neg_since': row['neg_since'], 'frozen': bool(row['frozen']), 'frozen_at': row['frozen_at'], 'freeze_reason': row['freeze_reason']}

def compute_equity(account_id):
    """净值 = 现金 + Σ(保证金 + 浮动盈亏)。返回 dict；price_ok=False 表示有持仓取不到价（不据此强平）。

    高压轨：前置结算负资金利息 + 冻结判定（typed code，非 LLM）。
    """
    _settle_interest(account_id)
    _check_freeze(account_id)
    acc = get_account(account_id)
    if not acc:
        return None
    conn = _pkg()._conn()
    price_ok = True
    pos_value = 0.0
    margin_total = 0.0
    details = []
    try:
        rows = conn.execute("SELECT * FROM positions WHERE account_id=? AND status='open'", (account_id,)).fetchall()
        for r in rows:
            pos = dict(r)
            price, src = _pkg().get_realtime_price(pos['symbol'])
            margin_total += pos['margin']
            _ct = (_pkg().classify(pos['symbol']) or (None,))[0]
            if price is None:
                price_ok = False
                details.append({'symbol': pos['symbol'], 'id': pos['id'], 'contract_type': _ct, 'side': pos['side'], 'qty': pos['qty'], 'entry_price': pos['entry_price'], 'current_price': None, 'pnl': None, 'margin': pos['margin'], 'multiplier': pos['multiplier']})
                continue
            pnl = _pkg()._position_pnl(pos, price)
            pos_value += pos['margin'] + pnl
            details.append({'symbol': pos['symbol'], 'id': pos['id'], 'contract_type': _ct, 'side': pos['side'], 'qty': pos['qty'], 'entry_price': pos['entry_price'], 'current_price': price, 'pnl': round(pnl, 2), 'margin': pos['margin'], 'multiplier': pos['multiplier'], 'source': src})
        equity = acc['cash'] + pos_value
        return {'account_id': account_id, 'cash': round(acc['cash'], 2), 'margin_total': round(margin_total, 2), 'equity': round(equity, 2), 'initial_capital': acc['initial_capital'], 'mode': acc['mode'], 'price_ok': price_ok, 'positions': details}
    finally:
        conn.close()

def win_rate(account_id=None):
    """胜率 = 盈利平仓数 / 已平仓数。account_id=None 统计全局。"""
    conn = _pkg()._conn()
    try:
        if account_id:
            rows = conn.execute("SELECT realized_pnl FROM positions WHERE status='closed' AND account_id=?", (account_id,)).fetchall()
        else:
            rows = conn.execute("SELECT realized_pnl FROM positions WHERE status='closed'").fetchall()
        closed = len(rows)
        wins = sum((1 for r in rows if (r['realized_pnl'] or 0) > 0))
        return {'closed_count': closed, 'wins': wins, 'win_rate': round(wins / closed, 4) if closed else None}
    finally:
        conn.close()

def account_summary(account_id):
    """账户概览：现金/持仓市值(保证金+浮盈亏)/净值/总盈亏/胜率/模式。"""
    acc = get_account(account_id)
    if not acc:
        return {'status': 'blocked', 'reason': 'account_not_found'}
    eq = compute_equity(account_id)
    acc = get_account(account_id)
    wr = win_rate(account_id)
    realized = _summary_realized(account_id)
    total_pnl, nominal_value, market_value, margin_pnl_value, unrealized_pnl, ret_pct, stop_line, near_stop_loss = _summary_metrics(acc, eq)
    symbols = [p.get('symbol') for p in eq.get('positions') or [] if p.get('symbol')]
    if not symbols:
        symbols = ['sh600519', 'AAPL', 'hk00700', 'USDCNY=X']
    sessions, tradeable, local_now_bj = _summary_market_status(symbols)
    return {'status': 'ok', 'account_id': account_id, 'mode': acc['mode'], 'leverage': acc['leverage'], 'initial_capital': acc['initial_capital'], 'profit_target_ratio': acc.get('profit_target_ratio'), 'deadline': acc.get('deadline'), 'cash': eq['cash'], 'margin_total': eq['margin_total'], 'market_value': market_value, 'margin_pnl_value': margin_pnl_value, 'nominal_value': nominal_value, 'market_value_note': 'market_value=名义市值(Σqty*现价*multiplier); margin_pnl_value=保证金占用+浮盈(旧口径)', 'equity': eq['equity'], 'total_pnl': round(total_pnl, 2), 'realized_pnl': realized, 'unrealized_pnl': unrealized_pnl, 'total_return_pct': ret_pct, 'pnl_pct': ret_pct, 'win_rate': wr['win_rate'], 'closed_count': wr['closed_count'], 'wins': wr['wins'], 'open_positions': len(eq['positions']), 'price_ok': eq['price_ok'], 'stop_loss_line': round(acc['initial_capital'] * _pkg().STOP_LOSS_RATIO, 2) if acc['mode'] == 'high_pressure' else None, 'profit_target': round(acc['initial_capital'] * (acc['profit_target_ratio'] or _pkg().PROFIT_TARGET_RATIO), 2) if acc['mode'] == 'high_pressure' else None, 'near_stop_loss': near_stop_loss, 'market_session': sessions, 'tradeable': tradeable, 'local_now_bj': local_now_bj, 'timezone': 'Asia/Shanghai', 'debt_principal': round(acc.get('debt_principal') or 0.0, 6), 'accrued_interest': round(acc.get('accrued_interest') or 0.0, 6), 'neg_since': acc.get('neg_since'), 'frozen': bool(acc.get('frozen')), 'frozen_at': acc.get('frozen_at'), 'freeze_reason': acc.get('freeze_reason')}

def position_detail(account_id):
    """详细持仓：逐笔标的/方向/数量/开仓价/现价/浮盈亏/仓位比例（占净值）。"""
    eq = compute_equity(account_id)
    if eq is None:
        return {'status': 'blocked', 'reason': 'account_not_found'}
    equity = eq['equity'] or 0
    positions = []
    for p in eq['positions']:
        p = dict(p)
        p['price_stale'] = p.get('current_price') is None
        p['last_price'] = p.get('current_price')
        p['open_price'] = p.get('entry_price')
        p['unrealized_pnl'] = p.get('pnl')
        p['return_pct'] = round((p.get('pnl') or 0) / p['margin'] * 100, 2) if p.get('margin') and p.get('pnl') is not None else None
        p['return_pct_label'] = '保证金收益率'
        _d = 1 if p.get('side') == 'buy' else -1
        if p.get('current_price') and p.get('entry_price'):
            p['price_change_pct'] = round((p['current_price'] - p['entry_price']) / p['entry_price'] * 100 * _d, 2)
        else:
            p['price_change_pct'] = None
        p['weight_pct'] = round((p['margin'] + (p.get('pnl') or 0)) / equity * 100, 2) if equity else None
        positions.append(p)
    return {'status': 'ok', 'account_id': account_id, 'equity': eq['equity'], 'price_ok': eq['price_ok'], 'positions': positions}

def recent_events(account_id=None, limit=50):
    """决策链/风控/拒绝事件（页面日志区数据源）。"""
    conn = _pkg()._conn()
    try:
        if account_id:
            rows = conn.execute('SELECT * FROM events WHERE account_id=? ORDER BY id DESC LIMIT ?', (account_id, limit)).fetchall()
        else:
            rows = conn.execute('SELECT * FROM events ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        out = []
        for r in reversed(rows):
            out.append({'id': r['id'], 'account_id': r['account_id'], 'ts': r['ts'], 'kind': r['kind'], 'detail': json.loads(r['detail'])})
        return out
    finally:
        conn.close()

def recent_runs(limit=20):
    """历史局结果（sim_runs）。"""
    conn = _pkg()._conn()
    try:
        rows = conn.execute('SELECT * FROM sim_runs ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

def _summary_realized(account_id):
    """已平仓累计 realized_pnl（可追溯）。"""
    conn = _pkg()._conn()
    try:
        row = conn.execute("SELECT COALESCE(SUM(realized_pnl),0) s FROM positions WHERE status='closed' AND account_id=?", (account_id,)).fetchone()
        return round(row['s'] or 0.0, 2)
    finally:
        conn.close()

def _summary_metrics(acc, eq):
    """账户指标核算（总盈亏/市值/浮盈/收益率/强平线余量）。返回 8 元组。"""
    total_pnl = eq['equity'] - acc['initial_capital']
    nominal_value = round(sum(((p.get('qty') or 0) * (p.get('current_price') or p.get('entry_price') or 0) * (p.get('multiplier') or 1) for p in eq.get('positions') or [])), 2)
    market_value = nominal_value
    margin_pnl_value = round(eq['equity'] - eq['cash'], 2)
    unrealized_pnl = round(eq['equity'] - eq['cash'] - eq['margin_total'], 2)
    ret_pct = round(total_pnl / acc['initial_capital'] * 100, 2)
    stop_line = round(acc['initial_capital'] * _pkg().STOP_LOSS_RATIO, 2) if acc['mode'] == 'high_pressure' else None
    near_stop_loss = round((eq['equity'] - stop_line) / max(1.0, stop_line) * 100, 2) if stop_line else None
    return (total_pnl, nominal_value, market_value, margin_pnl_value, unrealized_pnl, ret_pct, stop_line, near_stop_loss)

def _summary_market_status(symbols):
    """市场时段 + 可交易性 + 统一北京时间（local_now_bj）。返回 (sessions, tradeable, local_now_bj)。"""
    try:
        sessions = mc.market_status(symbols)
    except Exception:
        sessions = []
    tradeable = any((bool(s.get('allow')) for s in sessions))
    local_now_bj = None
    for _s in sessions:
        _bj = (_s.get('detail') or {}).get('local_now_bj')
        if _bj:
            local_now_bj = _bj
            break
    if local_now_bj is None:
        try:
            from zoneinfo import ZoneInfo
            local_now_bj = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S %a')
        except Exception:
            local_now_bj = datetime.now().strftime('%Y-%m-%d %H:%M:%S %a')
    return (sessions, tradeable, local_now_bj)

__all__ = ['_get_account_row', '_record_debt_event', '_settle_interest', '_check_freeze', 'get_account', 'get_active_account', 'get_account_debt', 'compute_equity', 'win_rate', 'account_summary', 'position_detail', 'recent_events', 'recent_runs', '_summary_realized', '_summary_metrics', '_summary_market_status']
