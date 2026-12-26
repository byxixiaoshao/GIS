"""geo 域 WebUI 路由：register_routes(app) 注册 /events 与相关 partials。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/geo
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册地缘域路由（关系矩阵 JSON + /events 事件页）。"""
    @app.get("/api/relationship_matrix")
    def api_relationship_matrix(hours: int = Query(24)):
        """关系矩阵 JSON：传导链网络图 + 规则 A/B/C + 流动性状态。确定性，非 LLM。"""
        from body.core.crawler import relationship
        return relationship.relationship_matrix(hours)

    @app.get("/events", response_class=HTMLResponse)
    def events_page(request: Request):
        """高影响事件页：方向/影响度/区间/相关性/可信度过滤 + 排序。"""
        return _render(request, "pages/events.html", title="高影响事件", active="events",
                       dirs=["全部", "bull", "bear", "中性"],
                       horizons=deps.HORIZON_FILTERS)

    @app.get("/partials/events-list", response_class=HTMLResponse)
    def events_list(request: Request,
                    direction: str = Query("全部"),
                    min_mag: int = Query(5),
                    kw: str = Query(""),
                    horizon: str = Query("全部"),
                    relevance: int = Query(0),
                    sort: str = Query("最新"),
                    page: int = Query(1)):
        """事件列表局部刷新（htmx）：方向/影响度/区间/相关性筛选 + 排序 + 分页。"""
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
