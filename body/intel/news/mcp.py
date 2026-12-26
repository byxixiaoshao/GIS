"""mcp.py — 新闻域 MCP 工具（news）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body.subagents import sub_agents as sa
from body._shared.mcp_common import _envelope


def news(keywords: str = "", max_per_source: int = 8,
         summarize: bool = False) -> dict:
    """财经新闻标题（客观抓取）。

    keywords: 关键词过滤（留空用默认）。summarize: 是否附客观总结（默认 False）。
    """
    items = ce.fetch_news(keywords=keywords or None, max_per_source=max_per_source)
    # T30：每条标题套规则标签（国别/资产/事件类型，keyword 判定非 AI）
    labeled = []
    for it in items:
        row = dict(it)
        row["labels"] = sa._label_item(it.get("title"))
        labeled.append(row)
    out = {"count": len(labeled), "items": labeled}
    if summarize and labeled:
        res = sa.DomainSummarizer("news", ai_summary=True).run(labeled)
        out["summary"] = res["summary"]
        out["labels"] = res["labels"]
        out["summary_mode"] = res.get("summary_mode", "")
    return _envelope(out, len(labeled), 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 新闻域 的 1 个 MCP 工具。"""
    for _fn in (news,):
        mcp.tool()(_fn)
    return 1
