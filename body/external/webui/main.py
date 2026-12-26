"""FastAPI + htmx 前端（替代 Streamlit 的局部刷新版）。

复用 monitor 根目录引擎的只读函数；数据层零改动。与 Streamlit 并行跑在不同端口。
"""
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

from fastapi import FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

_HERE = os.path.dirname(os.path.abspath(__file__)) # body/external/webui/
_ROOT = os.path.dirname(_HERE) # body/external/
_WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))  # body/external/webui -> workspace
_MON = os.path.join(_WORKSPACE, "body")
for _p in (_HERE, _WORKSPACE, _MON):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from body.external.webui import chart, deps, server_config  # noqa: E402

# 移植模块：就业情报（employment）+ 高考高校（gaokao），数据在 refactor_workshop/data/
try:  # 模块缺失时降级（webapp 其余功能不受影响）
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

# ---- 启动后台线程：首次全量入库全市场宇宙，随后周期增量刷新报价/新闻/政策 ----
# 非阻塞：服务立即起，初始化在 daemon 线程跑。UNIVERSE_BG=0 关停；UNIVERSE_REFRESH_SEC 调间隔。
_stop = threading.Event()
_bg_thread = None
_gold_minute_thread = None


def _run_bg_cycle(full):
    """后台一次数据初始化/刷新。full=True 含全市场宇宙全量，否则仅刷新报价。"""
    lg = logging.getLogger("universe")
    from body.core.data_engine import tools_api  # noqa: E402  惰性导入，避免拖慢 app 启动
    from body.core.data_engine import universe_engine  # noqa: E402
    try:
        if full:
            lg.info("启动初始化：全市场宇宙入库 …")
            lg.info("宇宙入库 %s", universe_engine.ingest_all_universe())
        else:
            lg.info("周期增量：刷新全市场报价 …")
            universe_engine.refresh_universe_quotes()
    except Exception as e:  # 线程永不因单次失败退出
        lg.error("宇宙入库失败: %s", e)
    # 全球数据落运行时库：tools.db 的港/日/欧等标的进 stock.db、全球新闻进 news.db，
    # 使 /stocks /news 页可见；启动即算，不等到访问。随后为有日K源的全球标的算技术指标。
    try:
        lg.info("全球数据同步到运行时库 %s", universe_engine.sync_global_to_runtime())
        if full:
            lg.info("全球标的指标 %s", universe_engine.compute_global_indicators())
    except Exception as e:
        lg.error("全球同步失败: %s", e)
    try:
        lg.info("ingest_all（自选K线+新闻+政策）…")
        lg.info("ingest_all %s", tools_api.ingest_all())
    except Exception as e:
        lg.error("ingest_all 失败: %s", e)
    # 宏观结构化数据：轻量（FRED/VIX/日历）每轮入库；重接口（中国宏观/资金流/
    # 估值/贵金属）自带 24h 节流，启动全量时 force 执行，周期轮按节流自动跳过。
    try:
        from body.core.data_engine import macro_data  # noqa: E402
        lg.info("宏观轻量 %s", macro_data.ingest_macro_light())
        # OECD 季度GDP：自带限流感知节流（补齐期 30min / 维护期 24h，失败也记尝试→等待重试），
        # 每轮检查、到期才真抓，单次限 3 国（缺失优先，其次落后当前季的国）。
        lg.info("OECD 季度GDP %s", macro_data.ingest_oecd_gdp())
        lg.info("宏观全量 %s", macro_data.ingest_macro_heavy(force=full))
    except Exception as e:
        lg.error("宏观入库失败: %s", e)
    # 官方政策原件（政府网公文/海外央行RSS）：低频 12h 节流，与每轮 ingest_policies
    # （官方快讯）互补写同一 policies 表。启动即抓不靠手动 CLI，源不可达时安全跳过。
    try:
        from body.core.crawler import fetch_policies  # noqa: E402
        lg.info("官方政策原件 %s", fetch_policies.ingest_policy_docs())
    except Exception as e:
        lg.error("官方政策抓取失败: %s", e)


def _background_refresh_loop():
    """后台刷新守护线程：首轮全量宇宙入库，随后按 UNIVERSE_REFRESH_SEC 周期增量刷新报价。"""
    lg = logging.getLogger("universe")
    interval = int(os.environ.get("UNIVERSE_REFRESH_SEC", "600"))
    first = True
    while not _stop.is_set():
        try:
            _run_bg_cycle(full=first)
        except Exception as e:  # 兜底，绝不让线程崩
            lg.error("后台周期异常: %s", e)
        first = False
        if _stop.wait(timeout=interval):
            break
    lg.info("后台刷新线程退出")


def _gold_minute_loop():
    """黄金自建分时采集守护（实现迁 monitor/domains/gold/engine.py，S3 黄金域）。"""
    from body.intel.gold.engine import gold_minute_loop as _f
    _f(_stop)


@asynccontextmanager
async def lifespan(_app):
    """FastAPI 生命周期：启动时打印 AGPL 声明，拉起后台刷新/详情/新闻/商品/复盘/宏观预热
    守护线程（均 daemon 不阻塞启动）；关闭时置 _stop 事件。"""
    global _bg_thread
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
        logging.getLogger("universe").info("后台刷新线程已启动")
        # 标的详情全量抓取（按需优先队列 + 增量）：独立后台线程，
        # 启动先构建待抓队列（增量），再循环逐只抓取；用户访问时 prioritize 排前。
        if os.environ.get("DETAIL_BG", "1") != "0":
            try:
                from body.core.crawler import detail_fetcher
                detail_fetcher.fetcher.build_queue()
                _det_thread = threading.Thread(
                    target=detail_fetcher.fetcher.loop, name="detail-fetcher", daemon=True)
                _det_thread.start()
                logging.getLogger("universe").info("标的详情抓取线程已启动，队列 %d",
                                                     detail_fetcher.fetcher.status()["queue"])
            except Exception as e:
                logging.getLogger("universe").error("标的详情抓取线程启动失败: %s", e)
        # 新闻按需加载：启动时确保近 5 天全量（不足则新浪 7x24 翻页补足，
        # 后台渐进，不阻塞启动；后续按需查询走 news_engine.ensure_recent_days）
        if os.environ.get("NEWS_BG", "1") != "0":
            try:
                def _news_warmup():
                    """预热：确保近 5 天新闻全量（不足则新浪 7x24 翻页补足，后台渐进）。"""
                    try:
                        from body.intel.news.engine import ensure_recent_days
                        ensure_recent_days(days=5, min_count=2000)
                        logging.getLogger("universe").info("新闻近5天全量预热完成")
                    except Exception as e:
                        logging.getLogger("universe").warning("新闻预热失败: %s", e)
                threading.Thread(target=_news_warmup, name="news-warmup", daemon=True).start()
            except Exception as e:
                logging.getLogger("universe").error("新闻预热线程启动失败: %s", e)
        # 大宗商品/流动性预热：冷启动后台预取（yfinance 被墙限流回退慢），
        # 页面首访命中 TTL 缓存即快，不阻塞启动也不阻塞首访同步拉取。
        try:
            def _comm_warmup():
                """预热：大宗商品/流动性（yfinance 被墙限流回退慢，后台预取填充缓存）。"""
                try:
                    from body.core.data_engine import tools_api
                    tools_api.get_commodities()
                    tools_api.get_global_liquidity()
                    logging.getLogger("universe").info("大宗商品/流动性预热完成")
                except Exception as e:
                    logging.getLogger("universe").warning("商品/流动性预热失败: %s", e)
            threading.Thread(target=_comm_warmup, name="comm-warmup", daemon=True).start()
        except Exception as e:
            logging.getLogger("universe").error("商品预热线程启动失败: %s", e)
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
                        logging.getLogger("universe").info("每日复盘完成: %s", (res or {}).get("save"))
                except Exception as e:
                    logging.getLogger("universe").warning("每日复盘检查失败（fail-open）: %s", e)
            threading.Thread(target=_daily_reflect_check, name="daily-reflect", daemon=True).start()
        except Exception as e:
            logging.getLogger("universe").error("每日复盘线程启动失败: %s", e)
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
                    logging.getLogger("universe").info("宏观/地缘预热完成")
                except Exception as e:
                    logging.getLogger("universe").warning("宏观/地缘预热失败: %s", e)
            threading.Thread(target=_web_warmup, name="web-warmup", daemon=True).start()

            def _relationship_warmup():
                """预热：关系矩阵（relationship_matrix 24h）填充缓存。"""
                try:
                    from body.core.crawler import relationship
                    relationship.relationship_matrix(24)
                    logging.getLogger("universe").info("关系矩阵预热完成")
                except Exception as e:
                    logging.getLogger("universe").warning("关系矩阵预热失败: %s", e)
            threading.Thread(target=_relationship_warmup, name="relationship-warmup", daemon=True).start()

            # 农业情报预热：冷启动后台预取（NASS/ESMIS/农业农村部/作物解析），
            # 填充 agriculture_data 180s TTL 缓存，页面首访直接命中不现拉网络。
            def _agri_warmup():
                """预热：农业情报（NASS/ESMIS/农业农村部）填充 180s 缓存。"""
                try:
                    import sys as _sys2
                    _fm2 = os.path.join(os.path.dirname(_ROOT), "finance_macro")
                    if _fm2 not in _sys2.path:
                        _sys2.path.insert(0, _fm2)
                    import body.core.data_engine.core_engine as _ce2
                    _ce2.fetch_agriculture(limit=8, since_hours=72)
                    logging.getLogger("universe").info("农业情报预热完成")
                except Exception as e:
                    logging.getLogger("universe").warning("农业情报预热失败: %s", e)
            threading.Thread(target=_agri_warmup, name="agri-warmup", daemon=True).start()
        except Exception as e:
            logging.getLogger("universe").error("宏观预热线程启动失败: %s", e)
    global _gold_minute_thread
    if os.environ.get("GOLD_MINUTE_BG", "1") != "0":
        _gold_minute_thread = threading.Thread(target=_gold_minute_loop,
                                               name="gold-minute", daemon=True)
        _gold_minute_thread.start()
        logging.getLogger("gold_minute").info("黄金分钟采集线程已启动")
    # T23①：启动时扫描未触发的唤醒任务——服务端/进程重启会让后台 sleep/轮询进程丢失，
    # 任务记录仍在（pending）但不会自动触发，这里告警供 AI 用 wake_relaunch / wake_due 恢复。
    try:
        from body.strategy.sim_trade import trade_engine as _te_wake
        _pend = _te_wake.list_wakes("pending")
        _lgw = logging.getLogger("wake")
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
        logging.getLogger("wake").error("唤醒任务扫描失败: %s", e)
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
app.mount("/static", StaticFiles(directory=os.path.join(_HERE, "static")), name="static")

# 接口整合（S7+）：各域 register_routes 聚合注册，路由实现迁入 monitor/domains/*/routes.py。
# 入口薄、各域自含（同 MCP register_mcp 模式）；行为零改动：仅迁移路由定义，不改 URL/响应。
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

_fund_routes(app)
_stock_routes(app)
_commodities_routes(app)
_agriculture_routes(app)
_news_routes(app)
_policy_routes(app)
_ai_routes(app)
_macro_routes(app)
_fx_routes(app)
_geo_routes(app)
_trading_routes(app)

# ---- main server 统一：合并对外 API v1（/api/v1/*）+ MCP（/mcp）到本 server ----
# ① 对外 API v1：api_v1.router（鉴权 X-API-Key，fail-closed）直接 include 到 webui app。
from body.external.api_v1 import router as api_v1_router  # noqa: E402
app.include_router(api_v1_router)

# ② MCP：streamable_http_app() 暴露 /mcp（HTTP 端点并入本 server；stdio 独立运行仍保留，
#    由 mcp_server.py __main__ 驱动）。streamable_http_path 已设为 "/"，mount 到 /mcp 后
#    Starlette strip 前缀即命中内部根路由。
from body.external.mcp import mcp_server as _mcp_server  # noqa: E402
_mcp_app = _mcp_server.mcp.streamable_http_app()  # 触发 session_manager 惰性创建
app.mount("/mcp", _mcp_app)

# 静态资源版本号（基于文件内容 md5）：改 app.js/theme.css 后重启即变 URL，强制浏览器拉新。
# 用内容 hash 而非 mtime：PRoot 下 mtime 可能不随写入更新，会导致版本号不变、浏览器继续用缓存旧 CSS。
_STATIC_DIR = os.path.join(_HERE, "static")


def _static_vers():
    """静态资源版本：app.js + theme.css 内容组合 hash（任一变化 → 版本变，浏览器拿新资源）。

    原实现取 max(单独 hash)，会被更大的 theme.css hash 掩盖 app.js 改动（缓存不失效）。
    """
    out = b""
    for _rel in ("js/app.js", "css/theme.css"):
        _p = os.path.join(_STATIC_DIR, _rel)
        if os.path.exists(_p):
            with open(_p, "rb") as _f:
                out += _f.read()
    return str(int(hashlib.md5(out).hexdigest()[:10], 16))


STATIC_VER = _static_vers()
# 接口整合：templates/_render/_page_window 及模板/路由辅助函数迁至共享 render.py（各域 register_routes 共用）。
from render import (templates, _render, _page_window, _is_htmx, _chg_cls, _arrow,
                    chg_html, chg_pill, state_pill, _mkt_dot_cls, mkt_pill, mkt_status,
                    safe_url, _risk_level, _last_update, assets_text, macro_num, _risk_tier)  # noqa: E402

# 保留 templates 在模块命名空间（旧引用 templates.* 仍可用），globals 设置在下方。
templates.env.globals["STATIC_VER"] = STATIC_VER


def _front_server_config():
    """前端注入的服务端运行参数（base.html 内联 window.__SERVER_CONFIG__）。

    改 config.yml 保存即热生效：每次渲染页面时重新读取，无需重启。
    """
    return {
        "toast_ttl_ms": int(server_config.get("alerts.toast_ttl_sec", 10) * 1000),
        "alert_poll_ms": int(server_config.get("alerts.alert_poll_ms", 4000)),
        "sources_poll_ms": int(server_config.get("alerts.sources_poll_ms", 5000)),
    }


templates.env.globals["front_config"] = _front_server_config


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


templates.env.globals["deps_page_window"] = _page_window


def _src_warnings():
    """顶部黄牌：当前不可达的数据源（尽力而为，读库失败返回空）。"""
    try:
        return deps.source_warnings()
    except Exception:
        return []


templates.env.globals["source_warnings"] = _src_warnings


templates.env.globals["chg_html"] = chg_html
templates.env.globals["chg_pill"] = chg_pill
templates.env.globals["state_pill"] = state_pill
templates.env.globals["mkt_pill"] = mkt_pill
templates.env.globals["mkt_status"] = mkt_status
templates.env.globals["risk_level"] = _risk_level
templates.env.globals["sparkline"] = chart.sparkline
templates.env.globals["assets_text"] = assets_text
# 模板里写 href="{{ url | safe_url }}"（过滤 javascript:/data: 等 scheme）
templates.env.filters["safe_url"] = safe_url
templates.env.filters["macro_num"] = macro_num


# 解码 JSON 编码字符串（如 '"\u5b66..."'）为友好中文；dict/list 重编码 ensure_ascii=False；其余原样
import json as _json
def _jsonstr(v):
    """模板过滤器 jsonstr：JSON 编码字符串解码为友好中文，dict/list 重编码 ensure_ascii=False。"""
    if isinstance(v, str):
        if v.startswith('"'):
            try:
                return _json.loads(v)
            except Exception:
                return v
        return v
    if isinstance(v, (dict, list, tuple)):
        try:
            return _json.dumps(v, ensure_ascii=False)
        except Exception:
            return v
    return v
templates.env.filters["jsonstr"] = _jsonstr


templates.env.globals["risk_tier"] = _risk_tier


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    """首页概览：市场快照 + 黄金/标普摘要。"""
    snap = deps.market_snapshot()
    by_name = {d["name"]: d for d in snap}
    gold = by_name.get("黄金", {})
    sp = by_name.get("标普500", {})
    return _render(request, "pages/home.html", title="首页概览", active="home",
                   gold=gold, sp=sp, snap=snap)


@app.get("/partials/home-live", response_class=HTMLResponse)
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


@app.get("/trends", response_class=HTMLResponse)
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


@app.get("/partials/trends-chart", response_class=HTMLResponse)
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


@app.get("/perf", response_class=HTMLResponse)
def perf_page(request: Request):
    """服务端性能监控：抓取速度 / DB写入速度 / 系统资源 / 守护进程（独立页面）。"""
    return _render(request, "pages/perf.html", title="性能监控", active="perf")


@app.get("/partials/perf-refresh", response_class=HTMLResponse)
def perf_refresh(request: Request):
    """性能主块（htmx 每 5s 刷新）。纯本地采集，不干扰被监控进程。"""
    from body.external.webui import performance
    data = performance.snapshot()
    return _render(request, "partials/perf_refresh.html", title="性能监控",
                   m=data)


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


@app.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    """数据源健康看板（独立页面）：全部信息源的成功/失败/原因/最后更新时间。"""
    return _render(request, "pages/sources.html", title="数据源健康", active="sources")


@app.get("/partials/sources-refresh", response_class=HTMLResponse)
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


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    """服务端设置：运行时参数在线编辑（保存即热生效，无需重启进程）。"""
    return _render(request, "pages/settings.html", title="服务端设置",
                   active="settings", cfg=_settings_groups())


@app.get("/api/settings")
def api_settings():
    """设置页数据：按分组返回全部参数（当前值 + 范围 + 说明）。"""
    return {"groups": _settings_groups()}


@app.post("/api/settings")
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


@app.get("/api/apiconfig")
def api_apiconfig_get():
    """读取 api.yml 原始内容（供设置页弹窗编辑，含密钥属敏感但仅本地回显）。"""
    from body.utils import apiconfig
    try:
        with open(apiconfig.CONFIG_PATH, encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "content": content}


@app.post("/api/apiconfig")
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


@app.get("/detail", response_class=HTMLResponse)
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


@app.get("/partials/detail-main", response_class=HTMLResponse)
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


@app.get("/partials/detail-body", response_class=HTMLResponse)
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


# ================= 多因子雷达（/factors + JSON API）=================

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


@app.get("/factors", response_class=HTMLResponse)
def factors_page(request: Request, hours: int = Query(24)):
    """多因子雷达页：两 tab（流动性 & 事件雷达 / 情绪·资金·广度）。"""
    return _render(request, "pages/factors.html", title="多因子雷达",
                   active="factors", hours=hours)


@app.get("/partials/factors-liquidity", response_class=HTMLResponse)
def factors_liquidity(request: Request, hours: int = Query(24)):
    """Tab 1 局部：全球流动性卡片 + 事件雷达标签条 + 地缘风险条。"""
    return _render(request, "partials/factors_liquidity.html",
                   title="多因子雷达", **_liquidity_ctx(hours))


@app.get("/partials/factors-sentiment", response_class=HTMLResponse)
def factors_sentiment(request: Request):
    """Tab 2 局部：市场广度 + 新闻情绪。"""
    return _render(request, "partials/factors_sentiment.html",
                   title="多因子雷达", **_sentiment_ctx())


@app.get("/partials/factors-relationship", response_class=HTMLResponse)
def factors_relationship(request: Request, hours: int = Query(24)):
    """Tab 3 局部：关系与传导（网络图 + 规则 A/B/C 触发 + 流动性状态）。"""
    return _render(request, "partials/factors_relationship.html",
                   title="关系与传导", **_relationship_ctx(hours))


@app.get("/partials/factors-macro", response_class=HTMLResponse)
def factors_macro(request: Request, hours: int = Query(24)):
    """Tab 3 局部：宏观传导（FedWatch 加息概率 + 关系与传导，两独立区块并列）。"""
    return _render(request, "partials/factors_macro.html",
                   title="宏观传导", **_relationship_ctx(hours))


@app.get("/partials/factors-credit", response_class=HTMLResponse)
def factors_credit(request: Request):
    """Tab 4 局部：信用与流动性深度（HY OAS + SOFR + 美债曲线，FRED）。"""
    return _render(request, "partials/factors_credit.html",
                   title="信用与流动性", credit=deps.credit_liquidity())


# ---- 移植模块：就业情报（data/refactor_workshop/data/jobs.db） ----
@app.get("/employment", response_class=HTMLResponse)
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


@app.post("/employment/api")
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


# ---- 移植模块：高考高校（data/refactor_workshop/data/gaokao.db） ----
@app.get("/gaokao", response_class=HTMLResponse)
def gaokao_page(request: Request):
    """高考高校页：学校→专业目录→选科→分数线/位次/计划/录取数（fail-closed）。"""
    return _render(request, "pages/gaokao.html", title="高考高校",
                   active="gaokao", ready=_GAOKAO_READY)


@app.post("/gaokao/api")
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


@app.post("/api/watchlist")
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


@app.get("/api/activity")
def activity_status():
    """topbar「服务端正在抓取」状态：当前活动抓取任务（无则空列表）。"""
    from body.external.webui import activity
    return {"active": activity.snapshot()}


@app.get("/api/alerts")
def api_alerts():
    """服务端异常告警（数据源限流 / IP 封禁 / 抓取失败）：未确认列表，前端弹 toast。"""
    from body.external.webui import alerts
    return {"alerts": alerts.get_alerts(limit=20)}


@app.post("/api/alerts/ack")
async def api_alerts_ack(request: Request):
    """确认告警：body {ids:[...]} 或空则确认全部，确认后不再弹。"""
    from body.external.webui import alerts
    try:
        body = await request.json()
    except Exception:
        body = {}
    ids = (body or {}).get("ids") or None
    return {"ok": True, "acked": alerts.ack_alerts(ids)}


@app.post("/api/shutdown")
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


@app.get("/api/dashboard_data")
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


@app.get("/api/event_radar")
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
