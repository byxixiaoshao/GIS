#!/usr/bin/env python3
"""mcp_server.py — 财经宏观 MCP server（把各域封装为 MCP tool）。

每个 tool 默认只返回**客观抓取数据**（ai/analyze/summarize 默认 False），
便于上游 AI 宿主自行解读；显式传 True 时才调用商汤子 agent 做客观总结或政策解读。
所有 tool 统一携带 status（ok/partial/blocked）/fetched_at/error 信封，
宿主可据此判断数据新鲜度与部分失败，而不是把缺数据当成零值。

运行（stdio 传输）：
  python mcp_server.py
客户端配置示例（MCP stdio）：
  {"mcpServers": {"finance-macro": {"command": "/root/monitor-venv/bin/python",
                                     "args": ["/root/workspace/finance_macro/mcp_server.py"]}}}

依赖：core_engine.py + sub_agents.py；LLM 配置读工作区根 .llm.env（仅 analyze/summarize 需要）。
"""
import datetime
import logging
import os
import sys

# MCP 宿主以绝对路径启动本脚本，CWD 不一定在 finance_macro，
# 而 core_engine/sub_agents 是同目录平级模块，故把脚本所在目录显式加入 sys.path。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import core_engine as ce
import sub_agents as sa
from mcp.server.fastmcp import FastMCP

# stdio 传输下 stdout 只能承载 JSON-RPC；core/sub_agents 日志走 stderr，
# 这里压到 WARNING 减少噪声，避免 INFO 刷屏干扰调试。
logging.getLogger("core_engine").setLevel(logging.WARNING)
logging.getLogger("sub_agents").setLevel(logging.WARNING)

mcp = FastMCP("finance-macro")


def _envelope(data, ok_parts, total_parts):
    """统一信封：status 按成功部分占比归档（ok/partial/blocked），带 fetched_at。"""
    if ok_parts == 0:
        status = "blocked"
    elif ok_parts < total_parts:
        status = "partial"
    else:
        status = "ok"
    return {"status": status,
            "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **data}


@mcp.tool()
def policy_events(keywords: str = "", hours: int = 24, max_per_source: int = 12,
                  analyze: bool = False) -> dict:
    """宏观政策事件（国际+国内）。

    keywords: 逗号分隔的政策关键词过滤（留空用默认中英文政策词表）。
    hours: 回溯小时数（默认24）。analyze: 是否附 PolicyAgent 结构化解读
    （policy_type/鹰鸽倾向/影响资产/影响力度/传导逻辑），默认 False。
    """
    kw = keywords or None
    events = ce.fetch_policy_events(keywords=kw, hours=hours,
                                    max_per_source=max_per_source)
    out = {"count": len(events), "events": events}
    if analyze and events:
        out["analysis"] = sa.PolicyAgent().analyze_policy(events)
    return _envelope(out, len(events), 1)


@mcp.tool()
def news(keywords: str = "", max_per_source: int = 8,
         summarize: bool = False) -> dict:
    """财经新闻标题（客观抓取）。

    keywords: 关键词过滤（留空用默认）。summarize: 是否附客观总结（默认 False）。
    """
    items = ce.fetch_news(keywords=keywords or None, max_per_source=max_per_source)
    out = {"count": len(items), "items": items}
    if summarize and items:
        out["summary"] = sa.DomainSummarizer("news", ai_summary=True).run(items)["summary"]
    return _envelope(out, len(items), 1)


@mcp.tool()
def stock(symbols: str = "", codes: str = "") -> dict:
    """股票/ETF 实时行情。symbols=美股代码(逗号分隔，如 nvda,aapl)；
    codes=A股代码(逗号分隔，如 sh600519)。留空用默认组合。
    无效代码会被源静默跳过：缺失的请求代码以 missing_symbols 列出，勿当作零值。"""
    us = [s.strip() for s in symbols.split(",")] if symbols else None
    cn = [c.strip() for c in codes.split(",")] if codes else None
    try:
        quotes = ce.fetch_stock(us=us, cn=cn)
    except Exception as e:
        return _envelope({"quotes": [], "error": str(e)}, 0, 1)
    out = {"quotes": quotes}
    req = [s.upper() for s in (us or [])] + [c.upper() for c in (cn or [])]
    got = {q["symbol"].upper() for q in quotes}
    missing = [s for s in req if s not in got]
    if missing:
        out["missing_symbols"] = missing
    return _envelope(out, len(quotes), 1)


@mcp.tool()
def gold() -> dict:
    """黄金：现货价 + 国内黄金ETF 实时行情。"""
    d = ce.fetch_gold()
    ok = sum(1 for v in (d.get("spot"), d.get("etf")) if v)
    return _envelope(d, ok, 2)


@mcp.tool()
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


@mcp.tool()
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
    return _envelope(out, 1, 1)


@mcp.tool()
def fx_currencies() -> dict:
    """全量货币清单。usable=可算历史的币种；all=外汇板块内出现的全部币种；
    pairs=货币对中文名表。fx 的 base/quote 只能用 usable 内的代码。"""
    d = ce.fx_currencies()
    return _envelope(d, len(d.get("usable") or []), 1)


@mcp.tool()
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


if __name__ == "__main__":
    mcp.run()
