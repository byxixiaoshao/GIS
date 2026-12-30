"""模拟交易引擎 · sizing 模块（trade_engine/ 包拆分，行为零改动）。"""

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


def _atr_price(symbol, price=None, period=14):
    """ATR(14) 近似：close × 14 日日波动 σ（无 intraday OHLC，以 1σ 日波动近似真实波幅）。

    样本不足/波动率不可达 → None（不阻塞开仓，该笔无逐笔 SL/TP）。
    """
    try:
        from body.core.data_engine import tools_api as _t
        v = json.loads(_t.quant_asset_volatility(str(symbol), window=int(period)))
    except Exception:
        v = {}
    if not isinstance(v, dict) or v.get('status') != 'ok':
        return None
    vol = v.get('volatility')
    if not isinstance(vol, (int, float)) or vol <= 0:
        return None
    px = price if isinstance(price, (int, float)) and price > 0 else None
    if px is None:
        px, _s = _pkg().get_realtime_price(symbol)
    if not px or px <= 0:
        return None
    return px * vol

def compute_position_sizing(prob_up, vol, entry, sl, equity, multiplier=1.0, risk_budget=0.02, kelly_cap=0.25, base_vol=0.015):
    """T52 概率加权仓位（凯利 + 波动缩放 + 风险预算），纯函数 typed code，fail-closed。

    prob_up/vol/entry/equity 任一缺失或非法 → blocked（不伪造 qty）。
    凯利 f=2·prob_up−1 clamp [0,kelly_cap]（四分之一凯利上限）；波动高于基线 base_vol → 减仓；
    单笔风险 ≤ risk_budget×equity（以 |entry−sl|×qty×multiplier 计，sl 缺失时仅凯利）。
    """
    try:
        p = float(prob_up)
        v = float(vol)
        e = float(entry)
        eq = float(equity)
        m = float(multiplier or 1.0)
        rb = float(risk_budget or 0.02)
        cap = float(kelly_cap or 0.25)
        bv = float(base_vol or 0.015)
    except (TypeError, ValueError):
        return {'status': 'blocked', 'reason': 'invalid_input'}
    if p <= 0 or p >= 1 or v <= 0 or (e <= 0) or (eq <= 0) or (m <= 0):
        return {'status': 'blocked', 'reason': 'invalid_input'}
    kelly = max(0.0, min(2.0 * p - 1.0, cap))
    vol_scale = min(1.0, bv / v)
    frac = kelly * vol_scale
    if frac <= 0:
        return {'status': 'ok', 'qty': 0.0, 'kelly_frac': 0.0, 'vol_scale': 0.0, 'note': 'prob_up 中性，仓位 0'}
    qty = frac * eq / (e * m)
    try:
        s = float(sl)
        risk_sl = abs(e - s)
    except (TypeError, ValueError):
        risk_sl = None
    if risk_sl and risk_sl > 0:
        qty = min(qty, rb * eq / (risk_sl * m))
    return {'status': 'ok', 'qty': round(qty, 6), 'kelly_frac': round(kelly, 4), 'vol_scale': round(vol_scale, 4), 'note': '凯利+波动缩放+风险预算'}

__all__ = ['_atr_price', 'compute_position_sizing']
