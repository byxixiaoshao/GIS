#!/usr/bin/env python3
# market.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
import datetime
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
import feedparser
from curl_cffi import requests as creq
log = logging.getLogger("core_engine")
from .config import ROOT
from .config import log


_market_clock_mod = None

def _get_market_clock():
    """懒加载 monitor/market_clock（缓存模块引用，供 _session_marker 用）。"""
    global _market_clock_mod
    if _market_clock_mod is None:
        try:
            import importlib.util as _ilu
            _p = os.path.join(ROOT, "body", "core", "crawler", "market_clock.py")
            if os.path.exists(_p):
                _spec = _ilu.spec_from_file_location("_market_clock", _p)
                _market_clock_mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_market_clock_mod)
        except Exception as e:
            log.warning("market_clock 加载失败: %s", e)
            _market_clock_mod = False
    return _market_clock_mod or None

def _session_marker(symbol):
    """数据诚实性：标的当前会话状态。返回 {session,label,is_stale,market,market_label}。

    is_stale=True 表示当前价为收盘/昨收（非实时），供调用方标注——休市仍能取数，
    但须诚实告知这是最近收盘而非实时价。market_clock 不可用时回退 unknown（不伪造）。
    """
    try:
        _mc = _get_market_clock()
        if _mc is not None:
            s = _mc.get_session(symbol)
            return {"session": s.get("session"), "label": s.get("label"),
                    "is_stale": not bool(s.get("is_open")),
                    "market": s.get("market"), "market_label": s.get("market_label")}
    except Exception as e:
        log.warning("session 标记失败 %s: %s", symbol, e)
    return {"session": "unknown", "label": "未知", "is_stale": None,
            "market": None, "market_label": None}

def _write_px_cache(key, value):
    """写 tools_api 的 cache 表（px_* 键）——T37②：MCP 取到价即落 cache，供直连进程
    在 TTL 内读缓存（修 T19 只修一半，让跨进程共享真正成立）。尽力而为，绝不抛异常。"""
    try:
        import json as _j
        import sqlite3 as _sq
        import time as _t
        db = os.path.join(ROOT, "data", "shared.db")
        conn = _sq.connect(db, timeout=10)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         (key, _j.dumps(value, ensure_ascii=False), _t.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.debug("px_cache 写失败 %s: %s", key, e)

def _sina_date_of(key, p):
    """从新浪 hq_str 原始字段取数据时点（'YYYY-MM-DD'），取不到返回 None（不伪造）。

    key 为带前缀请求代码：gb_(美股 p[3]='YYYY-MM-DD HH:MM:SS')、sh|sz(A股 p[30]=日期)、
    hf_(商品期货 p[12]=日期)、rt_hk(港股无日期字段 -> None)。
    """
    k = (key or "").lower()
    try:
        if k.startswith("gb_"):
            d = (p[3] or "").strip()
            return d[:10] if len(d) >= 10 else None
        if k.startswith(("sh", "sz")):
            d = (p[30] or "").strip() if len(p) > 30 else ""
            return d or None
        if k.startswith("hf_"):
            d = (p[12] or "").strip() if len(p) > 12 else ""
            return d or None
    except (IndexError, TypeError):
        return None
    return None

_NET_MOD = None

def _net():
    """惰性加载 monitor/net（统一 HTTP 层，双等级回退），避免顶部 import 失败。"""
    global _NET_MOD
    if _NET_MOD is None:
        import importlib as _il2
        _NET_MOD = _il2.import_module("body.utils.net")
    return _NET_MOD

def fetch_stock(us=None, cn=None, hk=None):
    """fetch_stock（实现迁 monitor/domains/stock/collect.py，功能域拆分）。"""
    from body.intel.stock.collect import fetch_stock as _f
    return _f(us=us, cn=cn, hk=hk)

def fetch_gold(spot_symbol="XAU", etf="sh518880"):
    """客观抓取黄金现货+ETF（实现迁 monitor/domains/gold/collect.py，S3 黄金域）。"""
    from body.intel.gold.collect import fetch_gold as _f
    return _f(spot_symbol=spot_symbol, etf=etf)

def fetch_fund(etf=None, offsite=None):
    """fetch_fund（实现迁 monitor/domains/fund/collect.py，功能域拆分）。"""
    from body.intel.fund.collect import fetch_fund as _f
    return _f(etf=etf, offsite=offsite)
