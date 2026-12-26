"""agriculture 域 WebUI 路由：register_routes(app) 注册 /agriculture。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/agriculture
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
_ROOT = os.path.dirname(_WEBAPP)                          # monitor/
for _p in (_WEBAPP, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402


def register_routes(app):
    """注册农业域路由（/agriculture 页 + 局部刷新）。"""
    @app.get("/agriculture", response_class=HTMLResponse)
    def agriculture_page(request: Request):
        """农业情报页：USDA/NASS/中国农业农村部数据渲染。"""
        _fm = os.path.join(os.path.dirname(_ROOT), "finance_macro")
        if _fm not in sys.path:
            sys.path.insert(0, _fm)
        import body.core.data_engine.core_engine as _ce
        d = _ce.fetch_agriculture(limit=8, since_hours=72)
        return _render(request, "pages/agriculture.html", title="农业情报",
                       active="agriculture", fund=d.get("usda_fundamentals") or {},
                       cropf=d.get("crop_facts") or {},
                       nass=d.get("nass_releases") or {}, moa=d.get("china_agri_policy") or {})
