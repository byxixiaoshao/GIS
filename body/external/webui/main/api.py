import asyncio
import html
import json
import logging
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
from render import (templates, _render, _page_window, _is_htmx, _chg_cls, _arrow,
                    chg_html, chg_pill, state_pill, _mkt_dot_cls, mkt_pill, mkt_status,
                    safe_url, _risk_level, _last_update, assets_text, macro_num, _risk_tier)  # noqa: E402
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

from .helpers import (_jsonstr, _age_text, _settings_groups, _coerce_setting, _fedwatch_mc,
                      _liquidity_ctx, _sentiment_ctx, _relationship_ctx)
from .compat import STATIC_VER
router = APIRouter()


@router.get("/api/settings")
def api_settings():
    """设置页数据：按分组返回全部参数（当前值 + 范围 + 说明）。"""
    return {"groups": _settings_groups()}

@router.post("/api/settings")
async def api_settings_save(request: Request):
    """保存设置：body {settings:{path:value}}，白名单 + 类型 + 范围校验后写 config.yml。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    settings = (body or {}).get("settings") or {}
    changed, errors = [], {}
    for path, raw in settings.items():
        if path not in server_config.DEFAULTS:
            errors[path] = "未知参数"
            continue
        try:
            val = _coerce_setting(path, raw)
            server_config.set_value(path, val)
            changed.append(path)
        except ValueError as e:
            errors[path] = str(e)
        except KeyError as e:
            errors[path] = str(e)
    return {"ok": not errors, "changed": changed, "errors": errors}

@router.get("/api/apiconfig")
def api_apiconfig_get():
    """读取 api.yml 原始内容（供设置页弹窗编辑，含密钥属敏感但仅本地回显）。"""
    from body.utils import apiconfig
    try:
        with open(apiconfig.CONFIG_PATH, encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "content": content}

@router.post("/api/apiconfig")
async def api_apiconfig_save(request: Request):
    """保存 api.yml：YAML 校验通过才写回；写回后清缓存，各进程按 mtime 热加载生效。"""
    from body.utils import apiconfig
    import yaml
    try:
        body = await request.json()
    except Exception:
        body = {}
    content = (body or {}).get("content", "")
    if not content.strip():
        return {"ok": False, "error": "内容为空，未保存"}
    try:
        yaml.safe_load(content)
    except Exception as e:
        return {"ok": False, "error": "YAML 解析失败：%s" % e}
    try:
        with open(apiconfig.CONFIG_PATH, "w", encoding="utf-8") as f:
            f.write(content)
    except OSError as e:
        return {"ok": False, "error": "写入失败：%s" % e}
    apiconfig.reload()
    return {"ok": True}

@router.post("/employment/api")
def employment_api(request: Request, kind: str = Form("summary"),
                   keyword: str = Form(""), major: str = Form(""),
                   occupation: str = Form(""), industry: str = Form(""),
                   region: str = Form(""), recruit_type: str = Form(""),
                   major_type: str = Form("")):
    """就业查询 API：kind=summary|link|recruitment|major|industry|occupation|policy|regional。"""
    if not _EMPLOYMENT_READY:
        return {"status": "blocked", "reason": "employment_module_missing"}
    conn = emp_db.connect()
    try:
        if kind == "link":
            r = emp_query.link(conn, major=major or None, occupation=occupation or None,
                               industry=industry or None, region=region or None)
        elif kind == "recruitment":
            r = emp_query.search_recruitment(conn, keyword=keyword, recruit_type=recruit_type, region=region)
        elif kind == "major":
            r = emp_query.search_major_outcome(conn, keyword=keyword, major_type=major_type)
        elif kind == "industry":
            r = emp_query.search_industry(conn, industry=industry, keyword=keyword)
        elif kind == "occupation":
            r = emp_query.search_occupation(conn, keyword=keyword, region=region)
        elif kind == "policy":
            r = emp_query.search_policy(conn, keyword=keyword, region=region, industry=industry)
        elif kind == "regional":
            r = emp_query.search_regional(conn, keyword=keyword, region=region, industry=industry)
        elif kind == "quality_gate":
            r = emp_query.quality_gate(conn)
        else:
            r = emp_query.summary(conn)
    finally:
        conn.close()
    return r

@router.post("/gaokao/api")
def gaokao_api(request: Request, university: str = Form(""),
               province: str = Form(""), year: str = Form("")):
    """高考查询 API：university + 可选 province/year → query_chain（blocked 不伪造）。

    university 留空 → 返回学校列表（school_list，初始展示用，全量前端分页）。
    """
    if not _GAOKAO_READY or gk_query is None:
        return {"status": "blocked", "reason": "gaokao_module_missing"}
    if not university.strip():
        conn = gk_db.connect()
        try:
            cols = ["university_name", "province", "is_985", "is_211",
                    "is_double_first_class", "school_type", "affiliation"]
            rows = conn.execute(
                "SELECT " + ",".join(cols) + " FROM university ORDER BY university_name"
            ).fetchall()
        finally:
            conn.close()
        schools = [dict(zip(cols, r)) for r in rows]
        return {"status": "ok", "schools": schools, "total": len(schools),
                "note": "school_list（初始展示，全量前端分页）"}
    return gk_query(university.strip(), province=province.strip() or None,
                    year=year.strip() or None)

@router.post("/api/watchlist")
async def api_watchlist(request: Request):
    """加入/移除动态监控标的（watchlist）。

    body: {action: "add"|"remove", symbol, kind?, name?}。
    add 时 kind/name 缺省由 search_asset 解析；返回 {ok, ...}。
    """
    from body.core.crawler import relationship
    try:
        body = await request.json()
    except Exception:
        return {"ok": False, "error": "body 需为 JSON"}
    body = body or {}
    action = body.get("action")
    symbol = body.get("symbol")
    if action == "add":
        return relationship.add_watch(symbol, body.get("kind"), body.get("name"))
    if action == "remove":
        return relationship.remove_watch(symbol)
    return {"ok": False, "error": "action 须为 add/remove"}

@router.get("/api/activity")
def activity_status():
    """topbar「服务端正在抓取」状态：当前活动抓取任务（无则空列表）。"""
    from body.external.webui import activity
    return {"active": activity.snapshot()}

@router.get("/api/livelihood")
def api_livelihood(kind: str = "snapshot", series_id: str = "", city: str = "",
                   q: str = "", bounds: str = ""):
    """民生查询 API（中国：失业率/CPI/收入/社零/食品价格/POI密度）。

    kind=snapshot（默认，各指标最新+走势）| series（单指标序列，需 series_id）
        | food（食品批发价）| poi（OSM POI 密度）。
    poi 动态搜索：city=长春（或 q=长春）geocode 任意城市；bounds="s,w,n,e" 直接传坐标。
    """
    from body.core.data_engine.core_engine import fetch_livelihood
    _b = None
    if bounds:
        try:
            _b = tuple(float(x) for x in bounds.split(","))
            if len(_b) != 4:
                return {"status": "blocked", "reason": "bounds 须 4 个数字 (s,w,n,e)"}
        except Exception:
            return {"status": "blocked", "reason": "bounds 格式错误 (s,w,n,e)"}
    return fetch_livelihood(kind=kind, series_id=series_id,
                            city=city or q, bounds=_b)

@router.get("/api/alerts")
def api_alerts():
    """服务端异常告警（数据源限流 / IP 封禁 / 抓取失败）：未确认列表，前端弹 toast。"""
    from body.external.webui import alerts
    return {"alerts": alerts.get_alerts(limit=20)}

@router.post("/api/alerts/ack")
async def api_alerts_ack(request: Request):
    """确认告警：body {ids:[...]} 或空则确认全部，确认后不再弹。"""
    from body.external.webui import alerts
    try:
        body = await request.json()
    except Exception:
        body = {}
    ids = (body or {}).get("ids") or None
    return {"ok": True, "acked": alerts.ack_alerts(ids)}

@router.post("/api/shutdown")
async def api_shutdown():
    """优雅关闭 Web 服务（侧边栏「关机」经确认后调用）。

    延迟向本进程发 SIGTERM，交由 uvicorn 正常收尾退出（lifespan 清理后退出）。
    只停 Web 服务进程，不触碰任何数据 / 数据库文件；后台 daemon（news / stock /
    fund / analyzer）由 start_all.sh 独立拉起，不随 Web 退出而停止。
    延迟 0.6s 是为了让本响应先回到前端，前端再轮询掉线确认已停。
    """
    loop = asyncio.get_running_loop()
    loop.call_later(0.6, lambda: os.kill(os.getpid(), signal.SIGTERM))
    return {"ok": True, "msg": "服务正在关闭"}

@router.get("/api/dashboard_data")
def api_dashboard_data(hours: int = Query(24)):
    """多因子仪表盘聚合 JSON：流动性 + 事件雷达 + 广度 + 情绪。"""
    liq = _liquidity_ctx(hours)
    sent = _sentiment_ctx()
    import datetime
    return {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "liquidity": {
            "items": liq["items"],
            "risk_appetite": liq["risk_appetite"],
            "available": liq["liq_available"],
        },
        "event_radar": {
            "window_hours": hours,
            "total": liq["radar_total"],
            "tag_counts": liq["tag_counts"],
            "geo_risk_score": liq["risk_score"],
            "geo_risk_label": liq["risk_label"],
        },
        "breadth": sent["breadth"],
        "sentiment": {
            "avg_tone": round(sent["avg_tone"], 3),
            "tone_label": sent["tone_label"],
            "total_news": sent["tot"],
            "sources": sent["src_cnt"],
        },
    }

@router.get("/api/event_radar")
def api_event_radar(hours: int = Query(24)):
    """事件雷达 JSON：近 N 小时事件标签分布 + 地缘风险指数与命中明细。"""
    radar = deps.event_tag_counts(hours) or {}
    risk = deps.geo_risk(hours) or {}
    label, _cls = _risk_tier(risk.get("score"))
    return {
        "window_hours": hours,
        "total": radar.get("total", 0),
        "tag_counts": radar.get("tag_counts") or {},
        "by_region": radar.get("by_region") or {},
        "geo_risk": {
            "score": risk.get("score"),
            "hits": risk.get("hits", 0),
            "label": label,
            "detail": risk.get("hits_detail") or [],
        },
    }
