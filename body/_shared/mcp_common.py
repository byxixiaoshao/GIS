"""mcp_common.py — MCP 接口层共享工具（信封 + 延迟导入）。

各域 mcp.py 统一从本模块 import 这些帮助函数，保证 MCP 工具签名/信封行为
与聚合前完全一致（行为零改动）。本模块无业务状态，纯函数。
"""
import datetime
import os
import sys

# 本模块位于 finance_macro/_shared/ 下，工作区根 = 上 3 层。
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _envelope(data, ok_parts, total_parts):
    """统一信封：status 按成功部分占比归档（ok/partial/blocked），带 fetched_at。"""
    if ok_parts == 0:
        status = "blocked"
    elif ok_parts < total_parts:
        status = "partial"
    else:
        status = "ok"
    return {"status": status,
            "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **data}


def _te():
    """monitor/trade_engine 延迟导入（经验微图工具用）：MCP 宿主以绝对路径启动本脚本，monitor 目录需先入 sys.path。"""
    _mon = os.path.join(_ROOT, "body")
    if _mon not in sys.path:
        sys.path.insert(0, _mon)
    from body.strategy.sim_trade import trade_engine
    return trade_engine


def _trade_envelope(data):
    """交易工具信封：保留 trade_engine 给出的 status（ok/blocked + reason），补 fetched_at。"""
    status = data.get("status", "blocked") if isinstance(data, dict) else "blocked"
    return {"status": status,
            "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **(data if isinstance(data, dict) else {"error": str(data)[:160]})}


def _vibe_pipeline():
    """延迟导入 vibe/engine/pipeline：MCP 宿主以绝对路径启动本脚本，工作区根目录需先入 sys.path。"""
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    import vibe.engine.pipeline as _pipe
    return _pipe
