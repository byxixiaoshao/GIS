import asyncio
import html
import json
import logging
import hashlib
import os
import signal
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from body.external.webui import chart, deps, server_config
from body._shared.logger import get_logger
log = get_logger("main_server")

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC_DIR = os.path.join(_HERE, "static")


class _McpPathCompat:
    """兼容路径式 MCP 客户端（POST /mcp/{method_path}，method 在路径而非 body）：
    把 /mcp/{method_path} POST 重写到 streamable_http_app 的根路由 "/"，并从路径末段
    推断 method 注入请求 body。标准 /mcp/（method in body）调用不受影响。

    注意：本机宿主客户端实际用标准 /mcp/（method in body），其 404 根因是 /mcp（无斜杠）
    的 307 重定向（由 _NoSlashMcpCompat 修复）。此路径式兼容为稳健性加成（某些客户端
    可能用 /mcp/initialize 路径式），不影响标准调用。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "/")  # 该 Starlette 版本 Mount 不剥前缀，此处自剥 /mcp
        if path.startswith("/mcp"):
            path = path[len("/mcp"):] or "/"
        if path in ("/", ""):
            # 标准调用：method in body（/mcp/）或根（/mcp 无斜杠，_NoSlashMcpCompat 已改写）
            return await self.app(scope, receive, send)
        method_path = path.lstrip("/")
        if not method_path:
            return await self.app(scope, receive, send)
        if scope["method"] != "POST":
            # GET（SSE 事件流）通常打到根路径；非根 GET 透传（保持原 404 语义）
            return await self.app(scope, receive, send)
        # 读取原始 body，注入 method（路径末段），保留其余字段（jsonrpc/id/params）
        body = b""
        while True:
            chunk = await receive()
            body += chunk.get("body", b"")
            if not chunk.get("more_body", False):
                break
        try:
            data = json.loads(body or b"{}")
            if isinstance(data, dict):
                data["method"] = method_path
                body = json.dumps(data, ensure_ascii=False).encode()
        except Exception:
            pass  # 非 JSON body：原样转发，由 _mcp_app 判定
        scope["path"] = "/"

        # 关键：首次 read 返回注入 method 后的 body；之后必须真正挂起（释放事件循环），
        # 否则 SSE 响应的 _listen_for_disconnect 会拿 http.request 反复忙循环，饿死 _stream_response
        # 导致响应头（状态行）迟迟无法发出，客户端 getresponse() 超时。
        import asyncio
        _first = True

        async def _compat_receive():
            nonlocal _first
            if _first:
                _first = False
                return {"type": "http.request", "body": body, "more_body": False}
            # 模拟真实 receive：阻塞等待断开（真正挂起，让出事件循环）
            await asyncio.Event().wait()

        return await self.app(scope, _compat_receive, send)

class _NoSlashMcpCompat:
    """兼容无尾部斜杠的 MCP 调用：宿主客户端用 url=http://host:8000/mcp（无斜杠）。
    Starlette Mount 会对 /mcp 做 307 重定向到 /mcp/，但宿主客户端（MCP SDK）
    对 307 的处理导致 initialize 丢失（不重新建会话），后续 tools/call 因无有效会话
    而 404。此处把 POST /mcp（无斜杠）在路由前内部改写为 /mcp/，绕过 307，
    让 Mount 直接命中 MCP 根路由（method 在 body），从而 initialize 成功建会话。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == "/mcp"
        ):
            scope["path"] = "/mcp/"
        return await self.app(scope, receive, send)

def _static_vers():
    """静态资源版本：app.js + theme.css 内容组合 hash（任一变化 → 版本变，浏览器拿新资源）。

    原实现取 max(单独 hash)，会被更大的 theme.css hash 掩盖 app.js 改动（缓存不失效）。
    """
    out = b""
    for _rel in ("js/app.js", "css/theme.css"):
        _p = os.path.join(_STATIC_DIR, _rel)
        if os.path.exists(_p):
            with open(_p, "rb") as _f:
                out += _f.read()
    return str(int(hashlib.md5(out).hexdigest()[:10], 16))

def _front_server_config():
    """前端注入的服务端运行参数（base.html 内联 window.__SERVER_CONFIG__）。

    改 config.yml 保存即热生效：每次渲染页面时重新读取，无需重启。
    """
    return {
        "toast_ttl_ms": int(server_config.get("alerts.toast_ttl_sec", 10) * 1000),
        "alert_poll_ms": int(server_config.get("alerts.alert_poll_ms", 4000)),
        "sources_poll_ms": int(server_config.get("alerts.sources_poll_ms", 5000)),
    }

def _src_warnings():
    """顶部黄牌：当前不可达的数据源（尽力而为，读库失败返回空）。"""
    try:
        return deps.source_warnings()
    except Exception:
        return []


STATIC_VER = _static_vers()
