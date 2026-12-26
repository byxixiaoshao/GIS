"""fund 域 WebUI 路由：register_routes(app) 注册 /funds 与 /partials/funds-table。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/fund
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册基金域路由（/funds 页 + 局部刷新）。"""
    @app.get("/funds", response_class=HTMLResponse)
    def funds_page(request: Request):
        """基金行情页：类型/排序过滤初始渲染。"""
        return _render(request, "pages/funds.html", title="基金行情", active="funds",
                       ftypes=["全部", "ETF（场内）", "场外基金"],
                       sort_opts=["涨跌幅", "名称", "最新价/净值", "盘中估算"])

    @app.get("/partials/funds-table", response_class=HTMLResponse)
    def funds_table(request: Request,
                    ftype: str = Query("全部"),
                    sort: str = Query("涨跌幅"),
                    kw: str = Query(""),
                    page: int = Query(1)):
        """基金表局部刷新（htmx）：类型/排序/关键词过滤 + 分页。"""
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
