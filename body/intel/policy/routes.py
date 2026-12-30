"""policy 域 WebUI 路由：register_routes(app) 注册 /policies 与 /partials/policies-table。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/policy
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册政策域路由（/policies 页 + 局部刷新）。"""
    @app.get("/policies", response_class=HTMLResponse)
    def policies_page(request: Request):
        """宏观政策页：来源列表 + 初始渲染。"""
        all_rows = deps.load_policies()
        sources = ["全部"] + deps.policy_sources(all_rows)
        return _render(request, "pages/policies.html", title="宏观政策", active="policies",
                       sources=sources)

    @app.get("/partials/policies-table", response_class=HTMLResponse)
    def policies_table(request: Request,
                       kw: str = Query(""),
                       source: str = Query("全部"),
                       region: str = Query("全部"),
                       meeting: str = Query("全部"),
                       page: int = Query(1)):
        """政策表局部刷新（htmx）：关键词/来源/地区/会议筛选 + 分页。"""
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
        if meeting == "会议":
            # 中国国家会议子标签（meeting=1 或 policy_type=会议）
            rows = [r for r in rows if r.get("meeting")]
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
                       kw=kw, source=source, region=region, meeting=meeting, sources=sources)
