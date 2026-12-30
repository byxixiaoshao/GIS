"""对外 API 服务：独立实例，仅暴露 /api/v1/*（鉴权），供外界程序化调用。

内部 WebUI（monitor/webapp/main.py，默认 8000）不受影响。启动：

    cd ~/workspace && /root/monitor-venv/bin/python -m uvicorn api_server:app \
      --host 0.0.0.0 --port 8080 --app-dir monitor/webapp

监听地址/端口与开关见 api.yml ``[api]``（enabled/bind/port），Key 见
``[api].api_key``（或环境变量 API_V1_KEY）。
"""
from __future__ import annotations

import os
import sys

from fastapi import FastAPI

# 兼容：body/external/webui/api_server.py -> workspace 根（上四级），
# 使 body.external.api_v1 可导入（api_v1 已独立到 body/external/api_v1）。
_WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from body.external.api_v1 import router

app = FastAPI(
    title="finance-macro 对外 API",
    description="金融宏观信息栈对外接口（全功能：行情/宏观/新闻/政策/模拟盘）。鉴权：Authorization: Bearer <key> 头 / X-API-Key 头 / ?key=；未配置 api_key 放行。",
    version="1.0",
    docs_url="/api/v1/docs",
    openapi_url="/api/v1/openapi.json",
)
app.include_router(router)
