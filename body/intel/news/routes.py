"""news 域 WebUI 路由：register_routes(app) 注册 /news 与 /partials/news-table。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/news
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册新闻域路由（/news 页 + 局部刷新）。"""
    @app.get("/news", response_class=HTMLResponse)
    def news_page(request: Request):
        """财经新闻页：来源列表 + 初始渲染。"""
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
        """新闻表局部刷新（htmx）：关键词（全量历史搜索）/来源/情绪排序/时间窗 + 分页。"""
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
