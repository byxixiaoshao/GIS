"""macro 域 WebUI 路由：register_routes(app) 注册宏观相关路由。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import json
import logging
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/macro
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
_ROOT = os.path.dirname(_WEBAPP)                          # monitor/
for _p in (_WEBAPP, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from render import _render, _risk_tier  # noqa: E402
import deps  # noqa: E402


# ---- 宏观周期研究室（/macro-cycle）：长周期共振 + 历史节点 + 300 DPI 大图 ----
_MC_CACHE = {"ts": 0.0, "ctx": None}


def _render_cycle_chart(curves):
    """生成 300 DPI 大图，返回 HTTP 可访问路径（/data-img/...）；失败返回空串。"""
    try:
        from body.core.crawler import cycle_calc
        from body.core.crawler import monte_carlo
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
    from body.core.data_engine import tools_api
    from body.core.crawler import cycle_calc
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


def _macro_ctx(hours=24):
    """汇总宏观/地缘展示所需的派生量（全球指数/港股 + 风险条 + 驱动新闻）。

    大宗商品/汇率已移除：两个板块有独立分页 /commodities 与 /fx。
    """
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


def register_routes(app):
    """注册宏观域路由（/macro-calendar /macro-cycle /macro-geo 页 + /data-img 挂载）。"""
    # /static 只挂 static/，data/ 下的大图前端不可达：补挂 /data-img 使图片 HTTP 可达
    # _ROOT = 项目根（移动前 refactor_workshop / 移动后 workspace），data 在其下
    app.mount("/data-img", StaticFiles(directory=os.path.join(_ROOT, "data")),
              name="data-img")

    @app.get("/macro-calendar", response_class=HTMLResponse)
    def macro_calendar_page(request: Request):
        """宏观数据日历：ForexFactory 本周（未来 7 天高影响事件 + 前值/预期）。"""
        cal = deps.macro_calendar(days=7, impact="high")
        return _render(request, "pages/macro-calendar.html", title="宏观数据日历",
                       active="macro-calendar", cal=cal)

    @app.get("/macro-cycle", response_class=HTMLResponse)
    def macro_cycle_page(request: Request):
        """宏观周期研究室：康波/基钦/朱格拉/库兹涅茨/达利欧/普林格长周期共振 + 历史节点。"""
        return _render(request, "pages/macro_cycle.html", title="宏观周期",
                       active="macro-cycle", **_macro_cycle_ctx())

    @app.get("/partials/employment", response_class=HTMLResponse)
    def employment_panel(request: Request, country: str = Query("us")):
        """就业面板（htmx 国家切换 + 页面加载时首次请求）。"""
        from body.core.data_engine import macro_data  # noqa: E402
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
            from body.core.data_engine import macro_data  # noqa: E402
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
