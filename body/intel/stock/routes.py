"""stock 域 WebUI 路由：register_routes(app) 注册 /stocks 与相关 partials。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/stock
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render, _last_update  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册股票域路由（/stocks 页 + 局部刷新）。"""
    @app.get("/stocks", response_class=HTMLResponse)
    def stocks_page(request: Request):
        """stocks 页：市场/排序/技术过滤 + 关键词搜索的初始渲染。"""
        q = request.query_params
        return _render(request, "pages/stocks.html", title="股票 / ETF 行情", active="stocks",
                       markets=["全部", "A股", "美股", "港股", "日股", "欧股", "美洲", "亚太"],
                       sort_opts=["涨跌幅", "名称", "最新价", "RSI(14)", "20日偏离度"],
                       tech_opts=["全部", "MACD多头", "MACD空头", "RSI超买(>70)", "RSI超卖(<30)", "均线多头", "均线空头"],
                       f_market=q.get("market") or "全部", f_kw=q.get("kw") or "",
                       f_sort=q.get("sort") or "涨跌幅", f_tech=q.get("tech") or "全部")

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
        """stocks 表局部刷新（htmx）：市场/技术/关键词过滤 + 排序 + 分页。"""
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

    @app.get("/api/stocks-quotes")
    def stocks_quotes():
        """stocks 单元格级增量更新：全量行情快照（symbol→{price,chg_pct}）。

        前端轮询本端点 → 按 data-code 匹配行 → 只更新变化的数值单元格（价格/涨跌幅），
        不动表格结构/分页/滚动（更新非刷新）。
        """
        try:
            all_rows = [dict(r) for r in deps.stock_snapshot()]
        except Exception:
            return {"status": "blocked", "reason": "no_quote"}
        quotes = []
        for r in all_rows:
            quotes.append({"symbol": r.get("symbol"), "name": r.get("name"),
                           "price": r.get("price"), "chg_pct": r.get("change_pct")})
        return {"status": "ok", "quotes": quotes}
