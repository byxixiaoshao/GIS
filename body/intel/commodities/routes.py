"""commodities 域 WebUI 路由：register_routes(app) 注册 /commodities 与相关 partials。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/commodities
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
_ROOT = os.path.dirname(_WEBAPP)                          # monitor/
for _p in (_WEBAPP, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402
import chart  # noqa: E402
from body.core.data_engine import tools_api  # noqa: E402


def register_routes(app):
    """注册商品域路由（/commodities 页 + 局部刷新）。"""
    @app.get("/commodities", response_class=HTMLResponse)
    def commodities_page(request: Request):
        """大宗商品页：实时行情 + 5/20 日涨跌 + 地缘/美元指数联动。"""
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
        """商品走势图局部刷新：选中商品历史 + 黄金叠加（htmx）。"""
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
