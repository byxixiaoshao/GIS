"""模拟交易引擎 · market 模块（trade_engine/ 包拆分，行为零改动）。"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from body.strategy.sim_trade.trade_config import load_trade_whitelist


log = logging.getLogger("trade_engine")

STOP_LOSS_RATIO = 0.8    # 净值 ≤ 80%×初始资金 → 强平 + 结束该局

PROFIT_TARGET_RATIO = 1.2  # 净值 ≥ 120%×初始资金 → 达标结束该局（盈利目标默认 +20%）

LEVERAGE_MIN, LEVERAGE_MAX = 1, 30

LEVERAGE_MIN, LEVERAGE_MAX = 1, 30

NOTIONAL_CAP = 5_000_000.0  # T20：开仓名义规模上限（防异常大名义/脏价污染账户概览；正常局≤3M）

ENTRY_DEV_LIMIT = {"fx": 10.0, "equity": 5.0, "commodity": 5.0}

_FUTURES_MULTIPLIER = load_trade_whitelist()["futures_multiplier"]

_SPOT_MULTIPLIER = {"XAUUSD=X": 1}  # 伦敦金现：1 单位 = 1 盎司

_FX_MULTIPLIER = 100000  # 外汇标准手

_LEVERAGE_BY_CLASS = {"fx": 20, "commodity": 10, "equity": 1}

_COMMODITY_KEY = {"CL=F": "crude_oil", "BZ=F": "brent",
                  "GC=F": "gold", "XAUUSD=X": "gold_spot"}



def _pkg():
    """经包查找：测试 monkeypatch te.X 时调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.trade_engine as _t
    return _t

STOP_LOSS_RATIO = 0.8    # 净值 ≤ 80%×初始资金 → 强平 + 结束该局


PROFIT_TARGET_RATIO = 1.2  # 净值 ≥ 120%×初始资金 → 达标结束该局（盈利目标默认 +20%）


NOTIONAL_CAP = 5_000_000.0  # T20：开仓名义规模上限（防异常大名义/脏价污染账户概览；正常局≤3M）


ENTRY_DEV_LIMIT = {"fx": 10.0, "equity": 5.0, "commodity": 5.0}


_FUTURES_MULTIPLIER = load_trade_whitelist()["futures_multiplier"]


_SPOT_MULTIPLIER = {"XAUUSD=X": 1}  # 伦敦金现：1 单位 = 1 盎司


_FX_MULTIPLIER = 100000  # 外汇标准手


_LEVERAGE_BY_CLASS = {"fx": 20, "commodity": 10, "equity": 1}


_COMMODITY_KEY = {"CL=F": "crude_oil", "BZ=F": "brent",
                  "GC=F": "gold", "XAUUSD=X": "gold_spot"}



def classify(symbol):
    """返回 (asset_class, multiplier) 或 None（无法确定乘数 → unknown_contract）。

    分类顺序：期货/现货显式表 → 其它 =F（乘数缺失，拒绝）→ =X 外汇 → 股票/基金/ETF。
    """
    s = str(symbol or '').strip().upper()
    if not s:
        return None
    if s in _FUTURES_MULTIPLIER:
        return ('commodity', float(_FUTURES_MULTIPLIER[s]))
    if s in _SPOT_MULTIPLIER:
        return ('commodity', float(_SPOT_MULTIPLIER[s]))
    if s.endswith('=F'):
        return None
    if s.endswith('=X'):
        return ('fx', float(_FX_MULTIPLIER))
    return ('equity', 1.0)

def default_leverage(asset_class):
    return _LEVERAGE_BY_CLASS.get(asset_class, 1)

def clamp_leverage(lev):
    return max(LEVERAGE_MIN, min(LEVERAGE_MAX, int(lev)))

def get_realtime_price(symbol):
    """返回 (price, source) 或 (None, reason)。复用 tools_api 既有函数，不新建抓取。"""
    s = str(symbol or '').strip().upper()
    cls, _ = classify(s) or (None, None)
    try:
        from body.core.data_engine import tools_api as ta
    except Exception as e:
        return (None, f'tools_api_unavailable:{e}')
    try:
        if cls == 'commodity':
            key = _COMMODITY_KEY.get(s)
            if not key:
                return (None, 'no_commodity_key')
            p = ta._commodity_realtime_price(key)
            return (float(p), 'commodities_cache') if p else (None, 'no_quote')
        if cls == 'fx':
            raw = ta.get_forex_pair(s)
            d = json.loads(raw) if isinstance(raw, str) else raw
            if d.get('found'):
                rate = (d.get('pair') or {}).get('rate')
                return (float(rate), 'fx') if rate else (None, 'no_quote')
            return (None, 'no_quote')
        hit = ta.search_asset(s)
        if hit.get('found'):
            p = (hit.get('asset') or {}).get('price_or_nav')
            if p:
                p = float(p)
                src = hit.get('type') or 'equity'
                if src in ('stock', 'etf'):
                    try:
                        q = ta._sina_cn_quote(s)
                        if q and q[0]:
                            _dpct = abs(float(q[0]) - p) / p * 100
                            if _dpct > 1.0:
                                log.warning('价格分歧 %s: 本地库 %.3f vs 新浪 %.3f (+%.2f%%)', s, p, float(q[0]), _dpct)
                                src = '%s_diverged' % src
                    except Exception:
                        pass
                return (p, src)
        q = ta._sina_cn_quote(s)
        if q:
            src = 'sina_cn_cache_stale' if q[3] else 'sina_cn_fallback'
            return (float(q[0]), src)
        for _fn, _tag in ((ta._sina_us_quote, 'sina_us'), (ta._sina_hk_quote, 'sina_hk')):
            q = _fn(s)
            if q:
                src = '%s_cache_stale' % _tag if q[3] else '%s_fallback' % _tag
                return (float(q[0]), src)
        return (None, 'no_quote')
    except Exception as e:
        log.warning('取价失败 %s: %s', s, e)
        return (None, f'price_error:{e}')

def get_realtime_prices(symbols, limit=100):
    """批量取实时价（多标的入口，T39③）。

    逐个复用 get_realtime_price（单标的 TTL 缓存 + 本地库优先，命中不打网络），
    返回 [{symbol, price, source, ok}]；取不到价的 ok=False、price=None（不伪造）。
    """
    out = []
    for s in list(symbols or [])[:max(1, int(limit or 100))]:
        try:
            price, source = get_realtime_price(s)
        except Exception as e:
            price, source = (None, 'price_error:%s' % type(e).__name__)
        out.append({'symbol': str(s), 'price': price, 'source': source, 'ok': bool(price and price > 0)})
    return out

__all__ = ['classify', 'default_leverage', 'clamp_leverage', 'get_realtime_price', 'get_realtime_prices', 'STOP_LOSS_RATIO', 'PROFIT_TARGET_RATIO', 'LEVERAGE_MIN', 'LEVERAGE_MAX', 'NOTIONAL_CAP', 'ENTRY_DEV_LIMIT', '_FUTURES_MULTIPLIER', '_SPOT_MULTIPLIER', '_FX_MULTIPLIER', '_LEVERAGE_BY_CLASS', '_COMMODITY_KEY']
