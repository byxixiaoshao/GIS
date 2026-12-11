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
from typing import Optional, Literal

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
    out.update(ce._session_marker(base_u + quote_u + "=X"))
    out["as_of"] = out["to"]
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


@mcp.tool()
def monte_carlo(asset: str = "GC=F", days: int = 7, simulations: int = 10000,
                current_price: float = 0, prob: float = 0, drift_shift: float = 0,
                vol_multiplier: float = 1, render_chart: int = 0, use_fedwatch: int = 0,
                target_price: float = 0, drift_model: str = "gbm",
                mean_price: float = 0, reversion_speed: float = 0.1,
                reversion_band: float = 0) -> dict:
    """概率推演（Monte Carlo，确定性非 LLM）：未来价格区间 + 上涨概率。

    给定标的（默认黄金 GC=F；也支持 sh510300、NVDA 等股票/基金），自动取当前价 +
    标的自身日收益波动率（非 VIX、非估计），GBM 全向量化模拟未来 days 天价格，
    输出 5%/50%/95% 分位区间 + 上涨概率。数值由 typed code 计算，不伪造。
    事件冲击假设（由 LLM 提议）：prob=事件发生概率（0=无事件，仅纯随机波动）；
    drift_shift=日漂移影响（负=利空，如 -0.02）；vol_multiplier=波动放大倍数（如 1.5）。
    current_price: 显式当前价（0=自动取实时价）；render_chart: 1=生成概率路径区间图并返回路径。
    use_fedwatch: 1=自动取 CME FedWatch 加息概率参与推演（prob 下限=计价概率、
    drift 按“市场已部分计价”折减，确定性），结果含 fedwatch 字段；默认 0 不参与。
    target_price: 目标价位（>0，输出 P(终点达目标)+P(路径内首触)+首触时点分布，T3）。
    drift_model: "gbm"（默认）| "ou"（均值回归，T4，需 mean_price>0）。
    mean_price: OU 长跑均值 μ（>0）；reversion_speed: 回归速度 θ（0~1/天，默认 0.1）。
    reversion_band: OU 回归带 ±%（>0，仅标注，不影响模拟）。
    """
    days = max(1, min(int(days or 7), 365))
    simulations = max(1, min(int(simulations or 10000), 1000000))
    shock = None
    if float(prob or 0) or float(drift_shift or 0) or abs(float(vol_multiplier or 1) - 1) > 1e-9:
        shock = {"prob": float(prob or 0), "drift_shift": float(drift_shift or 0),
                 "vol_multiplier": float(vol_multiplier or 1)}
    try:
        d = ce.fetch_monte_carlo(str(asset or "GC=F"), days, simulations,
                                float(current_price or 0) or None,
                                shock, int(render_chart or 0), int(use_fedwatch or 0),
                                target_price=(float(target_price) if float(target_price or 0) > 0 else None),
                                drift_model=str(drift_model or "gbm"),
                                mean_price=(float(mean_price) if float(mean_price or 0) > 0 else None),
                                reversion_speed=float(reversion_speed or 0.1),
                                reversion_band=(float(reversion_band) if float(reversion_band or 0) > 0 else None))
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    if isinstance(d, dict) and d.get("status") in ("error", "blocked"):
        return _envelope({"error": d.get("reason")}, 0, 1)
    ok = 1 if isinstance(d, dict) and d.get("median_50pct") else 0
    return _envelope(d, ok, 1)


@mcp.tool()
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


@mcp.tool()
def employment(country: str = "us", spark_points: int = 40) -> dict:
    """就业指标快照（11 国/地区，客观抓取非 LLM）。

    返回指定国家/地区全部就业指标最新值+前值变化+近期走势：
    country 可选 us/cn/de/fr/eu/jp/gb/kr/au/ca/hk，非法值回退 us。
    与 WebUI 就业面板、PolicyAgent 同一来源（monitor/macro_data），不新建抓取。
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


@mcp.tool()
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


def _trade_envelope(data):
    """交易工具信封：保留 trade_engine 给出的 status（ok/blocked + reason），补 fetched_at。"""
    status = data.get("status", "blocked") if isinstance(data, dict) else "blocked"
    return {"status": status,
            "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **(data if isinstance(data, dict) else {"error": str(data)[:160]})}


@mcp.tool()
def sim_trade(action: Literal["open", "close", "summary", "detail", "sim_round_step",
                             "wake_soon", "wake_condition", "wake_fire", "wake_list",
                             "wake_due", "wake_cancel", "wake_relaunch"],
              mode: str = "high_pressure",
              symbol: Optional[str] = None, side: Optional[str] = None,
              qty: Optional[float] = None, leverage: Optional[int] = None,
              profit_target_ratio: Optional[float] = None,
              position_id: Optional[int] = None, close_all: bool = False,
              instruction: Optional[str] = None,
              in_seconds: Optional[float] = None, trigger_at: str = "",
              condition: str = "", title: str = "",
              poll_interval: int = 60, timeout_sec: int = 0, timeout_action: str = "silent",
              status: str = "pending", task_id: Optional[int] = None) -> dict:
    """模拟盘统一入口（双轨制，确定性非 LLM）：复用 monitor/trade_engine.py，与 WebUI /sim-trade、agent_tree 决策层同源。

    action：
      open            开仓（symbol/side/qty/mode/leverage/profit_target_ratio）
      close           平仓（position_id 或 symbol+side，或 close_all=True 全平；mode）
      summary         当前活跃账户概览（只读，mode）
      detail          当前活跃账户详细持仓（只读，mode）
      sim_round_step  跑一步双轨制模拟交易决策（instruction；ChiefAgent 唯一决策者）
      wake_soon       设定一次性唤醒任务（instruction + in_seconds/trigger_at/condition/title）
      wake_condition  设定监控条件一次性唤醒任务（condition/instruction/poll_interval/timeout_sec/timeout_action/title）
      wake_fire       标记唤醒任务已触发（task_id）
      wake_list       列出唤醒任务（status: pending|fired|cancelled，空=全部）
      wake_due        列出已到触发时间且仍 pending 的一次性唤醒任务
      wake_cancel     取消未触发的一次性唤醒任务（task_id）
      wake_relaunch   为 pending 任务重新生成后台恢复命令（服务端重启后 AI 一键恢复，task_id）

    仅模拟盘，无真实资金。价格取不到 → blocked no_quote（fail-closed）；无活跃账户 → blocked no_active_account。
    """
    if action == "wake_condition":
        import json as _json
        try:
            cond = _json.loads(condition) if isinstance(condition, str) and condition else None
        except Exception as e:
            return {"status": "blocked", "reason": "invalid_condition", "detail": str(e)[:120]}
        condition = cond
    return _trade_envelope(ce.fetch_trade(
        action, mode=mode, symbol=symbol, side=side, qty=qty, leverage=leverage,
        profit_target_ratio=profit_target_ratio, position_id=position_id, close_all=close_all,
        instruction=instruction, in_seconds=(float(in_seconds) if in_seconds else None),
        trigger_at=trigger_at or None, condition=condition or None, title=title or None,
        poll_interval=int(poll_interval), timeout_sec=int(timeout_sec), timeout_action=timeout_action or "silent",
        status=status or "", task_id=task_id))


if __name__ == "__main__":
    mcp.run()
