"""mcp.py — AI 前沿域 MCP 工具（ai_tech, ai_models）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def ai_tech(papers: int = 15, repos: int = 10, chip_papers: int = 8, chip_news: int = 8) -> dict:
    """科技前沿（确定性客观抓取，非 LLM）：arxiv 论文（AI + 芯片硬件分组）+ GitHub 热门仓库 + 芯片动态。

    papers/chip_papers/chip_news 上限 30/15/15，repos 上限 20。返回 {status, source, as_of,
    papers_ai, papers_chip, repos, chip_news}；单子项失败降级（其余子项仍返回），
    全失败 → blocked（fail-closed）。
    """
    d = ce.fetch_tech_frontier(papers=int(papers or 15), repos=int(repos or 10),
                               chip_papers=int(chip_papers or 8), chip_news=int(chip_news or 8))
    if d.get("status") == "blocked":
        return _envelope({k: v for k, v in d.items() if k != "status"}, 0, 1)
    parts = sum(1 for k in ("papers_ai", "papers_chip", "repos", "chip_news") if d.get(k))
    return _envelope(d, parts, 4)


def ai_models(refresh: bool = False, sort: str = "strong") -> dict:
    """AI 前沿模型榜（只取更新的数据源，确定性非 LLM）。

    OpenRouter 内嵌评测（LMArena 设计竞技场 Elo/胜率 + Artificial Analysis 智能指数，
    每日同步）+ HF 源 UGI-Leaderboard（通用智能指数 UGI，测试日期到当日；huggingface.co
    直连优先，不可达回退 hf-mirror.com）+ Artificial Analysis（官方 Data API free tier
    每日快照，raw.githubusercontent 镜像）+ LMArena Elo（openlm.ai 聚合快照，ridgebench
    镜像）。LLM-Stats 无公开榜单 API（Cloudflare Turnstile），暂降级保留。
    sort：strong（最强，按分数）/ latest（最新，按日期）。
    不限制数量（全量）；单源失败降级（其余仍返回）；全部失败 → blocked（fail-closed）。
    返回 {status, sources:[{id,name,as_of,count,models}], degraded, count, latest}。
    """
    return ce.fetch_ai_models(refresh=bool(refresh), sort=sort or "strong")


def register_mcp(mcp):
    """向 FastMCP 实例注册 AI 前沿域 的 2 个 MCP 工具。"""
    for _fn in (ai_tech, ai_models):
        mcp.tool()(_fn)
    return 2
