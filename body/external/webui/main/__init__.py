"""main 包（原 main.py 单文件拆分，S7 超大文件重构）。

保持 uvicorn 入口：`main:app` → 本包 __init__ re-export `app`（来自 main.app）。
- `from body.external.webui.main import app` ✓
- `from body.external.webui.main.app import app` ✓
- 路由拆为 APIRouter（pages.py / api.py），app.py include_router。
"""
from body.external.webui.main.app import app  # noqa: E402
from body.external.webui.main.app import lifespan  # noqa: E402
