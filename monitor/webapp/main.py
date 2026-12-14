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

_HERE = os.path.dirname(os.path.abspath(__file__)) # webapp/
_ROOT = os.path.dirname(_HERE) # monitor/（引擎 stock_engine/fund_engine/market_data/ui/news_engine）
for _p in (_HERE, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import chart  # noqa: E402  纯数据图表配置（ECharts），无 plotly/streamlit 依赖
import deps  # noqa: E402
import server_config  # noqa: E402

# ---- 启动后台线程：首次全量入库全市场宇宙，随后周期增量刷新报价/新闻/政策 ----
# 非阻塞：服务立即起，初始化在 daemon 线程跑。UNIVERSE_BG=0 关停；UNIVERSE_REFRESH_SEC 调间隔。
_stop = threading.Event()
_bg_thread = None
_gold_minute_thread = None


def _run_bg_cycle(full):
    """后台一次数据初始化/刷新。full=True 含全市场宇宙全量，否则仅刷新报价。"""
    lg = logging.getLogger("universe")
    import tools_api  # noqa: E402  惰性导入，避免拖慢 app 启动
    import universe_engine  # noqa: E402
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
        import macro_data  # noqa: E402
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
        import fetch_policies  # noqa: E402
        lg.info("官方政策原件 %s", fetch_policies.ingest_policy_docs())
    except Exception as e:
        lg.error("官方政策抓取失败: %s", e)


def _background_refresh_loop():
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
    """黄金自建分时采集守护：每 GOLD_MINUTE_SEC 秒采一次新浪 hf_XAU 现货落库。

    东财分钟源被墙时供金价走势页分时视图回退（自建序列）。GOLD_MINUTE_SEC<=0 关闭。
    """
    lg = logging.getLogger("gold_minute")
    interval = int(os.environ.get("GOLD_MINUTE_SEC", "60"))
    if interval <= 0:
        lg.info("黄金分钟采集已关闭（GOLD_MINUTE_SEC<=0）")
        return
    lg.info("黄金分钟采集线程就绪，间隔 %ds", interval)
    while not _stop.is_set():
        if _stop.wait(timeout=interval):
            break
        try:
            import market_data
            s = market_data.gold_minute_sample()
            if s:
                lg.info("黄金分钟采样 %s %.2f", s[0], s[1])
        except Exception as e:
            lg.error("黄金分钟采集失败: %s", e)
    lg.info("黄金分钟采集线程退出")


@asynccontextmanager
async def lifespan(_app):
    global _bg_thread
    # AGPL v3 授权声明：每次服务启动输出一次（命令行/MCP 亦同，见 license_notice）
    try:
        from license_notice import print_license_notice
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
                import detail_fetcher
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
                    try:
                        import news_engine
                        news_engine.ensure_recent_days(days=5, min_count=2000)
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
                try:
                    import tools_api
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
                try:
                    import trade_engine as te
                    import agent_tree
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
                try:
                    import deps
                    deps.macro_geo(24)  # global_markets/geo_risk 预热填充 deps 缓存
                    import macro_data
                    macro_data.get_macro_snapshot()
                    logging.getLogger("universe").info("宏观/地缘预热完成")
                except Exception as e:
                    logging.getLogger("universe").warning("宏观/地缘预热失败: %s", e)
            threading.Thread(target=_web_warmup, name="web-warmup", daemon=True).start()

            def _relationship_warmup():
                try:
                    import relationship
                    relationship.relationship_matrix(24)
                    logging.getLogger("universe").info("关系矩阵预热完成")
                except Exception as e:
                    logging.getLogger("universe").warning("关系矩阵预热失败: %s", e)
            threading.Thread(target=_relationship_warmup, name="relationship-warmup", daemon=True).start()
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
        import trade_engine as _te_wake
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
    try:
        yield
    finally:
        _stop.set()
        if _bg_thread is not None:
            # 后台线程里跑的是全宇宙入库 + 网络抓取，单轮可达数十秒；
            # 5s 等不到就放弃 join，daemon 线程随进程退出即可。
            _bg_thread.join(timeout=30)


app = FastAPI(title="信息栈", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(_HERE, "static")), name="static")
# 静态资源版本号（基于文件内容 md5）：改 app.js/theme.css 后重启即变 URL，强制浏览器拉新。
# 用内容 hash 而非 mtime：PRoot 下 mtime 可能不随写入更新，会导致版本号不变、浏览器继续用缓存旧 CSS。
_STATIC_DIR = os.path.join(_HERE, "static")


def _static_file_ver(rel):
    p = os.path.join(_STATIC_DIR, rel)
    if not os.path.exists(p):
        return 0
    with open(p, "rb") as f:
        return int(hashlib.md5(f.read()).hexdigest()[:10], 16)


STATIC_VER = str(max((_static_file_ver(r) for r in ("js/app.js", "css/theme.css")), default=0))
templates = Jinja2Templates(directory=os.path.join(_HERE, "templates"))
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


def _render(request, name, **ctx):
    """渲染模板；若 ctx 含 page/pages 则自动注入分页窗口供 pager 使用。"""
    ctx.setdefault("request", request)
    if "page" in ctx and "pages" in ctx:
        ctx.setdefault("page_window", _page_window(ctx["page"], ctx["pages"]))
    return templates.TemplateResponse(request, name, ctx)


def _page_window(page, pages, radius=2):
    """返回带省略占位(None)的页码窗口，如 [1,'...',4,5,6,'...',20]。"""
    if pages <= 7 + 2 * radius:
        return list(range(1, pages + 1))
    keep = {1, pages, page}
    keep.update(range(page - radius, page + radius + 1))
    keep = {p for p in keep if 1 <= p <= pages}
    ordered = sorted(keep)
    out = []
    prev = 0
    for p in ordered:
        if prev and p - prev > 1:
            out.append(None)
        out.append(p)
        prev = p
    return out


templates.env.globals["deps_page_window"] = _page_window


def _src_warnings():
    """顶部黄牌：当前不可达的数据源（尽力而为，读库失败返回空）。"""
    try:
        return deps.source_warnings()
    except Exception:
        return []


templates.env.globals["source_warnings"] = _src_warnings


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _chg_cls(v):
    if v is None:
        return "flat"
    return "up" if v > 0 else ("down" if v < 0 else "flat")


def _arrow(v):
    if v is None:
        return ""
    return "▲" if v > 0 else ("▼" if v < 0 else "—")


def chg_html(v, digits=2):
    if v is None:
        return '<span class="flat">—</span>'
    return f'<span class="{_chg_cls(v)}">{_arrow(v)} {v:+.{digits}f}%</span>'


def chg_pill(v, digits=2):
    """卡片里的涨跌胶囊（表格仍用 chg_html 的纯色文字）。"""
    if v is None:
        return '<span class="pill pill--num">—</span>'
    cls = "up" if v > 0 else ("down" if v < 0 else "")
    return f'<span class="pill pill--num pill--{cls}">{_arrow(v)} {v:+.{digits}f}%</span>'


def state_pill(s):
    """技术形态标签：多头/空头着色，其余中性。s 来自库，插入 HTML 前转义。"""
    if not s:
        return '<span class="flat">—</span>'
    s = str(s)
    cls = "up" if "多" in s else ("down" if "空" in s else "")
    return f'<span class="pill pill--{cls}">{html.escape(s)}</span>'


def _mkt_dot_cls(sess):
    """市场状态圆点：开市绿 / 盘前盘后（可交易）黄 / 闭市灰。"""
    if sess.get("is_open"):
        return "is-open"
    return "is-ext" if sess.get("allow") else "is-closed"


def mkt_pill(symbol):
    """列表逐行的市场交易状态简述：圆点 + 短标签。未知市场返回空串（不显示）。
    悬停 title 给出市场 / 交易所本地时间 / 下次开盘（阶段详情）。"""
    try:
        import market_clock as mkt
        s = mkt.get_session(symbol)
    except Exception:
        return ""
    if not s.get("market"):
        return ""
    tip = s["market_label"]
    ln = (s.get("detail") or {}).get("local_now", "")
    if ln:
        tip += " · " + ln
    if s.get("next_open_label"):
        tip += " · 下次开盘 " + s["next_open_label"]
    return ('<span class="mst" title="%s"><i class="mst-dot %s"></i>%s</span>'
            % (html.escape(tip, quote=True), _mkt_dot_cls(s), html.escape(str(s["label"]))))


def mkt_status(symbol):
    """标的详情的阶段详情块：圆点 + 市场 + 状态 + 交易所本地时间 + 下次开盘/延长时段。"""
    try:
        import market_clock as mkt
        s = mkt.get_session(symbol)
    except Exception:
        return ""
    if not s.get("market"):
        return ""
    ln = (s.get("detail") or {}).get("local_now", "")
    # local_now 形如 "2026-12-11 12:35:45 Fri" → 只取 "12:35 Fri"
    p = ln.split()
    local_short = (p[1][:5] + " " + p[2]) if len(p) >= 3 else ln
    extra = ""
    if s.get("next_open_label"):
        extra = "下次开盘 " + s["next_open_label"]
    elif s.get("extended_hours"):
        extra = "延长交易时段"
    return ('<span class="mst mst--full">'
            '<i class="mst-dot %s"></i><b>%s</b>'
            '<span class="mst-label">%s</span>'
            '<span class="mst-meta">交易所时间 %s%s</span></span>'
            % (_mkt_dot_cls(s), html.escape(str(s["market_label"])),
               html.escape(str(s["label"])), html.escape(local_short),
               (' · ' + html.escape(extra)) if extra else ""))


def safe_url(u):
    """URL 白名单：只放行 http/https（外部抓取的 url 可能被注入 javascript: 等），
    其余一律退化为 '#'；放行的也做 HTML 属性转义。"""
    u = str(u or "").strip()
    low = u.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return html.escape(u, quote=True)
    return "#"


def _risk_level(score):
    """地缘风险指数 → 量测条配色档位。"""
    if score is None:
        return "calm"
    return "hot" if score >= 70 else ("warm" if score >= 40 else "calm")


def _last_update(rows):
    """快照里最新的时间戳。updated_at 为主；兼容修复前的旧行（时间在 bars、updated_at 填 0）。"""
    vals = [str(v) for r in rows for v in (r.get("updated_at"), r.get("bars"))
            if v and len(str(v)) >= 10]
    return max(vals) if vals else ""


def assets_text(raw):
    """LLM 落库的影响资产是 JSON 数组字符串，展示时去掉括号和引号。"""
    s = (raw or "").strip()
    if s.startswith("["):
        try:
            items = json.loads(s)
        except ValueError:
            return s
        if isinstance(items, list):
            return " · ".join(str(x).strip() for x in items if str(x).strip())
    return s


def macro_num(v):
    """宏观卡片数值：千分位 + 去掉浮点长尾（45893.123456 → 45,893.12，2.88 → 2.88）。"""
    if v is None:
        return "—"
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v)
    s = format(x, ",.4f") if abs(x) < 1000 else format(x, ",.2f")
    return s.rstrip("0").rstrip(".") if "." in s else s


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


def _risk_tier(score):
    """地缘风险指数分级：(标签, CSS 类)。与 finance_macro 的分级口径一致。"""
    if score is None:
        return ("—", "flat")
    if score >= 70:
        return ("避险情绪极强", "down")
    if score >= 40:
        return ("避险情绪偏强", "down")
    if score >= 15:
        return ("避险情绪温和", "flat")
    return ("地缘环境平稳", "flat")


templates.env.globals["risk_tier"] = _risk_tier


def _macro_ctx(hours=24):
    """汇总宏观/地缘展示所需的派生量（全球指数/港股 + 风险条 + 驱动新闻）。

    大宗商品/汇率已移除：两个板块有独立分页 /commodities 与 /fx。"""
    m = deps.macro_geo(hours=hours)
    risk = m["geo_risk"] or {}
    score = risk.get("score")
    label, cls = _risk_tier(score)
    # 全球指数 + 港股（indices + hk_stocks）
    gm = m.get("global_markets") or {}
    gidx = []
    for sec in ("indices", "hk_stocks"):
        for it in gm.get(sec) or []:
            if it.get("price") is not None:
                gidx.append({
                    "name": it.get("name", ""),
                    "price": it.get("price"),
                    "chg": it.get("change_pct"),
                    "sub": "来源：" + (it.get("source") or "—"),
                })
    return {
        "gidx": gidx,
        "gidx_available": any(x["price"] is not None for x in gidx),
        "risk": risk,
        "risk_score": score,
        "risk_hits": risk.get("hits", 0),
        "risk_detail": risk.get("hits_detail") or [],
        "risk_label": label,
        "risk_cls": cls,
        "hours": hours,
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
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


@app.get("/stocks", response_class=HTMLResponse)
def stocks_page(request: Request):
    return _render(request, "pages/stocks.html", title="股票 / ETF 行情", active="stocks",
                   markets=["全部", "A股", "美股", "港股", "日股", "欧股", "美洲", "亚太"],
                   sort_opts=["涨跌幅", "名称", "最新价", "RSI(14)", "20日偏离度"],
                   tech_opts=["全部", "MACD多头", "MACD空头", "RSI超买(>70)", "RSI超卖(<30)", "均线多头", "均线空头"])


@app.get("/partials/global-indices", response_class=HTMLResponse)
def global_indices(request: Request):
    """stocks 页：全球指数卡片（恒生/日经/富时/DAX/CAC40/道指/标普/纳指100）。"""
    try:
        gm = (deps.macro_geo(24) or {}).get("global_markets") or {}
    except Exception:
        gm = {}
    gidx = []
    for it in gm.get("indices") or []:
        if it.get("price") is not None:
            gidx.append({"name": it.get("name", ""), "price": it.get("price"),
                         "chg": it.get("change_pct"), "sub": "来源：" + (it.get("source") or "—")})
    return _render(request, "partials/global_indices.html",
                   gidx=gidx, available=bool(gidx))


@app.get("/partials/stocks-table", response_class=HTMLResponse)
def stocks_table(request: Request,
                 market: str = Query("全部"),
                 sort: str = Query("涨跌幅"),
                 tech: str = Query("全部"),
                 kw: str = Query(""),
                 page: int = Query(1)):
    # dict(r) 复制一行：snapshot 有 TTL 缓存，直接原地改会污染下一个请求看到的缓存行
    all_rows = [dict(r) for r in deps.stock_snapshot()]
    for r in all_rows:
        ma20 = r.get("ma20")
        r["ma_dev20"] = ((r["price"] - ma20) / ma20 * 100) if ma20 else None
        r["chg_pct"] = r.get("change_pct")  # 统一字段名
    if market == "A股":
        rows = [r for r in all_rows if r["market"] == "A股"]
    elif market == "美股":
        rows = [r for r in all_rows if r["market"] == "美股"]
    elif market in ("港股", "日股", "欧股", "美洲", "亚太"):
        rows = [r for r in all_rows if r["market"] == market]
    else:
        rows = all_rows

    if tech == "MACD多头":
        rows = [r for r in rows if r.get("macd_state") == "多头"]
    elif tech == "MACD空头":
        rows = [r for r in rows if r.get("macd_state") == "空头"]
    elif tech == "RSI超买(>70)":
        rows = [r for r in rows if (r.get("rsi") or 0) > 70]
    elif tech == "RSI超卖(<30)":
        rows = [r for r in rows if (r.get("rsi") or 100) < 30]
    elif tech == "均线多头":
        rows = [r for r in rows if r.get("ma_state") == "多头"]
    elif tech == "均线空头":
        rows = [r for r in rows if r.get("ma_state") == "空头"]

    if kw:
        kl = kw.strip().lower()
        rows = [r for r in rows if kl in str(r.get("name", "")).lower()
                or kl in str(r.get("symbol", "")).lower()]

    sort_field = {"涨跌幅": "chg_pct", "名称": "name", "最新价": "price",
                  "RSI(14)": "rsi", "20日偏离度": "ma_dev20"}.get(sort, "chg_pct")
    rows = sorted(rows, key=lambda r: (r.get(sort_field) if r.get(sort_field) is not None else -1e18),
                  reverse=True)
    page_rows, pages, page, total = deps.paginate(rows, page)
    return _render(request, "partials/stocks_table.html", title="股票",
                   rows=page_rows, page=page, pages=pages, total=total,
                   market=market, sort=sort, tech=tech,
                   sort_opts=["涨跌幅", "名称", "最新价", "RSI(14)", "20日偏离度"],
                   tech_opts=["全部", "MACD多头", "MACD空头", "RSI超买(>70)", "RSI超卖(<30)", "均线多头", "均线空头"],
                   last=_last_update(all_rows))


@app.get("/funds", response_class=HTMLResponse)
def funds_page(request: Request):
    return _render(request, "pages/funds.html", title="基金行情", active="funds",
                   ftypes=["全部", "ETF（场内）", "场外基金"],
                   sort_opts=["涨跌幅", "名称", "最新价/净值", "盘中估算"])


@app.get("/partials/funds-table", response_class=HTMLResponse)
def funds_table(request: Request,
                ftype: str = Query("全部"),
                sort: str = Query("涨跌幅"),
                kw: str = Query(""),
                page: int = Query(1)):
    rows = [dict(r) for r in deps.fund_snapshot()]  # 同 stocks_table：避免污染缓存行
    for r in rows:
        r["chg_pct"] = r.get("change_pct")
    if ftype == "ETF（场内）":
        rows = [r for r in rows if r.get("type") == "etf"]
    elif ftype == "场外基金":
        rows = [r for r in rows if r.get("type") == "offsite"]

    if kw:
        kl = kw.strip().lower()
        rows = [r for r in rows if kl in str(r.get("name", "")).lower()
                or kl in str(r.get("code", "")).lower()]
    sort_field = {"涨跌幅": "chg_pct", "名称": "name", "最新价/净值": "price",
                  "盘中估算": "est_change_pct"}.get(sort, "chg_pct")
    rows = sorted(rows, key=lambda r: (r.get(sort_field) if r.get(sort_field) is not None else -1e18),
                  reverse=True)
    page_rows, pages, page, total = deps.paginate(rows, page)
    return _render(request, "partials/funds_table.html", title="基金",
                   rows=page_rows, page=page, pages=pages, total=total,
                   ftype=ftype, sort=sort,
                   sort_opts=["涨跌幅", "名称", "最新价/净值", "盘中估算"])


@app.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request):
    snap = deps.market_snapshot()
    names = [m["name"] for m in snap if m.get("history")]
    selected = request.query_params.getlist("sel") or names[:2]
    return _render(request, "pages/trends.html", title="金价走势", active="trends",
                   names=names, selected=selected)


@app.get("/partials/trends-chart", response_class=HTMLResponse)
def trends_chart(request: Request):
    gran = request.query_params.get("gran") or "daily"
    if gran in ("min1", "min5", "min60"):  # 分时只对黄金可用，忽略标的勾选
        klt = {"min1": 1, "min5": 5, "min60": 60}[gran]
        pts = deps.gold_intraday(klt) or []
        label = {"min1": "黄金 · 当日分时", "min5": "黄金 · 近5日分时",
                 "min60": "黄金 · 近1月小时线"}[gran]
        chart_json = (chart.dated_chart([(label, [p[0] for p in pts],
                                          [p[1] for p in pts])]) if pts else None)
        import market_data  # noqa: E402  惰性导入，避免拖慢 app 启动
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


@app.get("/events", response_class=HTMLResponse)
def events_page(request: Request):
    return _render(request, "pages/events.html", title="高影响事件", active="events",
                   dirs=["全部", "bull", "bear", "中性"],
                   horizons=deps.HORIZON_FILTERS)


@app.get("/commodities", response_class=HTMLResponse)
def commodities_page(request: Request):
    import tools_api
    raw = json.loads(tools_api.get_commodities())
    items = []
    for k, v in raw.items():
        hist = tools_api.get_commodities_history(k, 21)
        def _pct(n):
            if n <= 0 or len(hist) < n + 1:
                return None
            base = hist[-(n + 1)][1]
            return round((hist[-1][1] - base) / base * 100, 2) if base else None
        v["chg5"] = _pct(5)
        v["chg20"] = _pct(20)
        items.append(v)
    names = [it["name"] for it in items]
    selected = request.query_params.getlist("sel") or [it["key"] for it in items[:3]]
    geo = deps.geo_risk(24)
    liq = json.loads(tools_api.get_global_liquidity())
    dxy = next((it for it in liq.get("items", []) if it.get("symbol") == "DX-Y.NYB"), None)
    return _render(request, "pages/commodities.html", title="大宗商品联动",
                   active="commodities", items=items, names=names, selected=selected,
                   geo=geo, dxy=dxy)


@app.get("/partials/commodities-chart", response_class=HTMLResponse)
def commodities_chart(request: Request):
    import tools_api
    dated = deps.dated_history()  # [{name, dates, closes, source}]
    gold = next((m for m in dated if m["name"] == "黄金" and m["closes"]), None)
    selected = request.query_params.getlist("sel")
    series = []
    for code in selected:
        if code in tools_api._COMMODITY_SINA:
            meta = tools_api._COMMODITY_SINA[code]
            hist = tools_api.get_commodities_history(code, 365)
            if hist:
                series.append((meta["name"], [d for d, _ in hist], [c for _, c in hist]))
    if gold:
        series.append((gold["name"], gold["dates"], gold["closes"]))
    return _render(request, "partials/commodities_chart.html", title="大宗商品联动",
                   chart_json=chart.dated_chart(series, dual_days=31))


@app.get("/partials/events-list", response_class=HTMLResponse)
def events_list(request: Request,
                direction: str = Query("全部"),
                min_mag: int = Query(5),
                kw: str = Query(""),
                horizon: str = Query("全部"),
                relevance: int = Query(0),
                sort: str = Query("最新"),
                page: int = Query(1)):
    rows = deps.load_events_full(500)
    kw = kw.strip()

    def _dir_of(r):
        """方向字段可能同时含 bull/bear（LLM 偶尔给混合结论），按利多优先归类，保证统计自洽。"""
        d = (r[2] or "").lower()
        return "bull" if "bull" in d else ("bear" if "bear" in d else "neutral")

    if direction in ("bull", "bear", "中性"):
        want = "neutral" if direction == "中性" else direction
        rows = [r for r in rows if _dir_of(r) == want]
    rows = [r for r in rows if (r[3] or 0) >= min_mag]
    # D：影响区间 / 相关性筛选（老事件新列为 NULL，仅匹配「全部」/低阈值）
    if horizon not in ("全部", ""):
        rows = [r for r in rows if r[6] == horizon]
    if relevance and relevance > 0:
        rows = [r for r in rows if (r[8] or 0) >= relevance]
    if kw:
        rows = [r for r in rows if kw.lower() in str(r[0]).lower() or kw.lower() in str(r[1]).lower()]
    # D：排序（最新=默认 id 倒序）
    if sort == "影响度高→低":
        rows = sorted(rows, key=lambda r: (r[3] or 0), reverse=True)
    elif sort == "相关性高→低":
        rows = sorted(rows, key=lambda r: (r[8] if r[8] is not None else -1), reverse=True)
    elif sort == "区间短→长":
        rows = sorted(rows, key=lambda r: (r[7] if r[7] is not None else 999))
    elif sort == "可信度高→低":
        rows = sorted(rows, key=lambda r: (r[9] if r[9] is not None else -1), reverse=True)
    # 方向/影响度统计（基于筛选后全量，与 Streamlit 版一致）
    nbull = sum(1 for r in rows if _dir_of(r) == "bull")
    nbear = sum(1 for r in rows if _dir_of(r) == "bear")
    nneutral = len(rows) - nbull - nbear
    mags = [r[3] for r in rows if r[3] is not None]
    avg_mag = sum(mags) / len(mags) if mags else 0.0
    page_rows, pages, page, total = deps.paginate(rows, page, page_size=20)
    return _render(request, "partials/events_list.html", title="高影响事件",
                   rows=page_rows, page=page, pages=pages, total=total,
                   direction=direction, min_mag=min_mag, kw=kw,
                   horizon=horizon, relevance=relevance, sort=sort,
                   nbull=nbull, nbear=nbear, nneutral=nneutral, avg_mag=avg_mag)


@app.get("/news", response_class=HTMLResponse)
def news_page(request: Request):
    sources = ["全部"] + sorted({r[2] for r in deps.load_news(3000)})
    return _render(request, "pages/news.html", title="财经新闻", active="news",
                   sources=sources)


@app.get("/partials/news-table", response_class=HTMLResponse)
def news_table(request: Request,
               kw: str = Query(""),
               source: str = Query("全部"),
               sort: str = Query("最新"),
               hours: int = Query(24),
               page: int = Query(1)):
    kw = kw.strip()
    if kw:
        # 搜索语义是「全量历史里找」，不受时间窗口限制
        matched = {r[0] for r in deps.news_search(kw, limit=3000) if r[0]}  # 按标题匹配
        rows = [r for r in deps.load_news(3000) if r[0] in matched]
        hours = 0
    else:
        # 默认近 24 小时；hours=0 表示全部
        rows = deps.load_news(3000, hours=hours or None)
    sources = ["全部"] + sorted({r[2] for r in rows})
    if source != "全部":
        rows = [r for r in rows if r[2] == source]
    if sort == "情绪高→低":
        rows = sorted(rows, key=lambda r: (r[4] if r[4] is not None else -999), reverse=True)
    elif sort == "情绪低→高":
        rows = sorted(rows, key=lambda r: (r[4] if r[4] is not None else 999))
    page_rows, pages, page, total = deps.paginate(rows, page)
    return _render(request, "partials/news_table.html", title="新闻",
                   rows=page_rows, page=page, pages=pages, total=total,
                   kw=kw, source=source, sort=sort, sources=sources, hours=hours)


@app.get("/policies", response_class=HTMLResponse)
def policies_page(request: Request):
    all_rows = deps.load_policies()
    sources = ["全部"] + deps.policy_sources(all_rows)
    return _render(request, "pages/policies.html", title="宏观政策", active="policies",
                   sources=sources)


@app.get("/ai-models", response_class=HTMLResponse)
def ai_models_page(request: Request):
    """AI 前沿模型榜：OpenCompass CompassBench（模型 + 能力评分）。"""
    d = deps.ai_models()
    return _render(request, "pages/ai-models.html", title="AI 前沿模型榜",
                   active="ai-models", data=d)


@app.get("/ai-tech", response_class=HTMLResponse)
def ai_tech_page(request: Request):
    """科技前沿：arxiv 最新 AI 论文 + GitHub 热门 AI 仓库（非股市+新闻）。"""
    d = deps.tech_frontier()
    return _render(request, "pages/ai-tech.html", title="科技前沿", active="ai-tech", data=d)


@app.get("/macro-calendar", response_class=HTMLResponse)
def macro_calendar_page(request: Request):
    """宏观数据日历：ForexFactory 本周（未来 7 天高影响事件 + 前值/预期）。"""
    cal = deps.macro_calendar(days=7, impact="high")
    return _render(request, "pages/macro-calendar.html", title="宏观数据日历",
                   active="macro-calendar", cal=cal)


@app.get("/partials/policies-table", response_class=HTMLResponse)
def policies_table(request: Request,
                   kw: str = Query(""),
                   source: str = Query("全部"),
                   region: str = Query("全部"),
                   page: int = Query(1)):
    kw = kw.strip()
    rows = deps.load_policies()
    sources = ["全部"] + deps.policy_sources(rows)
    if kw:
        k = kw.lower()
        rows = [r for r in rows
                if k in (r.get("title") or "").lower()
                or k in (r.get("content") or "").lower()]
    if source != "全部":
        rows = [r for r in rows if r.get("source") == source]
    if region not in ("全部", "国内", "海外"):
        # region 为具体地区码（CN/US/EU/UK/JP/KR/HK/ME/OT），细分筛选
        code = region.strip().upper()
        rows = [r for r in rows
                if str(r.get("region") or "").strip().upper() == code]
    elif region == "国内":
        # fetch_policies 写入的是 CN/US/EU/JP/... 码；upper() 兼容历史小写残留
        rows = [r for r in rows if str(r.get("region") or "").strip().upper() == "CN"]
    elif region == "海外":
        rows = [r for r in rows if str(r.get("region") or "").strip().upper() != "CN"]
    page_rows, pages, page, total = deps.paginate(rows, page)
    return _render(request, "partials/policies_table.html", title="宏观政策",
                   rows=page_rows, page=page, pages=pages, total=total,
                   kw=kw, source=source, region=region, sources=sources)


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


@app.get("/partials/employment", response_class=HTMLResponse)
def employment_panel(request: Request, country: str = Query("us")):
    """就业面板（htmx 国家切换 + 页面加载时首次请求）。"""
    import macro_data  # noqa: E402
    try:
        entries = macro_data.get_employment_snapshot(country)
    except Exception as e:
        logging.getLogger("web").warning("就业面板失败: %s", e)
        entries = []
    return _render(request, "partials/employment_panel.html",
                   title="宏观 · 地缘政治", entries=entries,
                   country=country.lower())


@app.get("/macro-geo", response_class=HTMLResponse)
def macro_geo_page(request: Request):
    """宏观仪表盘（macro_data 结构化序列，服务端渲染，随页面加载刷新）。"""
    try:
        import macro_data  # noqa: E402
        macro = macro_data.get_macro_snapshot()
    except Exception as e:
        logging.getLogger("web").warning("宏观快照失败: %s", e)
        macro = {"series": {}, "real_rate": {"real_rate": None},
                 "calendar_next": {"events": []}, "updated_at": None}
    return _render(request, "pages/macro_geo.html", title="宏观 · 地缘政治",
                   active="macro-geo", macro=macro)


@app.get("/partials/macro-geo-refresh", response_class=HTMLResponse)
def macro_geo_refresh(request: Request, hours: int = Query(24)):
    """宏观/地缘主块（htmx 每 60s 刷新 + 手动刷新按钮的目标）。"""
    return _render(request, "partials/macro_geo_refresh.html",
                   title="宏观 · 地缘政治", m=_macro_ctx(hours), hours=hours)


@app.get("/fx", response_class=HTMLResponse)
def fx_page(request: Request):
    """汇率大板块：任意币种实时行情 + 自选币种对的历史汇率图表。"""
    import deps
    return _render(request, "pages/fx.html", title="汇率", active="fx",
                    currencies=deps.fx_currency_list(),
                    default_base="USD", default_quote="CNY")


@app.get("/partials/fx-chart", response_class=HTMLResponse)
def fx_chart(request: Request, base: str = "USD", quote: str = "CNY", days: int = 0):
    """自选币种对历史汇率图表（切换 base/quote/range 后局部替换并重绘同一图表）。

    days=0 表示全部可用历史；上限 FX_MAX_DAYS（东财日频 K 线追溯硬上限）。"""
    import deps
    d = deps.fx_pair_chart(base, quote, days)
    return _render(request, "partials/fx_chart.html", title="汇率",
                   spec=d["spec"], max_days=d["max_days"],
                   currencies=d["currencies"])


@app.get("/partials/fx-refresh", response_class=HTMLResponse)
def fx_refresh(request: Request):
    """汇率主块（htmx 每 30s 刷新 + 手动刷新按钮的目标）。"""
    import deps
    data = deps.forex()
    pairs = data.get("pairs") or []
    fx = []
    for it in pairs:
        if it.get("rate") is not None:
            fx.append({
                "name": it.get("name", ""),
                "price": it.get("rate"),
                "chg": it.get("change_pct"),
                "sub": str(it.get("impact_note") or ""),
            })
    return _render(request, "partials/fx_refresh.html", title="汇率",
                   m={"fx": fx,
                      "fx_available": any(x["price"] is not None for x in fx),
                      "fx_impact": data.get("impact_note") or ""})


@app.get("/perf", response_class=HTMLResponse)
def perf_page(request: Request):
    """服务端性能监控：抓取速度 / DB写入速度 / 系统资源 / 守护进程（独立页面）。"""
    return _render(request, "pages/perf.html", title="性能监控", active="perf")


@app.get("/partials/perf-refresh", response_class=HTMLResponse)
def perf_refresh(request: Request):
    """性能主块（htmx 每 5s 刷新）。纯本地采集，不干扰被监控进程。"""
    import performance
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
    import alerts
    import source_health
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
    import apiconfig
    try:
        with open(apiconfig.CONFIG_PATH, encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "content": content}


@app.post("/api/apiconfig")
async def api_apiconfig_save(request: Request):
    """保存 api.yml：YAML 校验通过才写回；写回后清缓存，各进程按 mtime 热加载生效。"""
    import apiconfig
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
    # 用户查看某标的详情 → 若该标的日K未抓完，立刻提到全量抓取队列队首（加载排前）
    if kind == "stock" and code:
        try:
            import detail_fetcher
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
    import relationship
    ctx = relationship.relationship_matrix(hours)
    # CME FedWatch（合并到 Tab3，2026-12-10）：数据卡 + 内嵌 MC 推演（复用 _fedwatch_mc）
    try:
        import tools_api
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


@app.get("/api/relationship_matrix")
def api_relationship_matrix(hours: int = Query(24)):
    """关系矩阵 JSON：传导链网络图 + 规则 A/B/C + 流动性状态。确定性，非 LLM。"""
    import relationship
    return relationship.relationship_matrix(hours)


@app.post("/api/watchlist")
async def api_watchlist(request: Request):
    """加入/移除动态监控标的（watchlist）。

    body: {action: "add"|"remove", symbol, kind?, name?}。
    add 时 kind/name 缺省由 search_asset 解析；返回 {ok, ...}。
    """
    import relationship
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
    import activity
    return {"active": activity.snapshot()}


@app.get("/api/alerts")
def api_alerts():
    """服务端异常告警（数据源限流 / IP 封禁 / 抓取失败）：未确认列表，前端弹 toast。"""
    import alerts
    return {"alerts": alerts.get_alerts(limit=20)}


@app.post("/api/alerts/ack")
async def api_alerts_ack(request: Request):
    """确认告警：body {ids:[...]} 或空则确认全部，确认后不再弹。"""
    import alerts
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


# ---- 宏观周期研究室（/macro-cycle）：长周期共振 + 历史节点 + 300 DPI 大图 ----
# /static 只挂 static/，data/ 下的大图前端不可达：补挂 /data-img 使图片 HTTP 可达
app.mount("/data-img", StaticFiles(directory=os.path.join(os.path.dirname(_ROOT), "data")), name="data-img")

_MC_CACHE = {"ts": 0.0, "ctx": None}


def _render_cycle_chart(curves):
    """生成 300 DPI 大图，返回 HTTP 可访问路径（/data-img/...）；失败返回空串。"""
    try:
        import cycle_calc
        import monte_carlo
        us = (curves or {}).get("us") or {}
        if us.get("status") != "ok":
            return ""
        p = monte_carlo.render_macro_cycle_chart(us, nodes=cycle_calc.NODE_LIBRARY)
        if p and os.path.basename(p):
            return "/data-img/" + os.path.basename(p)
    except Exception as e:
        logging.getLogger("cycle").warning("周期大图生成失败: %s", e)
    return ""


def _macro_cycle_ctx():
    """周期页数据（缓存 5 分钟）：相位快照 + 曲线 + 大图路径。"""
    import time
    import tools_api
    import cycle_calc
    now = time.time()
    if _MC_CACHE["ctx"] and now - _MC_CACHE["ts"] < 300:
        return _MC_CACHE["ctx"]
    ctx = {}
    try:
        ctx["snapshot"] = json.loads(tools_api.quant_cycle_phase())
    except Exception as e:
        ctx["snapshot"] = {"status": "blocked", "reason": str(e)}
    try:
        ctx["curves"] = json.loads(
            tools_api.get_cycle_curves(economies=list(tools_api.CYCLE_ECON_SOURCES)))
    except Exception as e:
        ctx["curves"] = {"status": "blocked", "reason": str(e)}
    ctx["chart_src"] = _render_cycle_chart(ctx.get("curves"))
    ctx["nodes"] = cycle_calc.NODE_LIBRARY
    ctx["generated_at"] = time.strftime("%Y-%m-%d %H:%M")
    _MC_CACHE["ts"] = now
    _MC_CACHE["ctx"] = ctx
    return ctx


@app.get("/macro-cycle", response_class=HTMLResponse)
def macro_cycle_page(request: Request):
    """宏观周期研究室：康波/基钦/朱格拉/库兹涅茨/达利欧/普林格长周期共振 + 历史节点。"""
    return _render(request, "pages/macro_cycle.html", title="宏观周期",
                   active="macro-cycle", **_macro_cycle_ctx())


def _parse_deadline(s):
    """datetime-local('YYYY-MM-DDTHH:MM') → trade_engine deadline('YYYY-MM-DD HH:MM:SS')；空→None。"""
    s = (s or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _ensure_unlimited_account():
    """无限轨是常驻沙盒（无本金、无强平），不设「激活」概念：无活跃账户时自动建户。
    供面板上下文与买卖/平仓/推演路由共用，保证无限轨永远有可用账户。"""
    import trade_engine as te
    acc = te.get_active_account("unlimited")
    if acc:
        return acc
    te.start_round("unlimited")
    return te.get_active_account("unlimited")


def _sim_trade_ctx(tab="high_pressure", pos_id=None):
    """模拟交易页上下文：按当前 tab（unlimited/high_pressure）取活跃账户 + 持仓 + 决策链 + 历局。

    双轨共用一个活跃账户（get_active_account）；tab 只决定渲染哪一轨的控制面板。
    pos_id 给定时附上该持仓的买入明细（position_trades）供「买入详情」面板。
    数据全部来自 trade_engine（确定性核算）；无活跃局时诚实显示空态。
    """
    import trade_engine as te
    import market_clock as mkt
    if tab not in ("unlimited", "high_pressure"):
        tab = "high_pressure"
    ctx = {"tab": tab,
           "stop_loss_ratio": te.STOP_LOSS_RATIO,
           "profit_target_ratio": te.PROFIT_TARGET_RATIO,
           "error": None, "pos_detail": None}
    # 各市场当前开闭市状态（每个市场取一个代表标的；面板状态条 + 决策参考）
    try:
        ctx["market_status"] = mkt.market_status(
            ["sh600519", "AAPL", "GC=F", "XAUUSD=X", "USDCNY=X"])
    except Exception as e:
        logging.getLogger("sim_trade").warning("market_status 失败: %s", e)
        ctx["market_status"] = []
    acc = te.get_active_account(tab)
    if not acc:
        if tab == "unlimited":
            acc = _ensure_unlimited_account()  # 无限轨常驻：无账户自动建
        if not acc:
            ctx.update(has_account=False, account=None, positions=[], events=[], runs=[])
            return ctx
    aid = acc["id"]
    summary = te.account_summary(aid)
    detail = te.position_detail(aid)
    ctx.update(has_account=True, account=summary,
               positions=detail.get("positions", []),
               events=te.recent_events(aid), runs=te.recent_runs(limit=10))
    if pos_id:
        pd = te.position_trades(aid, pos_id)
        if pd.get("status") == "ok":
            ctx["pos_detail"] = pd
    return ctx


def _render_sim_panel(request, tab, **extra):
    """渲染当前 tab 的实况面板（htmx 局部刷新目标）。"""
    ctx = _sim_trade_ctx(tab)
    ctx.update(extra)
    return _render(request, "partials/sim_trade_live.html", **ctx)


def _sim_block_msg(r):
    """把 trade_engine 的 blocked 结果转成友好错误文案；闭市时给出市场/时段/下次开盘。"""
    reason = r.get("reason", "")
    d = r.get("detail") or {}
    if reason == "market_closed":
        nxt = d.get("next_open") or ""
        return "市场闭市 · %s%s" % (d.get("label") or d.get("session") or "",
                                 ("，%s" % nxt) if nxt else "")
    m = {"no_quote": "取不到当前价格（数据源不可用或该标的不支持）",
         "no_atr": "风控价补全失败：取不到该标的历史波动率（数据源限流），请显式填写止损/止盈价",
         "invalid_sl_tp": "止损/止盈价非法",
         "insufficient_margin": "现金/保证金不足",
         "account_not_found": "无活跃账户",
         "market_not_supported": "该市场暂不支持"}
    return m.get(reason, reason)


def _trade_journal_ctx():
    """AI 交易日记页上下文：最近经验图谱 + ECharts Graph 数据（节点/边）+ 列表。"""
    import json as _json
    import trade_engine as te
    res = te.list_experience_graphs(limit=50)
    graphs = res.get("graphs") or []
    nodes_map, links, seen = {}, [], set()
    hard_flags = []
    for g in graphs:
        try:
            d = _json.loads(g.get("graph_json") or "{}")
        except Exception:
            continue
        trig = d.get("trigger_event") or g.get("event_title") or "图谱"
        chain = d.get("transmission_chain") or []
        nodes_map.setdefault(trig, {"name": trig, "category": 0, "symbolSize": 22})
        for c in chain:
            n, r, t = c.get("node"), c.get("relation"), c.get("target")
            if not (n and t):
                continue
            nodes_map.setdefault(n, {"name": n, "category": 1, "symbolSize": 16})
            nodes_map.setdefault(t, {"name": t, "category": 2, "symbolSize": 16})
            key = (n, t, r)
            if key not in seen:
                seen.add(key)
                links.append({"source": n, "target": t, "value": r})
        hard_flags.append({
            "id": g["id"], "title": g["event_title"], "created_at": g["created_at"],
            "trigger": trig, "lesson": d.get("core_lesson") or "",
            "is_hard_rule": bool(d.get("is_hard_rule")),
            "chain": ["%s（%s）%s" % (c.get("node"), c.get("relation"), c.get("target"))
                      for c in chain if c.get("node") and c.get("target")],
        })
    graph_spec = {"height": None, "nodes": list(nodes_map.values()),
                  "links": links, "categories": 3}
    return {"graphs": hard_flags, "graph_count": len(hard_flags),
            "graph_spec": _json.dumps(graph_spec, ensure_ascii=False)}


@app.get("/sim-trade", response_class=HTMLResponse)
def sim_trade_page(request: Request, tab: str = Query("high_pressure")):
    """双轨制模拟交易推演页（tab 切换：无限资金轨 / 高压生存轨）。模拟盘，不构成投资建议。"""
    return _render(request, "pages/sim_trade.html", title="高压生存与推演",
                   active="sim-trade", **_sim_trade_ctx(tab))


@app.get("/partials/sim-trade-live", response_class=HTMLResponse)
def sim_trade_live(request: Request, tab: str = Query("high_pressure")):
    """当前 tab 的实况面板（htmx 轮询 / tab 切换共用）。"""
    return _render(request, "partials/sim_trade_live.html", **_sim_trade_ctx(tab))


@app.get("/trade-journal", response_class=HTMLResponse)
def trade_journal_page(request: Request):
    """AI 交易日记页：经验微图可视化（ECharts Graph）+ 最近复盘列表。模拟盘复盘，不构成投资建议。"""
    return _render(request, "pages/trade_journal.html", title="AI 交易日记",
                   active="trade-journal", **_trade_journal_ctx())


@app.get("/partials/trade-journal-graph", response_class=HTMLResponse)
def trade_journal_graph(request: Request):
    """AI 交易日记图表面板（htmx 轮询）。"""
    return _render(request, "partials/trade_journal_graph.html", **_trade_journal_ctx())


@app.post("/api/sim-trade/step", response_class=HTMLResponse)
async def sim_trade_step(request: Request, instruction: str = Form(""),
                         mode: str = Form("high_pressure"),
                         tab: str = Form("high_pressure")):
    """手动跑一步模拟交易决策（ChiefAgent 唯一决策者）。返回当前 tab 实况面板。"""
    try:
        from agent_tree import ChiefAgent
        ChiefAgent().run_sim_round(
            instruction.strip() or "综合研判当前市场，给出本步模拟交易决策。", mode=mode)
    except Exception as e:
        logging.getLogger("sim_trade").error("手动推演失败: %s", e)
        return _render_sim_panel(request, tab, error="决策失败：%s" % e)
    return _render_sim_panel(request, tab)


@app.post("/api/sim-trade/start", response_class=HTMLResponse)
async def sim_trade_start(request: Request, mode: str = Form("high_pressure"),
                          capital: float = Form(100000.0),
                          profit_target_pct: float = Form(20.0),
                          deadline: str = Form(""),
                          tab: str = Form("high_pressure")):
    """高压生存轨：手动创建一局（初始资金 / 目标盈利% / 日期限制）；结束当前局后开新局。"""
    import trade_engine as te
    ptr = profit_target_pct / 100.0
    if ptr <= 0:
        return _render_sim_panel(request, tab, error="目标盈利必须为正。")
    dl = _parse_deadline(deadline)
    acc = te.get_active_account("high_pressure")
    if acc:
        te.end_round(acc["id"], "manual", "round_restarted")  # 只结束当前高压局，不影响无限轨
    r = te.start_round(mode, initial_capital=capital,
                       profit_target_ratio=ptr, deadline=dl)
    if r.get("status") != "ok":
        return _render_sim_panel(request, tab, error="开局失败：%s" % r.get("reason", ""))
    return _render_sim_panel(request, tab)


@app.post("/api/sim-trade/buy", response_class=HTMLResponse)
async def sim_trade_buy(request: Request, symbol: str = Form(...), qty: float = Form(...),
                        side: str = Form("buy"), leverage: Optional[float] = Form(None),
                        tab: str = Form("unlimited")):
    """买入（双轨通用）：指定标的与数量；同标的同方向重复买入自动加仓合并（加权均价）。

    按当前 tab 取对应轨的活跃账户（双轨独立、可同时进行）。无限轨无活跃账户时自动建
    （现货式，杠杆 1）；高压轨需先开局（杠杆锁定、受现金约束）。杠杆由 trade_engine 按模式决定。
    """
    import trade_engine as te
    sym = symbol.strip().upper()
    if not sym or qty <= 0:
        return _render_sim_panel(request, tab, error="请填写标的与正数量。")
    acc = te.get_active_account(tab)
    if not acc:
        if tab != "unlimited":
            return _render_sim_panel(request, tab, error="高压生存轨暂无活跃局，请先开局。")
        te.start_round("unlimited")
        acc = te.get_active_account("unlimited")
    r = te.open_position(acc["id"], sym, "buy", float(qty))
    if r.get("status") != "ok":
        return _render_sim_panel(request, tab, error="买入失败：%s" % _sim_block_msg(r))
    return _render_sim_panel(request, tab)


@app.post("/api/sim-trade/buy-json")
async def sim_trade_buy_json(body: dict):
    """模拟盘买入（JSON）：供股票/商品/详情页「买入」按钮调用。

    body：symbol/qty 必填，side（默认 buy）/leverage/tab/sl_price/tp_price 可选。
    sl_price/tp_price 留空则按 ATR 默认风控价（T60 补全）；仍缺边且无显式价时
    open_position 返回 no_atr（fail-closed）。周末休市 → blocked market_closed。
    """
    import trade_engine as te
    sym = str(body.get("symbol") or "").strip().upper()
    try:
        qty = float(body.get("qty") or 0)
    except (TypeError, ValueError):
        qty = 0.0
    tab = body.get("tab") or "unlimited"
    if not sym or qty <= 0:
        return {"status": "blocked", "error": "请填写标的与正数量。"}

    def _num(v):
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    acc = te.get_active_account(tab)
    if not acc:
        if tab != "unlimited":
            return {"status": "blocked", "error": "高压生存轨暂无活跃局，请先开局。"}
        te.start_round("unlimited")
        acc = te.get_active_account("unlimited")
    r = te.open_position(acc["id"], sym, "buy", qty,
                         leverage=_num(body.get("leverage")),
                         sl_price=_num(body.get("sl_price")),
                         tp_price=_num(body.get("tp_price")))
    if r.get("status") != "ok":
        return {"status": r.get("status", "blocked"), "error": _sim_block_msg(r)}
    p = r.get("position") or {}
    return {"status": "ok",
            "message": "已买入（模拟盘）：%s ×%.4f" % (sym, qty),
            "position": {"id": p.get("id"), "symbol": p.get("symbol"),
                         "entry_price": p.get("entry_price"),
                         "sl_price": p.get("sl_price"), "tp_price": p.get("tp_price")}}


@app.post("/api/sim-trade/sell", response_class=HTMLResponse)
async def sim_trade_sell(request: Request, position_id: int = Form(...),
                         qty: Optional[float] = Form(None), tab: str = Form("unlimited")):
    """卖出：按持仓卖出。qty 留空=全仓卖出；填数量=部分卖出（按均价计已实现盈亏）。"""
    import trade_engine as te
    acc = te.get_active_account(tab) or (_ensure_unlimited_account() if tab == "unlimited" else None)
    if not acc:
        return _render_sim_panel(request, tab, error="暂无活跃局。")
    sell_qty = float(qty) if qty not in (None, "") else None
    r = te.close_position(acc["id"], position_id=position_id, qty=sell_qty)
    if r.get("status") not in ("ok", "partial"):
        return _render_sim_panel(request, tab, error="卖出失败：%s" % _sim_block_msg(r))
    return _render_sim_panel(request, tab)


@app.post("/api/sim-trade/early-close", response_class=HTMLResponse)
async def sim_trade_early_close(request: Request, tab: str = Form("high_pressure")):
    """提前结束清空虚拟账户：强平全部持仓 + 结束本局（双轨均可用）。"""
    import trade_engine as te
    acc = te.get_active_account(tab)
    if not acc:
        return _render_sim_panel(request, tab, error="暂无活跃局。")
    r = te.early_close_round(acc["id"])
    if r.get("status") != "ok":
        return _render_sim_panel(request, tab, error="提前结束失败：%s" % r.get("reason", ""))
    return _render_sim_panel(request, tab)


@app.get("/partials/sim-trade-position/{position_id}", response_class=HTMLResponse)
def sim_trade_position(request: Request, position_id: int, tab: str = Query("unlimited")):
    """单个持仓的买入详情局部面板：历史买入（时间/数量/价/花费）+ 累计投入 + 加仓/卖出。"""
    ctx = _sim_trade_ctx(tab, pos_id=position_id)
    ctx.update(tab=tab)
    return _render(request, "partials/sim_trade_position.html", **ctx)


@app.post("/api/sim-trade/close", response_class=HTMLResponse)
async def sim_trade_close(request: Request, position_id: Optional[int] = Form(None),
                          close_all: str = Form(""), tab: str = Form("unlimited")):
    """按持仓平仓或全部平仓（确定性实现盈亏）；保留供批量全平使用。"""
    import trade_engine as te
    acc = te.get_active_account(tab) or (_ensure_unlimited_account() if tab == "unlimited" else None)
    if not acc:
        return _render_sim_panel(request, tab, error="暂无活跃局。")
    r = te.close_position(acc["id"], position_id=position_id,
                          close_all=(close_all == "1"))
    if r.get("status") not in ("ok", "partial"):
        return _render_sim_panel(request, tab, error="平仓失败：%s" % _sim_block_msg(r))
    return _render_sim_panel(request, tab)
