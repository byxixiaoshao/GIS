"""模拟交易引擎 · mc 模块（trade_engine/ 包拆分，行为零改动）。"""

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


def save_mc_prediction(asset, days, result, ts=None):
    """MC 推演存档（每次 ok 落库，供事后回填 actual_price 与校准对比）。

    result 需含 current_price/p5/p50/p95/probability_up（缺项 fail-closed 不写）。
    """
    if not (asset and isinstance(asset, str) and asset.strip()):
        return {'status': 'blocked', 'reason': 'missing_asset'}
    try:
        days = int(days)
    except Exception:
        return {'status': 'blocked', 'reason': 'invalid_days'}
    r = result or {}
    vals = {'price': r.get('current_price'), 'p5': r.get('p5'), 'p50': r.get('p50'), 'p95': r.get('p95'), 'prob_up': r.get('probability_up')}
    if any((v is None for v in vals.values())):
        return {'status': 'blocked', 'reason': 'incomplete_prediction'}
    conn = _pkg()._conn()
    try:
        cur = conn.execute('INSERT INTO mc_predictions(asset,ts,days,current_price,p5,p50,p95,prob_up,created_at) VALUES(?,?,?,?,?,?,?,?,?)', (asset.strip(), float(ts or time.time()), days, float(vals['price']), float(vals['p5']), float(vals['p50']), float(vals['p95']), float(vals['prob_up']), _pkg()._now()))
        conn.commit()
        return {'status': 'ok', 'id': cur.lastrowid}
    finally:
        conn.close()

def backfill_mc_predictions(limit=50):
    """回填已到期的 MC 预测（elapsed>=days）：用该标的最新价作 actual_price（approx=1）。

    未到期跳过；取不到价跳过（fail-open，不估算）。返回 {filled, candidates}。
    """
    try:
        limit = int(limit)
    except Exception:
        limit = 50
    conn = _pkg()._conn()
    try:
        rows = conn.execute('SELECT id, asset, ts, days FROM mc_predictions WHERE actual_price IS NULL AND approx=0 ORDER BY ts DESC LIMIT ?', (max(1, limit),)).fetchall()
    finally:
        conn.close()
    filled = 0
    if not rows:
        return {'status': 'ok', 'filled': 0, 'candidates': 0}
    conn = _pkg()._conn()
    try:
        for r in rows:
            elapsed = time.time() - float(r['ts'])
            if elapsed < float(r['days']) * 86400:
                continue
            q = _pkg().get_realtime_price(r['asset'])
            price = q[0] if q else None
            if not price or price <= 0:
                continue
            conn.execute('UPDATE mc_predictions SET actual_price=?, actual_ts=?, approx=1 WHERE id=?', (float(price), time.time(), r['id']))
            conn.commit()
            filled += 1
    finally:
        conn.close()
    return {'status': 'ok', 'filled': filled, 'candidates': len(rows)}

def list_mc_predictions(limit=50):
    """最近 MC 预测存档（只读），含已回填的 actual_price；供校准对比与 /trade-journal。"""
    try:
        limit = int(limit)
    except Exception:
        limit = 50
    conn = _pkg()._conn()
    try:
        rows = conn.execute('SELECT id,asset,ts,days,current_price,p5,p50,p95,prob_up,actual_price,actual_ts,approx,created_at FROM mc_predictions ORDER BY ts DESC, id DESC LIMIT ?', (limit,)).fetchall()
        return {'status': 'ok', 'predictions': [{'id': r['id'], 'asset': r['asset'], 'ts': r['ts'], 'days': r['days'], 'current_price': r['current_price'], 'p5': r['p5'], 'p50': r['p50'], 'p95': r['p95'], 'prob_up': r['prob_up'], 'actual_price': r['actual_price'], 'actual_ts': r['actual_ts'], 'approx': bool(r['approx']), 'created_at': r['created_at']} for r in rows]}
    finally:
        conn.close()

__all__ = ['save_mc_prediction', 'backfill_mc_predictions', 'list_mc_predictions']
