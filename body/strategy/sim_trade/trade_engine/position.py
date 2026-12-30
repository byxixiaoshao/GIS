"""模拟交易引擎 · position 模块（trade_engine/ 包拆分，行为零改动）。"""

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

_STOP_CHECKING = False



def open_position(account_id, symbol, side, qty, leverage=None, sl_price=None, tp_price=None):
    """开仓。返回 MCP 风格信封：ok / blocked(reason)。typed code 校验+核算。"""
    acc = _pkg().get_account(account_id)
    if not acc:
        return {'status': 'blocked', 'reason': 'account_not_found'}
    if acc['status'] != 'open':
        return {'status': 'blocked', 'reason': 'round_ended'}
    _pkg()._settle_interest(account_id)
    _pkg()._check_freeze(account_id)
    acc = _pkg().get_account(account_id)
    _pre = _open_precheck_account(account_id, acc, symbol)
    if _pre is not None:
        return _pre
    side = str(side or '').strip().lower()
    if side not in ('buy', 'sell'):
        return {'status': 'blocked', 'reason': 'invalid_side'}
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        return {'status': 'blocked', 'reason': 'invalid_qty'}
    if qty <= 0:
        return {'status': 'blocked', 'reason': 'invalid_qty'}
    cls_mult = _pkg().classify(symbol)
    if cls_mult is None:
        _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'reason': 'unknown_contract'})
        return {'status': 'blocked', 'reason': 'unknown_contract'}
    asset_class, multiplier = cls_mult
    mst = mc.get_session(symbol)
    if not mst['allow']:
        _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'asset_class': asset_class, 'reason': 'market_closed', 'market': mst['market'], 'session': mst['session'], 'label': mst['label'], 'next_open': mst['next_open_label']})
        return {'status': 'blocked', 'reason': 'market_closed', 'detail': {'symbol': symbol, 'market': mst['market_label'], 'session': mst['session'], 'label': mst['label'], 'next_open': mst['next_open_label']}}
    lev = _pkg().clamp_leverage(leverage) if leverage else _pkg().default_leverage(asset_class)
    if acc['mode'] == 'high_pressure' and acc['leverage']:
        lev = acc['leverage']
    price, src = _pkg().get_realtime_price(symbol)
    if price is None:
        _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'asset_class': asset_class, 'reason': 'no_quote', 'price_source': src})
        return {'status': 'blocked', 'reason': 'no_quote', 'detail': {'symbol': symbol, 'price_source': src}}
    if src and src.endswith('_cache_stale'):
        _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'asset_class': asset_class, 'reason': 'stale_price', 'price_source': src})
        return {'status': 'blocked', 'reason': 'stale_price', 'detail': {'symbol': symbol, 'price_source': src, 'note': '价格来自旧缓存，拒绝以陈旧价开仓（防脏 entry_price）'}}
    sl, tp, _sl_tp_err = _open_resolve_sl_tp(account_id, side, sl_price, tp_price, price, symbol, qty)
    if _sl_tp_err is not None:
        return _sl_tp_err
    notional = price * qty * multiplier
    if notional > _pkg().NOTIONAL_CAP:
        _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'side': side, 'qty': qty, 'reason': 'notional_too_large', 'notional': round(notional, 2)})
        return {'status': 'blocked', 'reason': 'notional_too_large', 'detail': {'notional': round(notional, 2), 'cap': _pkg().NOTIONAL_CAP, 'note': '名义规模超上限，拒绝（防脏价/异常大名义污染账户）'}}
    margin = notional / lev
    if acc['mode'] == 'high_pressure':
        if margin > acc['cash'] + 1e-09:
            _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'side': side, 'qty': qty, 'margin': round(margin, 2), 'cash': round(acc['cash'], 2), 'reason': 'insufficient_margin'})
            return {'status': 'blocked', 'reason': 'insufficient_margin', 'detail': {'margin_required': round(margin, 2), 'cash': round(acc['cash'], 2)}}
    _fee_after = None
    if acc['mode'] == 'high_pressure' and _pkg().OPEN_FEE_RATE > 0:
        _fee = round(_pkg().OPEN_FEE_RATE * notional, 6)
        _fee_after = _pkg().apply_cost(account_id, _fee, kind='open_fee', reason='open_position')
    conn = _pkg()._conn()
    try:
        pos_id, opened_ts, _merged, ts = _open_upsert_position(conn, account_id, symbol, side, qty, price, lev, multiplier, margin, sl, tp, asset_class)
        base_cash = _fee_after['balance_after'] if _fee_after is not None else acc['cash']
        new_cash = base_cash - margin
        conn.execute('UPDATE accounts SET cash=? WHERE id=?', (new_cash, account_id))
        conn.execute("INSERT INTO trades(account_id, position_id, symbol, side, action, price, qty, pnl, created_at) VALUES(?,?,?,?, 'open', ?, ?, NULL, ?)", (account_id, pos_id, symbol.upper(), side, price, qty, ts))
        conn.commit()
        _pkg().log_event(account_id, 'mcp_call', {'action': 'open_position', 'position_id': pos_id, 'symbol': symbol.upper(), 'side': side, 'qty': qty, 'price': price, 'price_source': src, 'asset_class': asset_class, 'multiplier': multiplier, 'leverage': lev, 'merged': _merged, 'opened_at': opened_ts, 'notional': round(notional, 2), 'margin': round(margin, 2)})
    finally:
        conn.close()
    risk = _pkg().check_round(account_id)
    return {'status': 'ok', 'action': 'open', 'position_id': pos_id, 'symbol': symbol.upper(), 'side': side, 'qty': qty, 'price': price, 'price_source': src, 'asset_class': asset_class, 'multiplier': multiplier, 'leverage': lev, 'notional': round(notional, 2), 'margin': round(margin, 2), 'sl_price': round(sl, 4) if sl else None, 'tp_price': round(tp, 4) if tp else None, 'risk': risk}

def close_position(account_id, position_id=None, symbol=None, side=None, close_all=False, qty=None, force=False, skip_check=False):
    """平仓。可按 position_id，或 symbol(+side)，或 close_all=True 全部平。

    qty 给定且小于持仓数量时为部分卖出（按持仓均价计已实现盈亏，仅减仓不关仓）。
    force=True：强制结算（绕过 market_closed 闭市守卫；仍要求可取到实时价，无价不结算）。
    用于异常恢复——已 ended 账户残留持仓强制平仓（用户明确要结算）。
    skip_check=True：平仓后不触发 check_round（提前结束用，避免 target_reached 覆盖记录）。
    """
    if position_id is None and (not symbol) and (not close_all):
        return {'status': 'blocked', 'reason': 'no_target_specified'}
    if not force:
        _pkg()._settle_interest(account_id)
        _pkg()._check_freeze(account_id)
        _acc = _pkg().get_account(account_id)
        if _acc and _acc['mode'] == 'high_pressure' and _acc.get('frozen'):
            _pkg().log_event(account_id, 'reject', {'action': 'close', 'reason': 'account_frozen', 'freeze_reason': _acc.get('freeze_reason')})
            return {'status': 'blocked', 'reason': 'account_frozen', 'detail': {'freeze_reason': _acc.get('freeze_reason'), 'note': '账户已冻结（只读），禁止平仓；仅可读 summary/detail，或 force 强制结算'}}
    conn = _pkg()._conn()
    try:
        q = "SELECT * FROM positions WHERE account_id=? AND status='open'"
        args = [account_id]
        if position_id is not None:
            q += ' AND id=?'
            args.append(position_id)
        elif symbol:
            q += ' AND symbol=?'
            args.append(str(symbol).upper())
            if side:
                q += ' AND side=?'
                args.append(str(side).lower())
        q += ' ORDER BY id'
        rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()
    if not rows:
        return {'status': 'blocked', 'reason': 'position_not_found'}
    try:
        sell_qty = float(qty) if qty is not None else None
    except (TypeError, ValueError):
        sell_qty = None
    if sell_qty is not None and sell_qty <= 0:
        return {'status': 'blocked', 'reason': 'invalid_qty'}
    results = [_close_one(account_id, pos, sell_qty, force) for pos in rows]
    risk = _pkg().check_round(account_id) if not skip_check else None
    ok = all((x['status'] == 'ok' for x in results))
    return {'status': 'ok' if ok else 'partial', 'closed': results, 'risk': risk}

def _open_precheck_account(account_id, acc, symbol):
    """高压轨开仓前账户级校验（冻结/拒单冷却/负资金）。返回 blocked 信封或 None。"""
    if acc['mode'] == 'high_pressure':
        if acc.get('frozen'):
            _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'reason': 'account_frozen', 'freeze_reason': acc.get('freeze_reason')})
            return {'status': 'blocked', 'reason': 'account_frozen', 'detail': {'freeze_reason': acc.get('freeze_reason'), 'note': '账户已冻结（只读），禁止新开仓'}}
        _cd = _pkg().get_cooldown(account_id)
        if _cd > 0:
            _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'reason': 'cooldown', 'remain_sec': round(_cd, 0)})
            return {'status': 'blocked', 'reason': 'cooldown', 'detail': {'remain_sec': round(_cd, 0), 'note': '拒单冷却期（禁开），期间禁止新开仓（不扣余额）'}}
        if (acc['cash'] or 0.0) < 0:
            _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'reason': 'negative_balance_no_open', 'cash': round(acc['cash'], 2), 'debt': round(acc['debt_principal'] or 0.0, 2)})
            return {'status': 'blocked', 'reason': 'negative_balance_no_open', 'detail': {'cash': round(acc['cash'], 2), 'debt_principal': round(acc['debt_principal'] or 0.0, 2), 'note': '负资金（现金<0）：禁止新开仓，只能平仓/还债'}}
    return None

def _open_resolve_sl_tp(account_id, side, sl_price, tp_price, price, symbol, qty):
    """T51 逐笔 SL/TP 解析 + ATR 补全。返回 (sl, tp, err)；err=blocked 信封或 None。"""
    sl = tp = None
    if sl_price is not None or tp_price is not None:
        try:
            sl = float(sl_price) if sl_price is not None else None
            tp = float(tp_price) if tp_price is not None else None
        except (TypeError, ValueError):
            return (None, None, {'status': 'blocked', 'reason': 'invalid_sl_tp', 'detail': {'note': 'sl_price/tp_price 非法', 'sl_price': sl_price, 'tp_price': tp_price}})
        if side == 'buy':
            if sl is not None and (not 0 < sl < price):
                return (None, None, {'status': 'blocked', 'reason': 'invalid_sl_tp', 'detail': {'sl': sl, 'price': price}})
            if tp is not None and (not tp > price):
                return (None, None, {'status': 'blocked', 'reason': 'invalid_sl_tp', 'detail': {'tp': tp, 'price': price}})
        else:
            if sl is not None and (not sl > price):
                return (None, None, {'status': 'blocked', 'reason': 'invalid_sl_tp', 'detail': {'sl': sl, 'price': price}})
            if tp is not None and (not 0 < tp < price):
                return (None, None, {'status': 'blocked', 'reason': 'invalid_sl_tp', 'detail': {'tp': tp, 'price': price}})
    _explicit = sl_price is not None or tp_price is not None
    if sl is None or tp is None:
        atr = _pkg()._atr_price(symbol, price)
        if atr and atr > 0:
            if side == 'buy':
                if sl is None:
                    sl = price - 2 * atr
                if tp is None:
                    tp = price + 3 * atr
            else:
                if sl is None:
                    sl = price + 2 * atr
                if tp is None:
                    tp = price - 3 * atr
        elif not _explicit:
            _pkg().log_event(account_id, 'reject', {'action': 'open', 'symbol': symbol, 'side': side, 'qty': qty, 'reason': 'no_atr', 'note': 'ATR 不可达且未显式设 SL/TP，该笔无逐笔风控'})
            return (None, None, {'status': 'blocked', 'reason': 'no_atr', 'detail': {'symbol': symbol, 'side': side, 'qty': qty, 'note': 'ATR 不可达且未显式设 SL/TP，该笔无逐笔风控，拒绝开仓（fail-closed）'}})
    return (sl, tp, None)

def _open_upsert_position(conn, account_id, symbol, side, qty, price, lev, multiplier, margin, sl, tp, asset_class):
    """同标的同向加仓（加权均价）或新建持仓。返回 (pos_id, opened_ts, existing_bool, ts)。"""
    ts = _pkg()._now()
    existing = conn.execute("SELECT * FROM positions WHERE account_id=? AND symbol=? AND side=? AND status='open' ORDER BY id LIMIT 1", (account_id, symbol.upper(), side)).fetchone()
    if existing:
        ex = dict(existing)
        new_qty = ex['qty'] + qty
        new_cost = ex['margin'] + margin
        new_entry = (ex['entry_price'] * ex['qty'] + price * qty) / new_qty
        conn.execute('UPDATE positions SET qty=?, entry_price=?, margin=?, leverage=?, sl_price=?, tp_price=? WHERE id=?', (new_qty, new_entry, new_cost, lev, ex['sl_price'] if sl is None else sl, ex['tp_price'] if tp is None else tp, ex['id']))
        pos_id = ex['id']
        opened_ts = ex['opened_at']
    else:
        cur = conn.execute("INSERT INTO positions(account_id, symbol, asset_class, side, qty, entry_price, leverage, multiplier, margin, status, opened_at, sl_price, tp_price) VALUES(?,?,?,?,?,?,?,?,?, 'open', ?, ?, ?)", (account_id, symbol.upper(), asset_class, side, qty, price, lev, multiplier, margin, ts, sl, tp))
        pos_id = cur.lastrowid
        opened_ts = ts
    return (pos_id, opened_ts, bool(existing), ts)

def _close_precheck(account_id, pos, force):
    """平仓前守卫（市场开闭市/实时价/陈旧价/脏 entry）。返回 (price, src, err)；err=blocked 信封或 None。"""
    mst = mc.get_session(pos['symbol'])
    if not force and (not mst['allow']):
        _pkg().log_event(account_id, 'reject', {'action': 'close', 'position_id': pos['id'], 'symbol': pos['symbol'], 'reason': 'market_closed', 'market': mst['market'], 'session': mst['session'], 'label': mst['label'], 'next_open': mst['next_open_label']})
        return (None, None, {'status': 'blocked', 'reason': 'market_closed', 'position_id': pos['id'], 'symbol': pos['symbol'], 'detail': {'market': mst['market_label'], 'session': mst['session'], 'label': mst['label'], 'next_open': mst['next_open_label']}})
    price, src = _pkg().get_realtime_price(pos['symbol'])
    if price is None:
        _pkg().log_event(account_id, 'reject', {'action': 'close', 'position_id': pos['id'], 'symbol': pos['symbol'], 'reason': 'no_quote', 'price_source': src})
        return (None, None, {'status': 'blocked', 'reason': 'no_quote', 'position_id': pos['id'], 'symbol': pos['symbol']})
    if src and src.endswith('_cache_stale'):
        _pkg().log_event(account_id, 'reject', {'action': 'close', 'position_id': pos['id'], 'symbol': pos['symbol'], 'reason': 'stale_price', 'price_source': src})
        return (None, None, {'status': 'blocked', 'reason': 'stale_price', 'position_id': pos['id'], 'symbol': pos['symbol'], 'detail': {'price_source': src, 'note': '价格来自旧缓存，拒绝以陈旧价平仓（防脏统计）'}})
    _cls = pos.get('asset_class') or (_pkg().classify(pos['symbol']) or (None,))[0]
    _dev = abs(pos['entry_price'] - price) / price if price else 0.0
    if not force and _dev > _pkg().ENTRY_DEV_LIMIT.get(_cls, 5.0):
        _pkg().log_event(account_id, 'reject', {'action': 'close', 'position_id': pos['id'], 'symbol': pos['symbol'], 'reason': 'dirty_entry', 'deviation': round(_dev, 2)})
        return (None, None, {'status': 'blocked', 'reason': 'dirty_entry', 'position_id': pos['id'], 'symbol': pos['symbol'], 'detail': {'entry_price': pos['entry_price'], 'current_price': price, 'deviation': round(_dev, 2), 'note': 'entry_price 与现价乖离超阈值（脏价），拒绝平仓防污染胜率统计'}})
    return (price, src, None)

def _close_cash_plan(acc, close_cost, pnl):
    """平仓现金核算（typed code）：回补保证金 + 已实现盈亏；高压轨 pnl>0 先息后本还款。

    返回 (cash, pay_i, pay_p, new_int, new_pri, cleared)。
    """
    cash = (acc['cash'] or 0.0) + close_cost
    interest = acc['accrued_interest'] or 0.0
    principal = acc['debt_principal'] or 0.0
    pay_i = pay_p = 0.0
    if acc['mode'] == 'high_pressure' and pnl > 0:
        pay_i, pay_p, _rem = _pkg()._repay_allocation(pnl, interest, principal)
        cash += pnl - pay_i
        new_int = max(0.0, interest - pay_i)
        new_pri = max(0.0, principal - pay_p)
    else:
        cash += pnl
        new_int = interest
        new_pri = principal
    cleared = cash >= 0
    if cleared:
        new_int = 0.0
        new_pri = 0.0
    return (cash, pay_i, pay_p, new_int, new_pri, cleared)

def _close_update_position(conn, pos, close_qty, close_cost, total_realized, partial, ts, price):
    """更新持仓：部分卖出减仓（保持 open）或全部平仓（status=closed）。"""
    if partial:
        conn.execute('UPDATE positions SET qty=?, margin=?, realized_pnl=? WHERE id=?', (pos['qty'] - close_qty, pos['margin'] - close_cost, total_realized, pos['id']))
    else:
        conn.execute("UPDATE positions SET status='closed', closed_at=?, close_price=?, realized_pnl=? WHERE id=?", (ts, price, total_realized, pos['id']))

def _close_update_account(conn, account_id, cash, new_int, new_pri, acc, ts, cleared):
    """更新账户现金/债务：清债 / 高压轨保留债务 / unlimited 仅改现金。"""
    if cleared:
        conn.execute('UPDATE accounts SET cash=?, accrued_interest=0, debt_principal=0, last_interest_ts=NULL, neg_since=NULL WHERE id=?', (cash, account_id))
    elif acc['mode'] == 'high_pressure':
        conn.execute('UPDATE accounts SET cash=?, accrued_interest=?, debt_principal=?, last_interest_ts=?, neg_since=COALESCE(neg_since, ?) WHERE id=?', (cash, new_int, new_pri, ts, ts, account_id))
    else:
        conn.execute('UPDATE accounts SET cash=? WHERE id=?', (cash, account_id))

def _close_insert_trade(conn, account_id, pos, price, close_qty, pnl, ts):
    """写平仓成交记录（可追溯）。"""
    conn.execute("INSERT INTO trades(account_id, position_id, symbol, side, action, price, qty, pnl, created_at) VALUES(?,?,?,?, 'close', ?, ?, ?, ?)", (account_id, pos['id'], pos['symbol'], pos['side'], price, close_qty, pnl, ts))

def _close_record_repay(account_id, acc, pnl, pay_i, pay_p, new_int, new_pri, cleared):
    """高压轨还款/清债明细（可追溯）：先息后本。"""
    if acc['mode'] == 'high_pressure' and pnl > 0:
        if pay_i > 0:
            _pkg()._record_debt_event(account_id, 'repay_interest', amount=pay_i, interest_paid=pay_i, balance_after=new_int, reason='close_proceeds')
        if pay_p > 0:
            _pkg()._record_debt_event(account_id, 'repay_principal', amount=pay_p, principal_paid=pay_p, balance_after=new_pri, reason='close_proceeds')
        if cleared:
            _pkg()._record_debt_event(account_id, 'clear', amount=0.0, balance_after=0.0, reason='close_proceeds_cleared')

def _close_one(account_id, pos, sell_qty=None, force=False):
    """平单笔：取现价→实现盈亏→现金回补(保证金+盈亏)→更新持仓/成交/胜率。

    sell_qty 给定且 < 持仓数量时部分卖出：按均价成本比例回补现金与已实现盈亏，
    剩余仓位保持 open（entry_price/杠杆/乘数不变）；卖完全部则关仓。
    force=True 绕过 market_closed（强制结算）；仍保留 no_quote / stale_price / dirty_entry 守卫
    （无价不结算，脏价仍拒，防统计污染）。
    """
    price, src, _err = _close_precheck(account_id, pos, force)
    if _err is not None:
        return _err
    partial = sell_qty is not None and 0 < sell_qty < pos['qty']
    close_qty = sell_qty if partial else pos['qty']
    ratio = close_qty / pos['qty']
    close_cost = pos['margin'] * ratio
    pnl = _position_pnl(pos, price) * ratio
    prev_realized = pos.get('realized_pnl') or 0.0
    total_realized = prev_realized + pnl
    acc = _pkg().get_account(account_id)
    if acc['mode'] == 'high_pressure' and _pkg().OPEN_FEE_RATE > 0:
        _fee = round(_pkg().OPEN_FEE_RATE * price * close_qty * pos['multiplier'], 6)
        _pkg().apply_cost(account_id, _fee, kind='close_fee', reason='close_position')
        acc = _pkg().get_account(account_id)
    cash, pay_i, pay_p, new_int, new_pri, cleared = _close_cash_plan(acc, close_cost, pnl)
    conn = _pkg()._conn()
    try:
        ts = _pkg()._now()
        _close_update_position(conn, pos, close_qty, close_cost, total_realized, partial, ts, price)
        _close_update_account(conn, account_id, cash, new_int, new_pri, acc, ts, cleared)
        _close_insert_trade(conn, account_id, pos, price, close_qty, pnl, ts)
        conn.commit()
        _pkg().log_event(account_id, 'mcp_call', {'action': 'close_position', 'position_id': pos['id'], 'symbol': pos['symbol'], 'side': pos['side'], 'qty': close_qty, 'partial': partial, 'entry_price': pos['entry_price'], 'close_price': price, 'close_source': src, 'realized_pnl': round(pnl, 2)})
    finally:
        conn.close()
    _close_record_repay(account_id, acc, pnl, pay_i, pay_p, new_int, new_pri, cleared)
    return {'status': 'ok', 'action': 'close', 'position_id': pos['id'], 'symbol': pos['symbol'], 'side': pos['side'], 'qty': close_qty, 'partial': partial, 'entry_price': pos['entry_price'], 'close_price': price, 'realized_pnl': round(pnl, 2), 'cash_after': round(cash, 6), 'debt_after': round(new_pri, 6), 'interest_paid': round(pay_i, 6), 'principal_paid': round(pay_p, 6), 'debt_cleared': bool(cleared)}

def force_close_all(account_id, reason):
    """强平全部持仓（高压触发）。force=True 绕过冻结/闭市守卫（清风险不困仓）。"""
    _pkg().log_event(account_id, 'risk', {'action': 'force_close_all', 'reason': reason})
    return close_position(account_id, close_all=True, force=True)

def early_close_round(account_id, force=False):
    """提前结束清空虚拟账户：强平全部持仓 + 结束本局（仅 open 状态，两种轨均可用）。

    无限轨本无「局」概念，提前结束同样把当前持仓全部按现价平掉、标记本段结束。
    force=True：强制结算（绕过闭市守卫），用于闭市时段用户明确要提前结束/异常恢复。
    """
    acc = _pkg().get_account(account_id)
    if not acc:
        return {'status': 'blocked', 'reason': 'account_not_found'}
    if acc['status'] != 'open':
        return {'status': 'blocked', 'reason': 'account_not_open'}
    closed = close_position(account_id, close_all=True, force=force, skip_check=True)
    if closed.get('status') != 'ok':
        return {'status': 'blocked', 'reason': 'close_failed', 'detail': '提前结束平仓失败（%s）：持仓未清空，未结束本局；闭市时段请用 force=true 强制结算' % closed.get('reason', 'unknown'), 'closed': closed.get('closed', [])}
    _pkg().log_event(account_id, 'round', {'action': 'early_close', 'reason': 'manual_early_close'})
    _pkg().end_round(account_id, 'early_close', 'manual early close: cleared all positions')
    summary = _pkg().account_summary(account_id)
    return {'status': 'ok', 'action': 'early_close', 'closed': closed.get('closed', []), 'summary': summary}

def _position_pnl(pos, cur_price):
    """单持仓浮动盈亏（typed code）。buy: (cur-entry)*qty*mult；sell: (entry-cur)*qty*mult。"""
    d = 1 if pos['side'] == 'buy' else -1
    return (cur_price - pos['entry_price']) * pos['qty'] * pos['multiplier'] * d

def _check_one_position_stop(account_id, pos, moved, triggered):
    """单持仓 T51 触发判定 + T53 移动止损/保本。moved/triggered 传入列表，append 保持原位置。"""
    price, src = _pkg().get_realtime_price(pos['symbol'])
    if price is None:
        return
    atr = _pkg()._atr_price(pos['symbol'], price)
    cur_sl, cur_tp = (pos.get('sl_price'), pos.get('tp_price'))
    if pos['side'] == 'buy' and atr and (atr > 0):
        entry = pos['entry_price']
        new_sl = cur_sl
        if price - entry >= max(0.05 * entry, atr) and (new_sl is None or new_sl < entry):
            new_sl = entry
        if price - entry >= atr and (new_sl is None or new_sl < price - 0.5 * atr):
            new_sl = price - 0.5 * atr
        if new_sl is not None and abs(new_sl - (cur_sl or 0)) > 1e-09:
            c2 = _pkg()._conn()
            try:
                c2.execute('UPDATE positions SET sl_price=? WHERE id=?', (new_sl, pos['id']))
                c2.commit()
                moved.append({'position_id': pos['id'], 'symbol': pos['symbol'], 'sl_price': round(new_sl, 4)})
            finally:
                c2.close()
            cur_sl = new_sl
    hit = None
    if pos['side'] == 'buy':
        if cur_sl is not None and price <= cur_sl:
            hit = 'stop_loss'
        elif cur_tp is not None and price >= cur_tp:
            hit = 'take_profit'
    elif cur_sl is not None and price >= cur_sl:
        hit = 'stop_loss'
    elif cur_tp is not None and price <= cur_tp:
        hit = 'take_profit'
    if hit:
        res = close_position(account_id, position_id=pos['id'])
        triggered.append({'position_id': pos['id'], 'symbol': pos['symbol'], 'side': pos['side'], 'hit': hit, 'price': price, 'sl_price': cur_sl, 'tp_price': cur_tp, 'result': res.get('status')})
        _pkg().log_event(account_id, 'risk', {'action': 'position_stop', 'position_id': pos['id'], 'symbol': pos['symbol'], 'side': pos['side'], 'hit': hit, 'price': price, 'sl_price': cur_sl, 'tp_price': cur_tp})

def _check_position_stops(account_id):
    """T51 逐笔 SL/TP 检查 + T53 移动止损/保本（复用 close_position）。

    触发（buy: 价≤SL 或 ≥TP；sell: 价≥SL 或 ≤TP）即平仓；T53 仅 buy 侧抬 SL（保本 + 0.5×ATR trailing）。
    无价跳过（不据缺失数据强平，与 check_round price_ok 同理）；重入被 _STOP_CHECKING 拦截。
    """
    global _STOP_CHECKING
    if _STOP_CHECKING:
        return {'checked': False, 'reason': 'reentrant'}
    _STOP_CHECKING = True
    try:
        conn = _pkg()._conn()
        rows = [dict(r) for r in conn.execute("SELECT * FROM positions WHERE account_id=? AND status='open' AND (sl_price IS NOT NULL OR tp_price IS NOT NULL)", (account_id,)).fetchall()]
        conn.close()
        triggered, moved = ([], [])
        for pos in rows:
            _check_one_position_stop(account_id, pos, moved, triggered)
        return {'checked': True, 'triggered': triggered, 'moved': moved}
    finally:
        _STOP_CHECKING = False

__all__ = ['open_position', 'close_position', '_open_precheck_account', '_open_resolve_sl_tp', '_open_upsert_position', '_close_precheck', '_close_cash_plan', '_close_update_position', '_close_update_account', '_close_insert_trade', '_close_record_repay', '_close_one', 'force_close_all', 'early_close_round', '_position_pnl', '_check_one_position_stop', '_check_position_stops', '_STOP_CHECKING']
