"""ai 域 WebUI 路由：register_routes(app) 注册 /ai-models 与 /ai-tech。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))        # monitor/domains/ai
_WEBAPP = os.path.dirname(os.path.dirname(_HERE))         # monitor/webapp
for _p in (_WEBAPP,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

from render import _render  # noqa: E402
import deps  # noqa: E402


def register_routes(app):
    """注册 AI 域路由（/ai-models /ai-tech 页 + 局部刷新）。"""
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
