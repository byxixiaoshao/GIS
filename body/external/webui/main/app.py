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

from .helpers import _jsonstr, _liquidity_ctx, _sentiment_ctx
from .compat import STATIC_VER, _static_vers, _McpPathCompat, _NoSlashMcpCompat, _front_server_config, _src_warnings
from .background import _stop, _bg_thread, _gold_minute_thread, _run_bg_cycle, _background_refresh_loop, _gold_minute_loop
from .pages import router as pages_router
from .api import router as api_router

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_HERE)
_WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_MON = os.path.join(_WORKSPACE, "body")
for _p in (_HERE, _WORKSPACE, _MON):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from body.external.mcp import mcp_server as _mcp_server  # noqa: E402

@asynccontextmanager
async def lifespan(_app):
    """FastAPI 生命周期：启动时打印 AGPL 声明，拉起后台刷新/详情/新闻/商品/复盘/宏观预热
    守护线程（均 daemon 不阻塞启动）；关闭时置 _stop 事件。"""
    global _bg_thread
    # uvicorn 日志级别：统一走 config.yml logging.level（不依赖 CLI --log-level，不破坏 start_all.sh）
    try:
        _uv_lvl = getattr(logging, str(server_config.get("logging.level", "INFO")).upper(), logging.INFO)
        for _n in ("uvicorn", "uvicorn.access", "uvicorn.error"):
            logging.getLogger(_n).setLevel(_uv_lvl)
    except Exception:
        pass
    # AGPL v3 授权声明：每次服务启动输出一次（命令行/MCP 亦同，见 license_notice）
    try:
        from utils.license_notice import print_license_notice
        print_license_notice()
    except Exception:
        pass
    if os.environ.get("UNIVERSE_BG", "1") != "0":
        _stop.clear()
        _bg_thread = threading.Thread(target=_background_refresh_loop,
                                      name="bg-refresh", daemon=True)
        _bg_thread.start()
        log.info("后台刷新线程已启动")
        # 标的详情全量抓取（按需优先队列 + 增量）：独立后台线程，
        # 启动先构建待抓队列（增量），再循环逐只抓取；用户访问时 prioritize 排前。
        if os.environ.get("DETAIL_BG", "1") != "0":
            try:
                from body.core.crawler import detail_fetcher
                detail_fetcher.fetcher.build_queue()
                _det_thread = threading.Thread(
                    target=detail_fetcher.fetcher.loop, name="detail-fetcher", daemon=True)
                _det_thread.start()
                log.info("标的详情抓取线程已启动，队列 %d",
                                                     detail_fetcher.fetcher.status()["queue"])
            except Exception as e:
                log.error("标的详情抓取线程启动失败: %s", e)
        # 新闻按需加载：启动时确保近 5 天全量（不足则新浪 7x24 翻页补足，
        # 后台渐进，不阻塞启动；后续按需查询走 news_engine.ensure_recent_days）
        if os.environ.get("NEWS_BG", "1") != "0":
            try:
                def _news_warmup():
                    """预热：确保近 5 天新闻全量（不足则新浪 7x24 翻页补足，后台渐进）。"""
                    try:
                        from body.intel.news.engine import ensure_recent_days
                        ensure_recent_days(days=5, min_count=2000)
                        log.info("新闻近5天全量预热完成")
                    except Exception as e:
                        log.warning("新闻预热失败: %s", e)
                threading.Thread(target=_news_warmup, name="news-warmup", daemon=True).start()
            except Exception as e:
                log.error("新闻预热线程启动失败: %s", e)
        # 大宗商品/流动性预热：冷启动后台预取（yfinance 被墙限流回退慢），
        # 页面首访命中 TTL 缓存即快，不阻塞启动也不阻塞首访同步拉取。
        try:
            def _comm_warmup():
                """预热：大宗商品/流动性（yfinance 被墙限流回退慢，后台预取填充缓存）。"""
                try:
                    from body.core.data_engine import tools_api
                    tools_api.get_commodities()
                    tools_api.get_global_liquidity()
                    log.info("大宗商品/流动性预热完成")
                except Exception as e:
                    log.warning("商品/流动性预热失败: %s", e)
            threading.Thread(target=_comm_warmup, name="comm-warmup", daemon=True).start()
        except Exception as e:
            log.error("商品预热线程启动失败: %s", e)
        # 每日复盘检查（fail-open，不阻塞启动）：距上次经验图谱 > 23h 则异步触发一次 ReflectionAgent
        try:
            def _daily_reflect_check():
                """每日复盘检查（fail-open）：距上次经验图谱 > 23h 则异步触发一次 ReflectionAgent。"""
                try:
                    from body.strategy.sim_trade import trade_engine as te
                    from body.scheduler import agent_tree
                    latest = (te.list_experience_graphs(limit=1).get("graphs") or [])
                    need = True
                    if latest:
                        try:
                            dt = datetime.strptime(latest[0]["created_at"], "%Y-%m-%d %H:%M:%S")
                            need = (datetime.now() - dt).total_seconds() > 23 * 3600
                        except Exception:
                            need = True
                    if need:
                        res = agent_tree.run_daily_reflection()
                        log.info("每日复盘完成: %s", (res or {}).get("save"))
                except Exception as e:
                    log.warning("每日复盘检查失败（fail-open）: %s", e)
            threading.Thread(target=_daily_reflect_check, name="daily-reflect", daemon=True).start()
        except Exception as e:
            log.error("每日复盘线程启动失败: %s", e)
        # 每日 SQLite 快照备份（VACUUM INTO，保留 7 份 + 过期清理；fail-open，不阻塞启动）
        try:
            from body.core import db_backup
            db_backup._start_daily_backup_thread()
        except Exception as e:
            log.error("每日快照线程启动失败（fail-open）: %s", e)
        # 守护进程 watchdog（#5 监控自恢复）：监测 news/analyzer/stock/fund，崩溃→自动重启；
        # 不破坏现有守护进程（仅重启已死进程，幂等，fail-open 不阻塞启动）。
        try:
            from body.core import watchdog
            watchdog._start_watchdog_thread()
        except Exception as e:
            log.error("watchdog 线程启动失败（fail-open）: %s", e)
        # 宏观/地缘预热：预取慢源（全球指数/汇率/商品/地缘风险）填充 deps 缓存，
        # 页面首访/主块轮询直接命中，不在访问时才现拉网络。
        try:
            def _web_warmup():
                """预热：宏观/地缘慢源（全球指数/汇率/商品/地缘风险）填充 deps 缓存。"""
                try:
                    import deps
                    deps.macro_geo(24)  # global_markets/geo_risk 预热填充 deps 缓存
                    from body.core.data_engine import macro_data
                    macro_data.get_macro_snapshot()
                    log.info("宏观/地缘预热完成")
                except Exception as e:
                    log.warning("宏观/地缘预热失败: %s", e)
            threading.Thread(target=_web_warmup, name="web-warmup", daemon=True).start()

            def _relationship_warmup():
                """预热：关系矩阵（relationship_matrix 24h）填充缓存。"""
                try:
                    from body.core.crawler import relationship
                    relationship.relationship_matrix(24)
                    log.info("关系矩阵预热完成")
                except Exception as e:
                    log.warning("关系矩阵预热失败: %s", e)
            threading.Thread(target=_relationship_warmup, name="relationship-warmup", daemon=True).start()

            # 农业情报预热：冷启动后台预取（NASS/ESMIS/农业农村部/作物解析），
            # 填充 agriculture_data 180s TTL 缓存，页面首访直接命中不现拉网络。
            def _agri_warmup():
                """预热：农业情报（NASS/ESMIS/农业农村部）填充 180s 缓存。"""
                try:
                    import body.core.data_engine.core_engine as _ce2
                    _ce2.fetch_agriculture(limit=8, since_hours=72)
                    log.info("农业情报预热完成")
                except Exception as e:
                    log.warning("农业情报预热失败: %s", e)
            threading.Thread(target=_agri_warmup, name="agri-warmup", daemon=True).start()
        except Exception as e:
            log.error("宏观预热线程启动失败: %s", e)
    global _gold_minute_thread
    if os.environ.get("GOLD_MINUTE_BG", "1") != "0":
        _gold_minute_thread = threading.Thread(target=_gold_minute_loop,
                                               name="gold-minute", daemon=True)
        _gold_minute_thread.start()
        log.info("黄金分钟采集线程已启动")
    # T23①：启动时扫描未触发的唤醒任务——服务端/进程重启会让后台 sleep/轮询进程丢失，
    # 任务记录仍在（pending）但不会自动触发，这里告警供 AI 用 wake_relaunch / wake_due 恢复。
    try:
        from body.strategy.sim_trade import trade_engine as _te_wake
        _pend = _te_wake.list_wakes("pending")
        _lgw = log
        if _pend:
            _lgw.warning(
                "启动检查：%d 个唤醒任务为 pending（%s）。若环境/容器重启导致后台任务丢失，"
                "AI 可逐个调 sim_trade(action='wake_relaunch', task_id=...) 恢复；仍在运行则勿重复恢复。",
                len(_pend),
                ", ".join("task%s %s(%s)" % (t.get("id"), t.get("title") or "?",
                                         t.get("trigger_type") or "time") for t in _pend[:10]))
        _due = _te_wake.due_wakes()
        if _due:
            _lgw.warning(
                "有 %d 个唤醒任务已到期未触发：%s（AI 调 sim_trade(action='wake_fire', task_id=...) 补触发）",
                len(_due), ", ".join("task%s" % t.get("id") for t in _due[:10]))
    except Exception as e:
        log.error("唤醒任务扫描失败: %s", e)
    # main server 统一：启动 MCP session_manager（streamable_http 需显式 run，
    # mount 不会自动跑 child lifespan）。module 级已调 streamable_http_app() 创建 manager。
    _mcp_cm = _mcp_server.mcp.session_manager.run()
    await _mcp_cm.__aenter__()
    try:
        yield
    finally:
        await _mcp_cm.__aexit__(None, None, None)
        _stop.set()
        if _bg_thread is not None:
            # 后台线程里跑的是全宇宙入库 + 网络抓取，单轮可达数十秒；
            # 5s 等不到就放弃 join，daemon 线程随进程退出即可。
            _bg_thread.join(timeout=30)


app = FastAPI(title="信息栈", lifespan=lifespan)

@app.exception_handler(Exception)
async def _unhandled_exc_handler(request: Request, exc: Exception):
    """未处理异常：记录 500（含 traceback）到统一 logger，响应保持 FastAPI 默认形态。

    只记日志不改响应结构（status=500 detail=Internal Server Error，与默认一致），
    避免破坏既有客户端错误解析；MCP 子应用（挂载）走自身错误处理，不在此拦截。
    """
    import traceback as _tb
    log.error("未处理异常 %s %s: %s\n%s",
              request.method, request.url.path, repr(exc),
              "".join(_tb.format_exception(type(exc), exc, exc.__traceback__)))
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


app.mount("/static", StaticFiles(directory=os.path.join(_HERE, "static")), name="static")

from body.intel.fund.routes import register_routes as _fund_routes  # noqa: E402
from body.intel.stock.routes import register_routes as _stock_routes  # noqa: E402
from body.intel.commodities.routes import register_routes as _commodities_routes  # noqa: E402
from body.intel.agriculture.routes import register_routes as _agriculture_routes  # noqa: E402
from body.intel.news.routes import register_routes as _news_routes  # noqa: E402
from body.intel.policy.routes import register_routes as _policy_routes  # noqa: E402
from body.intel.ai.routes import register_routes as _ai_routes  # noqa: E402
from body.intel.macro.routes import register_routes as _macro_routes  # noqa: E402
from body.intel.fx.routes import register_routes as _fx_routes  # noqa: E402
from body.intel.geo.routes import register_routes as _geo_routes  # noqa: E402
from body.strategy.sim_trade.routes import register_routes as _trading_routes  # noqa: E402

_fund_routes(app); _stock_routes(app); _commodities_routes(app); _agriculture_routes(app)
_news_routes(app); _policy_routes(app); _ai_routes(app); _macro_routes(app)
_fx_routes(app); _geo_routes(app); _trading_routes(app)

app.include_router(pages_router)
app.include_router(api_router)

from body.external.api_v1 import router as api_v1_router  # noqa: E402
app.include_router(api_v1_router)

_mcp_app = _McpPathCompat(_mcp_server.mcp.streamable_http_app())
app.mount("/mcp", _mcp_app)

app.add_middleware(_NoSlashMcpCompat)

templates.env.globals["STATIC_VER"] = STATIC_VER
templates.env.globals["front_config"] = _front_server_config
templates.env.globals["deps_page_window"] = _page_window
templates.env.globals["source_warnings"] = _src_warnings
templates.env.globals["chg_html"] = chg_html
templates.env.globals["chg_pill"] = chg_pill
templates.env.globals["state_pill"] = state_pill
templates.env.globals["mkt_pill"] = mkt_pill
templates.env.globals["mkt_status"] = mkt_status
templates.env.globals["risk_level"] = _risk_level
templates.env.globals["sparkline"] = chart.sparkline
templates.env.globals["assets_text"] = assets_text
templates.env.filters["safe_url"] = safe_url
templates.env.filters["macro_num"] = macro_num
templates.env.filters["jsonstr"] = _jsonstr
templates.env.globals["risk_tier"] = _risk_tier

@app.middleware("http")
async def _static_no_cache(request, call_next):
    """缓存策略：静态资源 no-cache（迭代期改 app.js/theme.css 后须拿到新文件）；
    页面响应 no-store（防浏览器缓存旧内容/旧告警黄牌）。"""
    response = await call_next(request)
    if request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache"
    else:
        response.headers.setdefault("Cache-Control", "no-store")
    return response
