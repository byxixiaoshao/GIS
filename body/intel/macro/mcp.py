"""mcp.py — 宏观域 MCP 工具（macro_calendar, credit_liquidity, cme_fedwatch, employment, macro_cycle）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope


def macro_calendar(days: int = 7, impact: str = "", limit: int = 60) -> dict:
    """宏观数据日历（ForexFactory 本周 + macro_events 落库，确定性非 LLM）。

    days: 未来天数（1-31）；impact: 高影响过滤（high/medium/low，空=全部）；limit 上限 100。
    返回 {status, days, impact, count, events:[{time,currency,impact,title,forecast,previous}]}；
    forecast 公布后为实际值（FF 惯例）；空/不可达 → blocked（fail-closed）。
    """
    d = ce.fetch_macro_calendar(days=int(days or 7), impact=str(impact or ""),
                                 limit=int(limit or 60))
    return d


def credit_liquidity() -> dict:
    """信用/流动性深度（FRED 免 key CSV，确定性非 LLM）。

    HY OAS BAMLH0A0HYM2（20 日变化 / 5 年分位 / state tight|neutral|wide）+ SOFR
    + 美债曲线利差（10Y-3M / 10Y-2Y / 30Y-10Y）。HY 利差取不到 → blocked（fail-closed，不估算）。
    """
    return ce.fetch_credit_liquidity()


def cme_fedwatch() -> dict:
    """CME FedWatch 加息概率真值（FOMC 下次会议，确定性非 LLM）。

    返回下次会议加息 25bp 概率 / 维持概率 / 当前目标区间 / 数据时间；成功时
    price_in_pct = 加息 25bp 概率。CME QuikStrike 链路 + 3h SQLite 缓存；
    403/超时降级宏观日历（判 gap=meet/over/under）+ ForexFactory 预期值；
    全失败返回 blocked（不估算）。与 PolicyAgent、WebUI 同一来源。
    """
    try:
        d = ce.fetch_cme_fedwatch()
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    if isinstance(d, dict) and d.get("status") in ("error", "blocked"):
        return _envelope({"error": d.get("reason")}, 0, 1)
    ok = 1 if isinstance(d, dict) and d.get("hike_25bp_pct") is not None else 0
    return _envelope(d, ok, 1)


def employment(country: str = "us", spark_points: int = 40) -> dict:
    """就业指标快照（11 国/地区，客观抓取非 LLM）。

    返回指定国家/地区全部就业指标最新值+前值变化+近期走势：
    country 可选 us/cn/de/fr/eu/jp/gb/kr/au/ca/hk，非法值回退 us。
    与 WebUI 就业面板、PolicyAgent 同一来源（monitor/macro_data），不新建抓取。

    【宏观统计维度】失业率/非农/初请/时薪等官方指标，用于经济周期与就业强弱分析；
    与就业情报 employment_data（国内微观情报）互补，不重叠、不冲突。
    """
    try:
        d = ce.fetch_employment(country=country, spark_points=spark_points)
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    if isinstance(d, dict) and d.get("status") in ("error", "blocked"):
        return _envelope({"error": d.get("reason")}, 0, 1)
    entries = d.get("entries") if isinstance(d, dict) else None
    ok = len(entries) if isinstance(entries, list) else 0
    return _envelope(d, ok, 1)


def macro_cycle(economies: str = "us,eu,jp,cn", with_curves: bool = False, render_chart: bool = False) -> dict:
    """多周期共振相位（宏观周期研究室，确定性计算非 LLM）。

    康波/基钦/朱格拉/库兹涅茨/达利欧/普林格多层周期相位、共振强度与历史关键节点宏观状态。
    相位由真实 FRED 序列（GDP/利率/信贷）经 monitor/cycle_calc 滤波推导，绝不估算、绝不造周期指数。
    economies: 逗号分隔 us/eu/jp/cn（默认 us,eu,jp,cn；中国 GDP 序列已接入东财源）。
    with_curves: 附绘图曲线（GDP 同比+各周期滤波）；render_chart: 生成 300 DPI 大图并返回本地路径。
    返回 {status, economies, count, phases[, curves][, chart_path]}；
    数据不足 status=blocked（fail-closed），绝不估算。
    """
    try:
        el = [x.strip() for x in (economies or "").split(",") if x.strip()] or None
        d = ce.fetch_macro_cycle(economies=el, with_curves=with_curves, render_chart=render_chart)
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    if isinstance(d, dict) and d.get("status") in ("error", "blocked"):
        return _envelope({"error": d.get("reason")}, 0, 1)
    ok = d.get("count", 0) if isinstance(d, dict) else 0
    return _envelope(d, ok, 1)


def domestic() -> dict:
    """国内宏观补充快照（财政/FAI/外贸/地产 → macro 域，确定性非 LLM）。

    返回财政收支/专项债/固定资产投资/进出口/70城房价/房地产销售等最新值+前值变化；
    官方源（财政部/统计局）优先，akshare 辅助；源不通 → 该序列缺失（不伪造）。
    """
    try:
        from body.core.data_engine import macro_data as _md
        d = _md.get_domestic_snapshot()
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    dom = d.get("domestic", {}) if isinstance(d, dict) else {}
    ok = len(dom)
    return _envelope(d, ok, 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 宏观域 的 MCP 工具。"""
    for _fn in (macro_calendar, credit_liquidity, cme_fedwatch, employment, macro_cycle, domestic):
        mcp.tool()(_fn)
    return 6
