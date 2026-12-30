#!/usr/bin/env python3
# domains.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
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
from .config import _AGRI_KEYS
from .config import ROOT


def _agri_food_pressure(items):
    """食品价格压力：农产品篮子当日涨跌聚合（纯实时真值，无日K zscore）。

    成分缺失不计入（missing 列出）；全部缺失 → blocked（不估算）。
    """
    chg, miss = [], []
    for k in _AGRI_KEYS:
        it = items.get(k) or {}
        if it.get("price") is not None and it.get("change_pct") is not None:
            chg.append(float(it["change_pct"]))
        else:
            miss.append(k)
    if not chg:
        return {"status": "blocked", "reason": "农产品篮子无任何成分行情（数据缺失，不估算）",
                "missing": miss}
    mean_pct = round(sum(chg) / len(chg), 2)
    up = sum(1 for c in chg if c > 0)
    down = sum(1 for c in chg if c < 0)
    if mean_pct >= 0.5:
        state = "tight"
    elif mean_pct <= -0.5:
        state = "loose"
    else:
        state = "neutral"
    return {"status": "ok", "mean_change_pct": mean_pct, "state": state,
            "up": up, "down": down, "flat": len(chg) - up - down,
            "n": len(chg), "missing": miss}

def _round_or_none(v, nd=3):
    try:
        if v is None:
            return None
        return round(float(v), nd)
    except Exception:
        return None

def fetch_commodities(symbols="", days=0):
    """fetch_commodities（实现迁 monitor/domains/commodities/collect.py，功能域拆分）。"""
    from body.intel.commodities.collect import fetch_commodities as _f
    return _f(symbols=symbols, days=days)

def fetch_agriculture(limit=10, since_hours=48, symbols=""):
    """农业情报聚合（实现迁 monitor/domains/agriculture/collect.py，S5 农业域）。"""
    from body.intel.agriculture.collect import fetch_agriculture as _f
    return _f(limit=limit, since_hours=since_hours, symbols=symbols)

def fetch_ai_tech(limit=10):
    """fetch_ai_tech（实现迁 monitor/domains/ai/collect.py，功能域拆分）。"""
    from body.intel.ai.collect import fetch_ai_tech as _f
    return _f(limit=limit)

def fetch_macro_calendar(days=7, impact="", limit=60, refresh=False):
    """fetch_macro_calendar（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_macro_calendar as _f
    return _f(days=days, impact=impact, limit=limit, refresh=refresh)

def fetch_credit_liquidity():
    """fetch_credit_liquidity（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_credit_liquidity as _f
    return _f()

def fetch_cme_fedwatch():
    """CME FedWatch 加息概率真值（FOMC 下次会议，确定性非 LLM）。

    复用 monitor/tools_api.get_cme_fedwatch_consensus（QuikStrike 链路 + 3h SQLite 缓存 +
    多级降级宏观日历判 gap），与 PolicyAgent、WebUI 同一来源，不新建抓取。
    成功：hike_25bp_pct / hold_pct / price_in_pct（=hike）/ next_meeting_date / source；
    fail-closed：全失败返回 blocked，绝不估算。
    """
    try:
        import sys as _sys
        _mon_dir = os.path.join(ROOT, "body")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _pkg = os.path.join(ROOT, "body", "core", "data_engine", "tools_api", "__init__.py")
        if os.path.exists(_pkg):
            import body.core.data_engine.tools_api as _tools
        else:
            import importlib.util as _ilu
            _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
            if not os.path.exists(_tp):
                return {"status": "error", "reason": "monitor/tools_api.py 不存在"}
            _tspec = _ilu.spec_from_file_location("_tools_api", _tp)
            _tools = _ilu.module_from_spec(_tspec)
            _tspec.loader.exec_module(_tools)
    except Exception as e:
        return {"status": "error", "reason": "tools_api 加载失败: %s" % e}
    try:
        import json as _json
        r = _json.loads(_tools.get_cme_fedwatch_consensus())
    except Exception as e:
        return {"status": "blocked", "reason": "CME FedWatch 不可得: %s" % e}
    if r.get("status") != "ok":
        return {"status": "blocked", "reason": r.get("reason") or str(r.get("status"))}
    return r

def fetch_employment(country="us", spark_points=40):
    """fetch_employment（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_employment as _f
    return _f(country=country, spark_points=spark_points)

def fetch_macro_cycle(economies=None, with_curves=False, render_chart=False):
    """fetch_macro_cycle（实现迁 monitor/domains/macro/collect.py，功能域拆分）。"""
    from body.intel.macro.collect import fetch_macro_cycle as _f
    return _f(economies=economies, with_curves=with_curves, render_chart=render_chart)

def fetch_livelihood(kind="snapshot", series_id="", city="", bounds=None):
    """fetch_livelihood（民生域：中国失业率/CPI/收入/社零/食品价格/POI密度，确定性非 LLM）。

    kind=snapshot（默认，各指标最新+走势）| series（单指标序列，需 series_id）
        | food（食品批发价）| agri（中华粮网农产品价：玉米/粳稻/籼稻全国均价）
        | poi（OSM POI 密度；传 city/bounds 动态搜索任意城市）。
    """
    from body.intel.livelihood.module import fetch_livelihood as _f
    return _f(kind=kind, series_id=series_id, city=city, bounds=bounds)
