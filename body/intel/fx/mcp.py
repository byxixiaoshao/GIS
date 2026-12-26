"""mcp.py — 外汇域 MCP 工具（fx, fx_currencies）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def fx(base: str = "USD", quote: str = "CNY", days: int = 365) -> dict:
    """任意货币对汇率与历史。base/quote=货币代码(如 USD/EUR/JPY/CNY/GBP)，
    rate = 1 base = ? quote；以美元为中介三角换算，支持全量币种对。
    days=回溯交易日数（1-3000；东财日频 K 线追溯硬上限 3000 天，约 11 年）。"""
    days = max(1, min(int(days or 365), ce.FX_MAX_DAYS))
    try:
        hist = ce.fx_history(base, quote, days)
    except Exception as e:
        return _envelope({"base": str(base).upper(), "quote": str(quote).upper(),
                          "error": str(e)[:160]}, 0, 1)
    if not hist:
        return _envelope({"base": str(base).upper(), "quote": str(quote).upper(),
                          "error": "该币种对无历史数据（需有 USDXxx 美元基准序列）"}, 0, 1)
    first, last = hist[0][1], hist[-1][1]
    base_u = str(base or "").strip().upper()
    quote_u = str(quote or "").strip().upper()
    out = {"pair": base_u + "/" + quote_u, "base": base_u, "quote": quote_u,
           "rate": round(last, 6), "rate_first": round(first, 6),
           "change_pct": round((last - first) / first * 100, 2) if first else 0.0,
           "high": round(max(r for _, r in hist), 6),
           "low": round(min(r for _, r in hist), 6),
           "points": len(hist), "from": hist[0][0], "to": hist[-1][0],
           "hist": [[d, round(r, 6)] for d, r in hist]}
    out.update(ce._session_marker(base_u + quote_u + "=X"))
    out["as_of"] = out["to"]
    return _envelope(out, 1, 1)


def fx_currencies() -> dict:
    """全量货币清单。usable=可算历史的币种；all=外汇板块内出现的全部币种；
    pairs=货币对中文名表。fx 的 base/quote 只能用 usable 内的代码。"""
    d = ce.fx_currencies()
    return _envelope(d, len(d.get("usable") or []), 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 外汇域 的 2 个 MCP 工具。"""
    for _fn in (fx, fx_currencies):
        mcp.tool()(_fn)
    return 2
