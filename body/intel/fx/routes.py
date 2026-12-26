"""fx 域 WebUI 路由：register_routes(app) 注册 /fx 与相关 partials。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/fx
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册汇率域路由（/fx 页 + 局部刷新）。"""
    @app.get("/fx", response_class=HTMLResponse)
    def fx_page(request: Request):
        """汇率大板块：任意币种实时行情 + 自选币种对的历史汇率图表。"""
        return _render(request, "pages/fx.html", title="汇率", active="fx",
                       currencies=deps.fx_currency_list(),
                       default_base="USD", default_quote="CNY")

    @app.get("/partials/fx-chart", response_class=HTMLResponse)
    def fx_chart(request: Request, base: str = "USD", quote: str = "CNY", days: int = 0):
        """自选币种对历史汇率图表（切换 base/quote/range 后局部替换并重绘同一图表）。

        days=0 表示全部可用历史；上限 FX_MAX_DAYS（东财日频 K 线追溯硬上限）。"""
        d = deps.fx_pair_chart(base, quote, days)
        return _render(request, "partials/fx_chart.html", title="汇率",
                       spec=d["spec"], max_days=d["max_days"],
                       currencies=d["currencies"])

    @app.get("/partials/fx-refresh", response_class=HTMLResponse)
    def fx_refresh(request: Request):
        """汇率主块（htmx 每 30s 刷新 + 手动刷新按钮的目标）。"""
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
