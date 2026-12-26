#!/usr/bin/env python3
"""main.py — 统一 CLI 入口。

两种模式：
  --search "NVDA"                       直接调用 tools_api 查询，打印标的详情 + 关联新闻。
  --search-policy "降息"                调用 tools_api.search_policy，打印政策标题/时间/来源/摘要。
  --ai "美联储降息对科技股有什么影响"    交给确定性编排拆解/并行调度/汇总，打印结构化报告。

AI 不直接读库：--search / --search-policy 走 tools_api 工具函数；--ai 由确定性编排
调度子 Agent，子 Agent 只经 tools_api 白名单工具访问数据。
"""
import argparse
import json
import os
import sys

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

# 保证 workspace/ + monitor/ 下顶层模块可导入（agents/utils 在 monitor/）
_WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_MON = os.path.join(_WORKSPACE, "body")
for _p in (_WORKSPACE, _MON):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from body.core.data_engine import tools_api as tools

console = Console()


def cmd_search(query):
    """直接查询模式：标的详情 + 关联新闻（走 tools_api）；标的未命中时回退汇率查询。"""
    res = tools.search_asset(query)
    if not res.get("found"):
        # 回退：将查询当作汇率对（如 USDCNY / JPY / EURUSD / 美元指数）
        try:
            fx = json.loads(tools.get_forex_pair(query))
        except Exception:
            fx = {"found": False}
        if fx.get("found"):
            return _print_forex(fx["pair"], query)
        console.print(Panel(
            f"未找到标的 [bold]{query}[/bold]。\n"
            f"提示：可输入股票代码（如 NVDA / 600519）、基金代码（如 sh510300 / 110011）、"
            f"名称关键词（如 沪深300ETF / 英伟达），或汇率对（如 USDCNY / JPY / EURUSD / 美元指数）。",
            title="查询结果", border_style="yellow"))
        return

    a = res["asset"]
    is_stock = res["type"] == "stock"
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_row("名称", str(a["name"]))
    tbl.add_row("代码", str(a["code"]))
    if is_stock:
        tbl.add_row("最新价", str(a["price_or_nav"]))
        tbl.add_row("昨收", str(a["prev_close"]))
    else:
        tbl.add_row("净值", str(a["price_or_nav"]))
        tbl.add_row("净值日期", str(a.get("nav_date") or "-"))
    chg = a.get("change_pct")
    chg_style = "red" if (chg or 0) >= 0 else "green"
    tbl.add_row("涨跌幅", f"[{chg_style}]{chg}%[/{chg_style}]" if chg is not None else "-")
    tbl.add_row("更新", str(a.get("updated_at") or "-"))
    console.print(Panel(tbl, title=f"{query} · {res['type']}", border_style="cyan"))

    related = res.get("related_news") or []
    if related:
        nt = Table(title=f"相关新闻（最近 {len(related)} 条）", show_lines=False)
        nt.add_column("时间", style="dim", no_wrap=True)
        nt.add_column("分类", no_wrap=True)
        nt.add_column("标题")
        for n in related:
            nt.add_row(str(n["published"])[:16], str(n["category"]),
                       str(n["title"])[:60])
        console.print(nt)
    else:
        console.print("[dim]（暂无关联新闻）[/dim]")


def _print_forex(pair, query):
    """rich 打印单个汇率对行情 + 强制的影响备注。"""
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_row("名称", str(pair.get("name")))
    tbl.add_row("代码", str(pair.get("symbol")))
    tbl.add_row("汇率", str(pair.get("rate")))
    chg = pair.get("change_pct")
    chg_style = "red" if (chg or 0) >= 0 else "green"
    tbl.add_row("涨跌幅", f"[{chg_style}]{chg}%[/{chg_style}]" if chg is not None else "-")
    tbl.add_row("数据源", str(pair.get("source") or "-"))
    console.print(Panel(tbl, title=f"{query} · 汇率", border_style="cyan"))
    console.print(Panel(str(pair.get("impact_note") or ""),
                        title="汇率影响备注", border_style="magenta"))


def cmd_search_policy(keyword):
    """政策搜索模式：调 tools_api.search_policy，rich 打印政策列表。"""
    r = json.loads(tools.search_policy(keyword, limit=15))
    rows = r.get("policies") or []
    if not rows:
        console.print(Panel(
            f"未找到与 [bold]{keyword}[/bold] 相关的政策。\n"
            f"提示：可先运行 fetch_policies.py 抓取入库，或换关键词"
            f"（如 降息 / 关税 / 美联储 / 央行）。",
            title="政策搜索", border_style="yellow"))
        return
    console.print(Panel(
        f"命中 [bold]{r['count']}[/bold] 条与 [bold]{keyword}[/bold] 相关的政策",
        title="政策搜索", border_style="cyan"))
    for p in rows:
        title = str(p.get("title") or "")
        meta = " | ".join(
            x for x in [str(p.get("publish_time") or "")[:16],
                        str(p.get("source") or ""),
                        str(p.get("region") or "")] if x)
        content = str(p.get("content") or "").strip()
        body = title + ("\n" + content if content and content != title else "")
        console.print(Panel(body, title=meta or "政策", border_style="blue",
                            title_align="left"))


def cmd_ai(instruction):
    """AI 分析模式（确定性编排，不经过 ChiefAgent）：子 Agent 并行取证 + 汇总并落盘 .md。"""
    from body.scheduler import agent_tree as at

    with console.status("[bold cyan]子 Agent 并行取证（确定性编排）…[/bold cyan]"):
        results = [a.run(instruction) for a in at._sim_route(instruction)]

    used = [r.get("agent") for r in results]
    out = {"instruction": instruction, "agents_used": used,
           "sub_results": results, "report": ""}
    console.print(Panel(
        "唤醒子 Agent：" + ", ".join(used),
        title="调度概览", border_style="magenta"))

    # 各子 Agent 结论分面板
    for r in out.get("sub_results") or []:
        console.print(Panel(str(r.get("summary") or ""),
                            title=f"{r.get('agent')} · {r.get('role')}",
                            border_style="blue"))

    report = chr(10).join("- %s：%s" % (r.get("agent"), (r.get("summary") or ""))
                         for r in results)
    out["report"] = report
    # 最终汇总报告
    console.print(Panel(report, title="最终汇总报告（确定性，非 LLM 编造）", border_style="green"))

    # 落盘为 .md 报告（含 Mermaid 图表），便于归档与预览
    path = _write_report_md(instruction, out)
    if path:
        console.print(f"[dim]报告已保存：{path}[/dim]")


def _write_report_md(instruction, out):
    """把确定性编排汇总报告写成 Markdown 文件（含 Mermaid）。返回路径或 None。"""
    try:
        from datetime import datetime
        from body.scheduler import agent_tree as at
        reports_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                                   "data", "reports")
        reports_dir = os.path.abspath(reports_dir)
        os.makedirs(reports_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(reports_dir, f"宏观分析_{ts}.md")
        used = out.get("agents_used") or []
        lines = [
            f"# 全球宏观分析报告",
            "",
            f"- **问题**：{instruction}",
            f"- **生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"- **调度子 Agent**：{', '.join(used)}",
            "",
            "## 汇总报告",
            "",
            str(out.get("report") or ""),
            "",
            "---",
            "",
            "## 四板块分析",
            "",
        ]
        # 四板块结构（§3.1）：按 agent_tree.REPORT_SECTORS 将子结论归入固定板块
        sub_by_agent = {r.get("agent"): r for r in (out.get("sub_results") or [])}
        for title, members in getattr(at, "REPORT_SECTORS", []):
            lines.append(f"### {title}")
            lines.append("")
            sec = [sub_by_agent[m] for m in members if m in sub_by_agent]
            if sec:
                for r in sec:
                    lines.append(f"- **{r.get('agent')}**：{r.get('summary') or ''}")
            else:
                lines.append("- （本轮未涉及）")
            lines.append("")
        lines += [
            "---",
            "",
            "## 子 Agent 结论明细",
            "",
        ]
        for r in out.get("sub_results") or []:
            lines.append(f"### {r.get('agent')} · {r.get('role')}")
            lines.append("")
            lines.append(str(r.get("summary") or ""))
            lines.append("")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return path
    except Exception as e:
        console.print(f"[yellow]报告落盘失败：{e}[/yellow]")
        return None


def main():
    """CLI 入口：--search/--search-policy/--ai 分派，--json 机器可读。"""
    p = argparse.ArgumentParser(
        description="金融智能终端：--search 直接查询 / --ai 子 Agent 分析")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--search", metavar="标的", help="直接查询标的详情与关联新闻，如 NVDA")
    g.add_argument("--search-policy", metavar="关键词",
                   help="搜索宏观政策（标题/正文模糊匹配），如 降息 / 关税")
    g.add_argument("--ai", metavar="问题", help="交给确定性编排做多 Agent 分析")
    p.add_argument("--json", action="store_true", help="以机器可读 JSON 输出（仅 --search）")
    args = p.parse_args()

    if args.search:
        if args.json:
            print(json.dumps(tools.search_asset(args.search),
                             ensure_ascii=False, indent=2))
        else:
            cmd_search(args.search)
    elif args.search_policy:
        cmd_search_policy(args.search_policy)
    elif args.ai:
        cmd_ai(args.ai)


if __name__ == "__main__":
    from utils.license_notice import print_license_notice
    print_license_notice()
    main()
