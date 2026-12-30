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
from .compat import STATIC_VER, _static_vers, _front_server_config, _src_warnings
router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    """首页概览：市场快照 + 黄金/标普摘要。"""
    snap = deps.market_snapshot()
    by_name = {d["name"]: d for d in snap}
    gold = by_name.get("黄金", {})
    sp = by_name.get("标普500", {})
    return _render(request, "pages/home.html", title="首页概览", active="home",
                   gold=gold, sp=sp, snap=snap)

@router.get("/partials/home-live", response_class=HTMLResponse)
def home_live(request: Request):
    """首页统计条 + 核心走势片段（htmx 每 30s 局部刷新，不整页重跑）。"""
    snap = deps.market_snapshot()
    by_name = {d["name"]: d for d in snap}
    gold = by_name.get("黄金", {})
    sp = by_name.get("标普500", {})
    news = deps.load_news(400, hours=24)  # 统计条与「24小时」口径一致，只数近一天
    events = deps.load_events(4)
    tot = deps.news_count(24)  # 不受 400 行截断影响的真实计数
    src_cnt = len({r[2] for r in news})
    tones = [r[4] for r in news if r[4] is not None]
    avg_tone = sum(tones) / len(tones) if tones else 0.0
    tone_label = "偏利多" if avg_tone > 0.05 else ("偏利空" if avg_tone < -0.05 else "中性")
    tone_cls = "up" if avg_tone > 0.05 else ("down" if avg_tone < -0.05 else "")
    histories = [(d["name"], d.get("history") or []) for d in snap if d.get("history")]
    chart_json = chart.price_chart(histories)
    import datetime
    return _render(request, "partials/home_live.html", title="首页概览",
                   gold=gold, sp=sp, snap=snap, tot=tot, src_cnt=src_cnt,
                   avg_tone=avg_tone, tone_label=tone_label, tone_cls=tone_cls,
                   events=events, chart_json=chart_json,
                   now=datetime.datetime.now().strftime("%H:%M:%S"))

@router.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request):
    """金价走势页：可选标的列表 + 粒度选择（daily/min1/min5/min60）。"""
    snap = deps.market_snapshot()
    names = [m["name"] for m in snap if m.get("history")]
    selected = request.query_params.getlist("sel") or names[:2]
    gran = request.query_params.get("gran") or "daily"
    if gran not in ("daily", "min1", "min5", "min60"):
        gran = "daily"
    return _render(request, "pages/trends.html", title="金价走势", active="trends",
                   names=names, selected=selected, gran=gran)

@router.get("/partials/trends-chart", response_class=HTMLResponse)
def trends_chart(request: Request):
    """走势图局部刷新（htmx）：分时（仅黄金）或日线多标的序列。"""
    gran = request.query_params.get("gran") or "daily"
    if gran in ("min1", "min5", "min60"):  # 分时只对黄金可用，忽略标的勾选
        klt = {"min1": 1, "min5": 5, "min60": 60}[gran]
        pts = deps.gold_intraday(klt) or []
        label = {"min1": "黄金 · 当日分时", "min5": "黄金 · 近5日分时",
                 "min60": "黄金 · 近1月小时线"}[gran]
        chart_json = (chart.dated_chart([(label, [p[0] for p in pts],
                                          [p[1] for p in pts])]) if pts else None)
        from body.core.crawler import market_data  # noqa: E402  惰性导入，避免拖慢 app 启动
        src = market_data.gold_intraday_last_src
        if not pts:
            empty_note = ("分时暂无数据：外部分时源（东财）不可达，已切到本地新浪现货逐分钟采集，"
                          "稍后可见走势")
            chart_note = None
        elif src == "local":
            empty_note = None
            chart_note = ("本地自建分时（新浪现货逐分钟采集）：外部分时源东财暂不可达，历史分钟不回溯")
        else:
            empty_note = chart_note = None
        return _render(request, "partials/trends_chart.html", title="金价走势",
                       chart_json=chart_json, empty_note=empty_note, chart_note=chart_note)
    dated = deps.dated_history()  # [{name, dates, closes, source}]
    selected = request.query_params.getlist("sel")
    series = [(m["name"], m["dates"], m["closes"])
              for m in dated if m["name"] in selected and m["closes"]]
    return _render(request, "partials/trends_chart.html", title="金价走势",
                   chart_json=chart.dated_chart(series, dual_days=365))

@router.get("/perf", response_class=HTMLResponse)
def perf_page(request: Request):
    """服务端性能监控：抓取速度 / DB写入速度 / 系统资源 / 守护进程（独立页面）。"""
    return _render(request, "pages/perf.html", title="性能监控", active="perf")

@router.get("/partials/perf-refresh", response_class=HTMLResponse)
def perf_refresh(request: Request):
    """性能主块（htmx 每 5s 刷新）。纯本地采集，不干扰被监控进程。"""
    from body.external.webui import performance
    data = performance.snapshot()
    return _render(request, "partials/perf_refresh.html", title="性能监控",
                   m=data)

@router.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    """数据源健康看板（独立页面）：全部信息源的成功/失败/原因/最后更新时间。"""
    return _render(request, "pages/sources.html", title="数据源健康", active="sources")

@router.get("/partials/sources-refresh", response_class=HTMLResponse)
def sources_refresh(request: Request):
    """健康看板主块（前端每 5s 刷新）。失败源标黄并推 WebUI 告警，恢复时推「已恢复」。"""
    from body.external.webui import alerts
    from body.external.webui import source_health
    rows = []
    for r in source_health.all_rows():
        r = dict(r)
        r["age_text"] = _age_text(r["age_sec"])
        rows.append(r)
    err = sum(1 for r in rows if r["status"] == "error" and not r["stale"])
    stale = sum(1 for r in rows if r["stale"])
    ok = len(rows) - err - stale
    return _render(request, "partials/sources_refresh.html", title="数据源健康",
                   m={"rows": rows, "ok": ok, "err": err, "stale": stale,
                      "pending_alerts": alerts.pending_count()})

@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    """服务端设置：运行时参数在线编辑（保存即热生效，无需重启进程）。"""
    return _render(request, "pages/settings.html", title="服务端设置",
                   active="settings", cfg=_settings_groups())

@router.get("/detail", response_class=HTMLResponse)
def detail_page(request: Request,
                kind: str = Query("stock"),
                code: str = Query("")):
    """标的详情页：类型（stock/fund）+ 标的选择 + 主体容器。"""
    stocks = deps.stock_snapshot()
    funds = deps.fund_snapshot()
    if not code:
        if kind == "stock" and stocks:
            code = stocks[0]["symbol"]
        elif funds:
            code = funds[0]["code"]
    return _render(request, "pages/detail.html", title="标的详情", active="detail",
                   kind=kind, code=code, stocks=stocks, funds=funds)

@router.get("/partials/detail-main", response_class=HTMLResponse)
def detail_main(request: Request,
                kind: str = Query("stock"),
                code: str = Query("")):
    """工具栏（类型+标的选择）+ 主体容器。切「类型」时重渲染此块，
    使 code 下拉框跟随新 kind 重新填充（修基金看不了的问题）。"""
    stocks = deps.stock_snapshot()
    funds = deps.fund_snapshot()
    items = stocks if kind == "stock" else funds
    field = "symbol" if kind == "stock" else "code"
    valid = {it[field] for it in items}
    if code not in valid:
        code = items[0][field] if items else ""
    return _render(request, "partials/detail_main.html", title="标的详情",
                   kind=kind, code=code, stocks=stocks, funds=funds)

@router.get("/partials/detail-body", response_class=HTMLResponse)
def detail_body(request: Request,
                kind: str = Query("stock"),
                code: str = Query(""),
                page: int = Query(1)):
    """标的详情主体（htmx 局部刷新）：日K 图 + 相关新闻分页 + 关联主题。"""
    # 用户查看某标的详情 → 若该标的日K未抓完，立刻提到全量抓取队列队首（加载排前）
    if kind == "stock" and code:
        try:
            from body.core.crawler import detail_fetcher
            detail_fetcher.fetcher.prioritize(code)
        except Exception:
            pass
    dates, closes, meta = deps.instrument_history(kind, code)
    related, terms = deps.related_news(kind, code, meta)
    chart_json = chart.trend_chart(dates, closes, name=meta.get("name", ""))
    hi = max(closes) if closes else None
    lo = min(closes) if closes else None
    # 相关新闻默认只保留前 10 条，往下用户手动加载（分页 page_size=10）
    page_rows, pages, page, total = deps.paginate(related, page, page_size=10)
    return _render(request, "partials/detail_body.html", title="标的详情",
                   kind=kind, code=code, meta=meta, dates=dates, closes=closes,
                   chart_json=chart_json, hi=hi, lo=lo,
                   related=page_rows, page=page, pages=pages, total=total,
                   terms=terms)

@router.get("/factors", response_class=HTMLResponse)
def factors_page(request: Request, hours: int = Query(24)):
    """多因子雷达页：两 tab（流动性 & 事件雷达 / 情绪·资金·广度）。"""
    return _render(request, "pages/factors.html", title="多因子雷达",
                   active="factors", hours=hours)

@router.get("/partials/factors-liquidity", response_class=HTMLResponse)
def factors_liquidity(request: Request, hours: int = Query(24)):
    """Tab 1 局部：全球流动性卡片 + 事件雷达标签条 + 地缘风险条。"""
    return _render(request, "partials/factors_liquidity.html",
                   title="多因子雷达", **_liquidity_ctx(hours))

@router.get("/partials/factors-sentiment", response_class=HTMLResponse)
def factors_sentiment(request: Request):
    """Tab 2 局部：市场广度 + 新闻情绪。"""
    return _render(request, "partials/factors_sentiment.html",
                   title="多因子雷达", **_sentiment_ctx())

@router.get("/partials/factors-relationship", response_class=HTMLResponse)
def factors_relationship(request: Request, hours: int = Query(24)):
    """Tab 3 局部：关系与传导（网络图 + 规则 A/B/C 触发 + 流动性状态）。"""
    return _render(request, "partials/factors_relationship.html",
                   title="关系与传导", **_relationship_ctx(hours))

@router.get("/partials/factors-macro", response_class=HTMLResponse)
def factors_macro(request: Request, hours: int = Query(24)):
    """Tab 3 局部：宏观传导（FedWatch 加息概率 + 关系与传导，两独立区块并列）。"""
    return _render(request, "partials/factors_macro.html",
                   title="宏观传导", **_relationship_ctx(hours))

@router.get("/partials/factors-credit", response_class=HTMLResponse)
def factors_credit(request: Request):
    """Tab 4 局部：信用与流动性深度（HY OAS + SOFR + 美债曲线，FRED）。"""
    return _render(request, "partials/factors_credit.html",
                   title="信用与流动性", credit=deps.credit_liquidity())

@router.get("/employment", response_class=HTMLResponse)
def employment_page(request: Request):
    """就业情报页：模块概览 + 搜索（专业/岗位/行业/区域/政策）。"""
    ctx = {}
    if _EMPLOYMENT_READY:
        conn = emp_db.connect()
        try:
            ctx["summary"] = emp_query.summary(conn)
        finally:
            conn.close()
    else:
        ctx["error"] = "employment_module_missing"
    return _render(request, "pages/employment.html", title="就业情报",
                   active="employment", **ctx)

@router.get("/livelihood", response_class=HTMLResponse)
def livelihood_page(request: Request):
    """民生面板页：中国民生（失业率4口径/CPI/收入/社零/食品价格）快照 + 食品批发价卡。"""
    entries = []
    food = []
    poi = []
    agri = []
    demo = []
    try:
        from body.core.data_engine import livelihood as _lv
        entries = _lv.get_livelihood_snapshot(spark_points=40)
        food = _lv.get_food_price()
        poi = _lv.get_poi_density()
        agri = _lv.get_agri_price()
        demo = _lv.get_demographic().get("items", [])
    except Exception as e:
        entries = []
    return _render(request, "pages/livelihood.html", title="民生",
                   active="livelihood", entries=entries, food=food, poi=poi,
                   agri=agri, demo=demo)

@router.get("/domestic", response_class=HTMLResponse)
def domestic_page(request: Request):
    """国内宏观补充页：财政/FAI/外贸/地产（macro 域 CN_* 序列）。"""
    groups = {"fiscal": {}, "fai": {}, "trade": {}, "house": {}, "bond": {},
              "retail": {}, "energy": {}, "logistics": {}, "capital": {},
              "tax": {}, "saving": {}, "industry": {}, "gdp": {}, "employment": {}, "income": {},
              "region": {}, "city": {}, "sentiment": {}}
    try:
        from body.core.data_engine import macro_data as _md
        dom = _md.get_domestic_snapshot().get("domestic", {})
        for sid, e in dom.items():
            if sid.startswith("CN_PROV_"):
                groups["region"][sid] = e
            elif sid.startswith("CN_CITY_CC_"):
                groups["city"][sid] = e
            elif sid.startswith("CN_CONFIDENCE") or sid.startswith("CN_SENTIMENT"):
                groups["sentiment"][sid] = e
            elif sid.startswith("CN_GDP"):
                groups["gdp"][sid] = e
            elif sid.startswith("CN_UNEMP"):
                groups["employment"][sid] = e
            elif sid.startswith("CN_INCOME"):
                groups["income"][sid] = e
            elif sid.startswith("CN_FISCAL") or sid.startswith("CN_GOV_FUND") or sid.startswith("CN_LAND"):
                groups["fiscal"][sid] = e
            elif sid.startswith("CN_FAI"):
                groups["fai"][sid] = e
            elif sid.startswith("CN_EXPORT") or sid.startswith("CN_IMPORT") or sid.startswith("CN_TRADE"):
                groups["trade"][sid] = e
            elif sid.startswith("CN_HOUSEHOLD"):
                groups["saving"][sid] = e
            elif sid.startswith("CN_HOUSE") or sid.startswith("CN_REALESTATE"):
                groups["house"][sid] = e
            elif sid.startswith("CN_SPECIAL") or sid.startswith("CN_LOCALBOND"):
                groups["bond"][sid] = e
            elif sid.startswith("CN_RETAIL"):
                groups["retail"][sid] = e
            elif sid.startswith("CN_ELEC") or sid.startswith("CN_CRUDE"):
                groups["energy"][sid] = e
            elif sid.startswith("CN_FREIGHT") or sid.startswith("CN_PORT") or sid.startswith("CN_POSTAL") or sid.startswith("CN_EXPRESS"):
                groups["logistics"][sid] = e
            elif sid.startswith("CN_STOCK") or sid.startswith("CN_IPO"):
                groups["capital"][sid] = e
            elif sid.startswith("CN_TAX"):
                groups["tax"][sid] = e
            elif sid.startswith("CN_HOUSEHOLD"):
                groups["saving"][sid] = e
            elif sid.startswith("CN_IND"):
                groups["industry"][sid] = e
    except Exception:
        groups = {"fiscal": {}, "fai": {}, "trade": {}, "house": {}, "bond": {},
                  "retail": {}, "energy": {}, "logistics": {}, "capital": {},
                  "tax": {}, "saving": {}, "industry": {}, "gdp": {}, "employment": {}, "income": {}}
    return _render(request, "pages/domestic.html", title="国内宏观",
                   active="domestic", groups=groups)

@router.get("/gaokao", response_class=HTMLResponse)
def gaokao_page(request: Request):
    """高考高校页：学校→专业目录→选科→分数线/位次/计划/录取数（fail-closed）。"""
    return _render(request, "pages/gaokao.html", title="高考高校",
                   active="gaokao", ready=_GAOKAO_READY)
