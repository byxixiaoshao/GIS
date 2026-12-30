import asyncio
import html
import json
import logging
from body.external.webui.render import _risk_tier  # noqa: E402  # 地缘风险分级（_liquidity_ctx）
import hashlib
import os
import signal
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from body.external.webui import chart, deps, server_config
from body._shared.logger import get_logger
log = get_logger("main_server")
try:
    from body.intel.employment.ingest import query as emp_query  # noqa: E402
    from body.intel.employment.ingest import db as emp_db  # noqa: E402
    _EMPLOYMENT_READY = True
except Exception:
    emp_query = emp_db = None
    _EMPLOYMENT_READY = False
try:
    from body.intel.gaokao.ingest import db as gk_db  # noqa: E402
    from body.intel.gaokao.scripts.query_chain import query_chain as gk_query  # noqa: E402
    _GAOKAO_READY = True
except Exception:
    gk_db = None
    gk_query = None
    _GAOKAO_READY = False


def _jsonstr(v):
    """模板过滤器 jsonstr：JSON 编码字符串解码为友好中文，dict/list 重编码 ensure_ascii=False。"""
    if isinstance(v, str):
        if v.startswith('"'):
            try:
                return json.loads(v)
            except Exception:
                return v
        return v
    if isinstance(v, (dict, list, tuple)):
        try:
            return json.dumps(v, ensure_ascii=False)
        except Exception:
            return v
    return v

def _fedwatch_mc(tools_api):
    """黄金 7 日概率推演（fedwatch 加息概率作事件概率，确定性非 LLM）。"""
    try:
        comm = json.loads(tools_api.get_commodities())
        price = (comm.get("gold") or {}).get("price")
    except Exception:
        price = None
    if not price:
        return {"status": "blocked", "reason": "黄金现价取不到"}
    try:
        vol = json.loads(tools_api.quant_asset_volatility("GC=F", window=120))
    except Exception as e:
        return {"status": "blocked", "reason": str(e)}
    if vol.get("status") != "ok":
        return {"status": "blocked", "reason": vol.get("reason", "波动率不可算")}
    prob = 0.0
    try:
        f = json.loads(tools_api.get_cme_fedwatch_consensus())
        prob = (f.get("hike_25bp_pct") or 0) / 100.0
    except Exception:
        pass
    shock = {"prob": prob, "drift_shift": 0.0, "vol_multiplier": 1.0} if prob > 0 else None
    try:
        mc = json.loads(tools_api.quant_monte_carlo(
            price, vol["volatility"], days=7, simulations=10000, event_shock=shock))
    except Exception as e:
        return {"status": "blocked", "reason": str(e)}
    mc["fedwatch_prob"] = prob
    return mc

def _age_text(sec):
    """相对时间文本：30s 前 / 3m 前 / 2h 前 / 5d 前。"""
    sec = max(0, int(sec or 0))
    if sec < 60:
        return "%ds 前" % sec
    if sec < 3600:
        return "%dm 前" % (sec // 60)
    if sec < 86400:
        return "%dh 前" % (sec // 3600)
    return "%dd 前" % (sec // 86400)

def _settings_groups():
    """组装设置页分组数据：分组名 + 每项（路径/标签/单位/说明/当前值/范围）。"""
    out = {}
    for group, path, label, unit, desc, default, lo, hi in server_config.SCHEMA:
        out.setdefault(group, []).append({
            "path": path, "label": label, "unit": unit, "desc": desc,
            "value": server_config.get(path, default), "min": lo, "max": hi,
        })
    return [{"name": g, "items": v} for g, v in out.items()]

def _coerce_setting(path, raw):
    """按 SCHEMA 默认类型 + 范围校验，返回数值或抛 ValueError。"""
    row = next(r for r in server_config.SCHEMA if r[1] == path)
    default, lo, hi = row[5], row[6], row[7]
    try:
        if isinstance(default, bool):
            val = bool(raw) if isinstance(raw, bool) else str(raw).lower() in ("true", "1", "yes")
        elif isinstance(default, float):
            val = float(raw)
        else:
            val = int(raw)
    except (TypeError, ValueError):
        raise ValueError("必须是数字")
    if not (lo <= val <= hi):
        raise ValueError("必须在 %s ~ %s 之间" % (lo, hi))
    return val

def _liquidity_ctx(hours=24):
    """Tab 1：全球流动性 + 事件雷达 + 地缘风险（派生量汇总）。"""
    liq = deps.global_liquidity() or {}
    radar = deps.event_tag_counts(hours) or {}
    risk = deps.geo_risk(hours) or {}
    score = risk.get("score")
    label, cls = _risk_tier(score)
    items = liq.get("items") or []
    return {
        "items": items,
        "liq_available": any(it.get("level") is not None for it in items),
        "risk_appetite": liq.get("risk_appetite") or "neutral",
        "radar": radar,
        "tag_counts": radar.get("tag_counts") or {},
        "radar_total": radar.get("total", 0),
        "risk": risk,
        "risk_score": score,
        "risk_label": label,
        "risk_cls": cls,
        "risk_hits": risk.get("hits", 0),
        "risk_detail": risk.get("hits_detail") or [],
        "hours": hours,
    }

def _sentiment_ctx():
    """Tab 2：市场广度（涨跌家数）+ 新闻情绪（均值口径同首页）。"""
    breadth = deps.market_breadth() or {}
    news = deps.load_news(400)
    tones = [r[4] for r in news if r[4] is not None]
    avg_tone = sum(tones) / len(tones) if tones else 0.0
    tone_label = "偏利多" if avg_tone > 0.05 else ("偏利空" if avg_tone < -0.05 else "中性")
    tone_cls = "up" if avg_tone > 0.05 else ("down" if avg_tone < -0.05 else "")
    return {
        "breadth": breadth,
        "avg_tone": avg_tone,
        "tone_label": tone_label,
        "tone_cls": tone_cls,
        "tot": len(news),
        "src_cnt": len({r[2] for r in news}),
        "news_sample": news[:10],
    }

def _relationship_ctx(hours=24):
    """Tab 3【关系与传导】：确定性关系矩阵 + 规则 A/B/C 触发 + 流动性状态 + CME FedWatch。"""
    from body.core.crawler import relationship
    ctx = relationship.relationship_matrix(hours)
    # CME FedWatch（合并到 Tab3，2026-12-10）：数据卡 + 内嵌 MC 推演（复用 _fedwatch_mc）
    try:
        from body.core.data_engine import tools_api
        ctx["fw"] = json.loads(tools_api.get_cme_fedwatch_consensus())
        ctx["mc"] = _fedwatch_mc(tools_api)
    except Exception as e:
        ctx["fw"] = {"status": "blocked", "reason": str(e)}
        ctx["mc"] = {"status": "blocked", "reason": str(e)}
    return ctx
