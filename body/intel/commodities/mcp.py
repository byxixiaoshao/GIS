"""mcp.py — 大宗商品域 MCP 工具（commodities）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def commodities(symbols: str = "", days: int = 0) -> dict:
    """大宗商品行情（确定性客观抓取，非 LLM；复用 monitor/tools_api 已有商品能力）。

    symbols: 逗号分隔品种键（crude_oil/brent/natgas/gold/gold_spot/silver/copper/corn/wheat/bitcoin；
    留空=全部）。days: >0 附带近 N 日历史（新浪外盘日K，逐个请求较慢），默认 0=仅实时。
    返回 {status, fetched_at, keys, items:{key:{name,symbol,price,change_pct,high,low,source,as_of[,history]}},
    ratios:{gold_silver,gold_oil,copper_oil}, unavailable, unknown_symbols}；
    全部价格缺失 → blocked（fail-closed，不伪造）；无效品种键 → unknown_symbols。
    """
    d = ce.fetch_commodities(symbols=symbols, days=int(days or 0))
    if d.get("status") == "blocked":
        return _envelope({k: v for k, v in d.items() if k != "status"}, 0, 1)
    keys = d.get("keys") or []
    return _envelope(d, len(d.get("ok") or []), len(keys))


def register_mcp(mcp):
    """向 FastMCP 实例注册 大宗商品域 的 1 个 MCP 工具。"""
    for _fn in (commodities,):
        mcp.tool()(_fn)
    return 1
