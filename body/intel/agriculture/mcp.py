"""mcp.py — 农业域 MCP 工具（agriculture）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def agriculture(limit: int = 10, since_hours: int = 48, symbols: str = "") -> dict:
    """全球农业情报（确定性聚合，非 LLM）：农产品行情（大豆/玉米/小麦/豆粕/豆油/棉花/菜籽）
    + 比价（豆玉比/油粕比）+ 食品价格压力（篮子当日涨跌聚合）+ 美国NASS今日/近期发布
    + 中国农业农村部政策与要闻 + USDA 基本面报告日历（产量/库存/播种/面积）
    + USDA Crop Production 数值解析（主要作物 US 面积/单产/产量真值）。

    limit: 发布/政策/新闻/报告条数上限；since_hours: 农业新闻回溯小时数；symbols: 农产品品种键
    （留空=默认 7 个 CBOT 农产品）。任一子部分失败 → 该部分 status=blocked + reason
    （fail-closed，不伪造、不影响其他部分）；全部不可用 → 整体 blocked。
    返回 {status, as_of, items, ratios, food_price_pressure, nass_releases,
    china_agri_policy, usda_fundamentals, crop_facts}。
    """
    d = ce.fetch_agriculture(limit=int(limit or 10), since_hours=int(since_hours or 48),
                             symbols=str(symbols or ""))
    if d.get("status") == "blocked":
        return _envelope({k: v for k, v in d.items() if k != "status"}, 0, 1)
    parts = sum(1 for k in ("nass_releases", "china_agri_policy",
                            "usda_fundamentals", "crop_facts", "food_price_pressure")
                if (d.get(k) or {}).get("status") == "ok")
    return _envelope(d, parts, 5)


def register_mcp(mcp):
    """向 FastMCP 实例注册 农业域 的 1 个 MCP 工具。"""
    for _fn in (agriculture,):
        mcp.tool()(_fn)
    return 1
