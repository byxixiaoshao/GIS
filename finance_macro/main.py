#!/usr/bin/env python3
"""main.py — 财经宏观智能终端 CLI 入口。

用法：
  python main.py --mode policy            # 宏观政策（默认核心模式）
  python main.py --mode news  --ai-summary 1 --mdoc 3
  python main.py --mode stock --mdoc 1
  python main.py --mode gold
  python main.py --mode fund

参数：
  --mode       数据域：news / stock / gold / fund / policy（默认 policy）
  --ai-summary 是否启用该域 AI 客观总结子 agent：0=关闭(默认) / 1=开启
               （关闭时可作纯数据工具打包成 MCP tool；开启时由客观总结器归纳）
  --mdoc       是否写单独 md 文档：0=否(默认) / 1=原文 / 2=总结 / 3=全部
  各域独立查询参数：--keywords --symbols --codes --hours --max-per-source 等。

依赖：core_engine.py(数据层) + sub_agents.py(子 agent 层)；配置读 .llm.env。
"""
import argparse
import datetime
import json
import logging
import os

from rich.console import Console
from rich.table import Table
from rich.panel import Panel

import core_engine as ce
import sub_agents as sa

console = Console()
# 代码位于工作区根下一级子目录，data/logs/.llm.env/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MD_DIR = os.path.join(ROOT, "md")


def main():
    p = argparse.ArgumentParser(description="财经宏观智能终端")
    p.add_argument("--mode", default="policy",
                   choices=["news", "stock", "gold", "fund", "policy"],
                   help="数据域（默认 policy）")
    p.add_argument("--ai-summary", type=int, default=0, choices=[0, 1],
                   help="是否启用 AI 客观总结子 agent：0=关(默认) 1=开")
    p.add_argument("--mdoc", type=int, default=0, choices=[0, 1, 2, 3],
                   help="写单独 md 文档：0=否(默认) 1=原文 2=总结 3=全部")
    # 各域独立查询参数（覆盖该域默认值）
    p.add_argument("--keywords", default=None, help="news/policy 关键词")
    p.add_argument("--symbols", default=None, help="stock 美股代码，逗号分隔")
    p.add_argument("--codes", default=None, help="stock/fund A股或基金代码，逗号分隔")
    p.add_argument("--hours", type=int, default=None, help="policy 回溯小时数")
    p.add_argument("--max-per-source", type=int, default=None, help="每源上限")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON（不渲染 rich）")
    p.add_argument("--verbose", action="store_true", help="显示调试日志")
    a = p.parse_args()

    logging.basicConfig(
        level=logging.INFO if a.verbose else logging.WARNING,
        format="%(levelname)s %(message)s")

    handlers = {"policy": run_policy, "news": run_news, "stock": run_stock,
                "gold": run_gold, "fund": run_fund}
    handlers[a.mode](a)


# ---------------- policy 模式 ----------------

def run_policy(a):
    ev = ce.fetch_policy_events(keywords=a.keywords, hours=a.hours,
                                max_per_source=a.max_per_source)
    if not ev:
        console.print("[yellow]未抓取到过去时段的政策事件[/]")
        return
    # json 模式默认只回客观数据（analysis 留空），与 ai-summary 默认 false 一致；
    # 显式 --ai-summary 1 时才调 PolicyAgent 解读。
    if a.json:
        analysis = sa.PolicyAgent().analyze_policy(ev) if a.ai_summary else []
        print(json.dumps({"mode": "policy", "events": ev,
                          "analysis": analysis}, ensure_ascii=False, indent=2))
        return
    agent = sa.PolicyAgent()
    # 尊重 --ai-summary 开关：关闭时不调 LLM（与 json 模式口径一致）
    analysis = agent.analyze_policy(ev) if a.ai_summary else []

    header = "全球宏观政策 · 政策事件与传导逻辑"
    console.print(Panel(header, style="bold cyan"))
    console.print("抓取 %d 条政策事件，AI 解读 %d 条（时间 %s）\n"
                  % (len(ev), len(analysis),
                     datetime.datetime.now().strftime("%Y-%m-%d %H:%M")))
    if not analysis and not a.ai_summary:
        console.print("[dim]AI 解读未启用（加 --ai-summary 1 开启）[/]\n")

    # 主表：政策事件 / 政策倾向 / 传导逻辑
    tbl = Table(show_lines=True, header_style="bold magenta")
    tbl.add_column("政策事件", style="cyan", ratio=3)
    tbl.add_column("来源", ratio=1)
    tbl.add_column("政策类型", ratio=1)
    tbl.add_column("政策倾向", ratio=1, justify="center")
    tbl.add_column("影响资产", ratio=1)
    tbl.add_column("影响力度", ratio=1, justify="center")
    for x in analysis:
        mag = x["impact_magnitude"]
        mag_s = ("[bold red]%d/10[/]" % mag) if isinstance(mag, (int, float)) and mag >= 7 else \
                ("%s/10" % mag if mag else "[dim]—[/]")
        tone = str(x["hawkish_or_dovish"])
        tone_s = "[bold red]%s[/]" % tone if "鹰" in tone else \
                 ("[bold green]%s[/]" % tone if "鸽" in tone else tone)
        tbl.add_row(x["title"][:80], x["source"][:16], str(x["policy_type"]),
                    tone_s, str(x["affected_assets"])[:24], mag_s)
    console.print(tbl)

    # 传导逻辑明细
    console.print(Panel("[bold]对黄金 / 股市等资产的传导逻辑[/]", style="bold blue"))
    for x in analysis:
        if x.get("reasoning"):
            console.print("[bold]%s[/] (%s · %s · 力度 %s)"
                          % (x["title"][:56], x["policy_type"],
                             x["hawkish_or_dovish"], x["impact_magnitude"]))
            console.print("  [dim]%s[/]\n" % x["reasoning"])

    if a.mdoc:
        write_md("policy", {"policy_type": "policy"}, ev, analysis, a)


# ---------------- news 模式 ----------------

def run_news(a):
    items = ce.fetch_news(keywords=a.keywords, max_per_source=a.max_per_source)
    if not items:
        console.print("[yellow]未抓取到新闻[/]")
        return
    summ = sa.DomainSummarizer("news", ai_summary=bool(a.ai_summary)).run(items)
    if a.json:
        print(json.dumps({"mode": "news", "items": items,
                          "summary": summ["summary"]}, ensure_ascii=False, indent=2))
        return
    console.print(Panel("财经新闻（%d 条）" % len(items), style="bold cyan"))
    for it in items[:25]:
        console.print("[cyan]%s[/] [dim]%s[/]\n  %s\n" %
                      (it.get("source", ""), it.get("published", "")[:16],
                       it.get("title", "")[:90]))
    if summ["summary"]:
        console.print(Panel(summ["summary"], title="AI 客观总结", style="green"))
    if a.mdoc:
        write_md("news", {}, items, summ["summary"], a)


# ---------------- stock 模式 ----------------

def run_stock(a):
    us = [s.strip() for s in a.symbols.split(",")] if a.symbols else None
    cn = [c.strip() for c in a.codes.split(",")] if a.codes else None
    quotes = ce.fetch_stock(us=us, cn=cn)
    if not quotes:
        console.print("[yellow]未抓取到行情[/]")
        return
    summ = sa.DomainSummarizer("stock", ai_summary=bool(a.ai_summary)).run(quotes)
    if a.json:
        print(json.dumps({"mode": "stock", "quotes": quotes,
                          "summary": summ["summary"]}, ensure_ascii=False, indent=2))
        return
    tbl = Table(header_style="bold magenta")
    tbl.add_column("代码"); tbl.add_column("名称"); tbl.add_column("最新价", justify="right")
    tbl.add_column("涨跌幅", justify="right")
    for q in quotes:
        pct = q["change_pct"]
        color = "red" if pct > 0 else ("green" if pct < 0 else "white")
        tbl.add_row(q["symbol"], q["name"], "%.2f" % q["price"],
                    "[%s]%+.2f%%[/]" % (color, pct))
    console.print(Panel(tbl, title="股市行情（美股红涨/A股绿跌口径见颜色）", style="cyan"))
    if summ["summary"]:
        console.print(Panel(summ["summary"], title="AI 客观总结", style="green"))
    if a.mdoc:
        write_md("stock", {}, quotes, summ["summary"], a)


# ---------------- gold 模式 ----------------

def run_gold(a):
    d = ce.fetch_gold()
    summ = sa.DomainSummarizer("gold", ai_summary=bool(a.ai_summary)).run([d])
    if a.json:
        print(json.dumps({"mode": "gold", "data": d,
                          "summary": summ["summary"]}, ensure_ascii=False, indent=2))
        return
    parts = []
    if d.get("spot"):
        parts.append("现货 %s: $%.2f" % (d["spot"]["symbol"], d["spot"]["price"]))
    if d.get("etf"):
        e = d["etf"]
        parts.append("%s(%s): %.3f (%+.2f%%)" % (e["name"], e["code"], e["price"], e["change_pct"]))
    console.print(Panel(" / ".join(parts) or "无数据", title="黄金", style="yellow"))
    if summ["summary"]:
        console.print(Panel(summ["summary"], title="AI 客观总结", style="green"))
    if a.mdoc:
        write_md("gold", {}, [d], summ["summary"], a)


# ---------------- fund 模式 ----------------

def run_fund(a):
    etf = [c.strip() for c in a.codes.split(",")] if a.codes else None
    d = ce.fetch_fund(etf=etf)
    summ = sa.DomainSummarizer("fund", ai_summary=bool(a.ai_summary)).run([d])
    if a.json:
        print(json.dumps({"mode": "fund", "data": d,
                          "summary": summ["summary"]}, ensure_ascii=False, indent=2))
        return
    rows = [(x["code"], x["name"], x["price"], x["change_pct"]) for x in d.get("etf", [])]
    rows += [(x["code"], x["name"], x["nav"], x["change_pct"]) for x in d.get("offsite", [])]
    tbl = Table(header_style="bold magenta")
    tbl.add_column("代码"); tbl.add_column("名称"); tbl.add_column("净值/价", justify="right")
    tbl.add_column("涨跌幅", justify="right")
    for c, n, px, pct in rows:
        if pct is None:
            tbl.add_row(c, n, "%.4f" % px, "[dim]—[/]")  # 净值日涨跌缺失，诚实置空
            continue
        color = "red" if pct > 0 else ("green" if pct < 0 else "white")
        tbl.add_row(c, n, "%.4f" % px, "[%s]%+.2f%%[/]" % (color, pct))
    console.print(Panel(tbl, title="基金行情", style="cyan"))
    if summ["summary"]:
        console.print(Panel(summ["summary"], title="AI 客观总结", style="green"))
    if a.mdoc:
        write_md("fund", {}, rows, summ["summary"], a)


# ---------------- md 文档输出 ----------------

def write_md(domain, extra, raw, summary, a):
    """按 --mdoc 写单独 md：1=原文 2=总结 3=全部。"""
    os.makedirs(MD_DIR, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if a.mdoc in (1, 3):
        p = os.path.join(MD_DIR, "%s_raw_%s.md" % (domain, ts))
        with open(p, "w", encoding="utf-8") as f:
            f.write("# %s 原始数据 (%s)\n\n" % (domain, datetime.datetime.now()))
            for it in (raw if isinstance(raw, list) else [raw]):
                if isinstance(it, dict):
                    f.write("- %s\n" % {k: v for k, v in it.items()
                                        if k in ("title", "source", "published",
                                                 "symbol", "name", "price",
                                                 "change_pct", "nav", "policy_type",
                                                 "hawkish_or_dovish",
                                                 "affected_assets", "reasoning")})
                else:
                    f.write("- %s\n" % (it,))
        console.print("[dim]原文已写 %s[/]" % p)
    if a.mdoc in (2, 3) and summary:
        p = os.path.join(MD_DIR, "%s_summary_%s.md" % (domain, ts))
        with open(p, "w", encoding="utf-8") as f:
            f.write("# %s AI 总结 (%s)\n\n%s\n" % (domain, datetime.datetime.now(), summary))
        console.print("[dim]总结已写 %s[/]" % p)


if __name__ == "__main__":
    import os as _os
    import sys as _sys
    _MON = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "monitor")
    if _MON not in _sys.path:
        _sys.path.insert(0, _MON)
    from license_notice import print_license_notice
    print_license_notice()
    main()
