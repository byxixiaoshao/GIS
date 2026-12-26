"""mcp.py — 基金域 MCP 工具（fund）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def fund(codes: str = "") -> dict:
    """基金行情。codes=基金代码(逗号分隔，带 sh/sz 前缀按场内 ETF 处理，
    裸 6 位代码按场外净值处理)；留空用默认 ETF+场外组合。"""
    if codes:
        etf = [c.strip() for c in codes.split(",")
               if c.strip()[:2].lower() in ("sh", "sz")]
        offsite = [c.strip() for c in codes.split(",")
                   if c.strip() and c.strip()[:2].lower() not in ("sh", "sz")]
    else:
        etf = offsite = None
    d = ce.fetch_fund(etf=etf, offsite=offsite)
    ok = len(d.get("etf") or []) + len(d.get("offsite") or [])
    return _envelope(d, ok, max(1, len(etf or []) + len(offsite or [])))


def register_mcp(mcp):
    """向 FastMCP 实例注册 基金域 的 1 个 MCP 工具。"""
    for _fn in (fund,):
        mcp.tool()(_fn)
    return 1
