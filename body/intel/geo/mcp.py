"""mcp.py — 地缘域 MCP 工具（relationship_matrix）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def relationship_matrix(hours: int = 24, watched: str = "") -> dict:
    """关系与传导矩阵（确定性，非 LLM）。

    刻画资产与宏观因子的传导关系：全球流动性（美元/美债10Y/比特币/黄金期货）+
    事件流动性（VIX/冲突事件）+ 股市/黄金，输出传导链网络图 + 规则 A/B/C 触发
    （A 流动性收紧 / B 避险升温 / C 美元+黄金+美股同涨的红色警告）+ 流动性状态
    （宽松/紧缩/混沌）。数据与规则判定复用 monitor/relationship.py，不新建抓取。
    hours: 事件回溯小时数（默认24，范围1-168）。
    watched: 逗号分隔的监控标的（如 nvda,sh518880,sh510300），加入传导链展示其
    实时方向；留空用 finance-macro 默认监控组合（DEFAULT_QUERIES 的股票/基金/黄金）。
    """
    hours = max(1, min(int(hours or 24), 168))
    wl = None
    if watched and watched.strip():
        wl = [{"symbol": s.strip(), "kind": "stock"}
              for s in watched.split(",") if s.strip()]
    try:
        d = ce.fetch_relationship_matrix(hours, wl)
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    if isinstance(d, dict) and d.get("status") == "error":
        return _envelope({"error": d.get("reason")}, 0, 1)
    ok = 1 if d.get("liquidity_state") else 0
    return _envelope(d, ok, 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 地缘域 的 1 个 MCP 工具。"""
    for _fn in (relationship_matrix,):
        mcp.tool()(_fn)
    return 1
