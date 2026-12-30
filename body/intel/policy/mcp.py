"""mcp.py — 政策域 MCP 工具（policy_events）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body.subagents import sub_agents as sa
from body._shared.mcp_common import _envelope


def policy_events(keywords: str = "", hours: int = 24, max_per_source: int = 12,
                  analyze: bool = False, meeting: bool = False) -> dict:
    """宏观政策事件（国际+国内）。

    keywords: 逗号分隔的政策关键词过滤（留空用默认中英文政策词表）。
    hours: 回溯小时数（默认24）。analyze: 是否附 PolicyAgent 结构化解读
    （policy_type/鹰鸽倾向/影响资产/影响力度/传导逻辑），默认 False。
    meeting: 只筛中国国家会议条目（政治局/中央经济工作/两会/国常会/人大/政协，
      字段 meeting=True / policy_type="会议"），默认 False（全部）。
    """
    kw = keywords or None
    events = ce.fetch_policy_events(keywords=kw, hours=hours,
                                    max_per_source=max_per_source)
    if meeting:
        events = [e for e in events if e.get("meeting") or e.get("policy_type") == "会议"]
    out = {"count": len(events), "events": events}
    if analyze and events:
        ans = sa.PolicyAgent().analyze_policy(events)
        out["analysis"] = ans
        # T28：区分 AI 解读与规则降级，并给出降级原因（缺配置/调用失败）
        degraded = [a for a in ans if a.get("degraded")]
        out["analysis_mode"] = "ai" if not degraded else "rule_based"
        if degraded:
            reasons = sorted({a.get("degraded_reason") for a in degraded if a.get("degraded_reason")})
            out["analysis_degraded_reason"] = ", ".join(reasons) or "unknown"
    return _envelope(out, len(events), 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 政策域 的 1 个 MCP 工具。"""
    for _fn in (policy_events,):
        mcp.tool()(_fn)
    return 1
