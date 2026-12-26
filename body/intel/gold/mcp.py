"""mcp.py — 黄金域 MCP 工具（gold）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def gold() -> dict:
    """黄金：现货价 + 国内黄金ETF 实时行情。"""
    d = ce.fetch_gold()
    ok = sum(1 for v in (d.get("spot"), d.get("etf")) if v)
    return _envelope(d, ok, 2)


def register_mcp(mcp):
    """向 FastMCP 实例注册 黄金域 的 1 个 MCP 工具。"""
    for _fn in (gold,):
        mcp.tool()(_fn)
    return 1
