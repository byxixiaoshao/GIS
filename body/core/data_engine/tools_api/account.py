import json
from .ingest import ingest_all, ingest_funds, ingest_global_stocks, ingest_news_akshare, ingest_news_rss, ingest_policies, ingest_stocks

def get_account_summary():
    """当前活跃模拟账户概览（只读）：现金/净值/总盈亏/胜率/模式/止损线。

    子 Agent 用于只读总结持仓背景，不含任何交易动作。无活跃账户 → found=False。
    """
    try:
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account()
        if not acc:
            return {"found": False, "note": "无活跃模拟账户"}
        s = te.account_summary(acc["id"])
        if s.get("status") != "ok":
            return {"found": False, "note": s.get("reason", "unavailable")}
        return {"found": True, "account_id": s["account_id"], "mode": s["mode"],
                "initial_capital": s["initial_capital"], "cash": s["cash"],
                "equity": s["equity"], "total_pnl": s["total_pnl"],
                "pnl_pct": s["pnl_pct"], "win_rate": s["win_rate"],
                "closed_count": s["closed_count"], "open_positions": s["open_positions"],
                "stop_loss_line": s["stop_loss_line"], "profit_target": s["profit_target"],
                "note": "模拟盘，仅供验证预测胜率，不构成投资建议"}
    except Exception as e:
        return {"found": False, "note": f"account_summary_unavailable:{e}"}


def get_position_detail():
    """当前活跃模拟账户逐笔持仓（只读）：标的/方向/数量/开仓价/现价/浮盈亏/仓位占比。"""
    try:
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account()
        if not acc:
            return {"found": False, "note": "无活跃模拟账户"}
        d = te.position_detail(acc["id"])
        if d.get("status") != "ok":
            return {"found": False, "note": d.get("reason", "unavailable")}
        return {"found": True, "account_id": d["account_id"], "equity": d["equity"],
                "price_ok": d["price_ok"], "positions": d["positions"],
                "note": "模拟盘，仅供验证预测胜率"}
    except Exception as e:
        return {"found": False, "note": f"position_detail_unavailable:{e}"}


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="数据底座抓取入库")
    p.add_argument("--all", action="store_true", help="全量抓取新闻+股票+基金+政策")
    p.add_argument("--news", action="store_true")
    p.add_argument("--news-rss", action="store_true", help="全球新闻 RSS 入库")
    p.add_argument("--stocks", action="store_true")
    p.add_argument("--global-stocks", action="store_true", help="全球股市(港股/日股/欧股)入库")
    p.add_argument("--funds", action="store_true")
    p.add_argument("--policies", action="store_true")
    a = p.parse_args()
    if a.all:
        print(json.dumps(ingest_all(), ensure_ascii=False, indent=2))
    else:
        if a.news:
            ingest_news_akshare()
        if a.news_rss:
            ingest_news_rss()
        if a.stocks:
            ingest_stocks()
        if a.global_stocks:
            ingest_global_stocks()
        if a.funds:
            ingest_funds()
        if a.policies:
            ingest_policies()
        if not (a.news or a.news_rss or a.stocks or a.global_stocks
                or a.funds or a.policies):
            p.print_help()
