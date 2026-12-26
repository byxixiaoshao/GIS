"""mcp.py — 股市域 MCP 工具（stock）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def stock(symbols: str = "", codes: str = "", hk: str = "") -> dict:
    """股票/ETF 实时行情。symbols=美股代码(逗号分隔，如 nvda,aapl)；
    codes=A股代码(逗号分隔，如 sh600519)；hk=港股代码/指数(逗号分隔，如 00700,HSI)。
    留空用默认组合。无效代码会被源静默跳过：缺失的请求代码以 missing_symbols 列出，勿当作零值。"""
    us = [s.strip() for s in symbols.split(",")] if symbols else None
    cn = [c.strip() for c in codes.split(",")] if codes else None
    hkc = [x.strip() for x in hk.split(",")] if hk else None
    try:
        quotes = ce.fetch_stock(us=us, cn=cn, hk=hkc)
    except Exception as e:
        return _envelope({"quotes": [], "error": str(e)}, 0, 1)
    out = {"quotes": quotes}
    # 港股 symbol 由新浪返回为 00700.HK 形式，比对时补回后缀
    req = ([s.upper() for s in (us or [])] + [c.upper() for c in (cn or [])]
           + [x.upper() + ".HK" for x in (hkc or [])])
    got = {q["symbol"].upper() for q in quotes}
    missing = [s for s in req if s not in got]
    if missing:
        out["missing_symbols"] = missing
    return _envelope(out, len(quotes), 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 股市域 的 1 个 MCP 工具。"""
    for _fn in (stock,):
        mcp.tool()(_fn)
    return 1
