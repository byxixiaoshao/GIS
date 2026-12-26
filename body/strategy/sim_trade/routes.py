"""trading 域 WebUI 路由：register_routes(app) 注册模拟交易相关路由。

接口整合（S7+）：main.py 薄聚合调用本模块注册，行为与原 main.py 内联路由一致。
模拟盘，不构成投资建议。
"""
import datetime
import json
import logging
import os
import sys
from typing import Optional

_HERE = os.path.dirname(os.path.abspath(__file__))        # body/strategy/sim_trade
_WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
_MON = os.path.join(_WORKSPACE, "body")
_WEBUI = os.path.join(_WORKSPACE, "body", "external", "webui")
for _p in (_WEBUI, _WORKSPACE, _MON):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import Form, Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402

# 顶层 render（与 main.py 同一 sys.modules['render'] 实例，避免双模块名双加载导致 templates 实例分裂）
from render import _render  # noqa: E402


def _parse_deadline(s):
    """datetime-local('YYYY-MM-DDTHH:MM') → trade_engine deadline('YYYY-MM-DD HH:MM:SS')；空→None。"""
    s = (s or "").strip()
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _ensure_unlimited_account():
    """无限轨是常驻沙盒（无本金、无强平），不设「激活」概念：无活跃账户时自动建户。
    供面板上下文与买卖/平仓/推演路由共用，保证无限轨永远有可用账户。"""
    from body.strategy.sim_trade import trade_engine as te
    acc = te.get_active_account("unlimited")
    if acc:
        return acc
    te.start_round("unlimited")
    return te.get_active_account("unlimited")


def _sim_trade_ctx(tab="high_pressure", pos_id=None):
    """模拟交易页上下文：按当前 tab（unlimited/high_pressure）取活跃账户 + 持仓 + 决策链 + 历局。

    双轨共用一个活跃账户（get_active_account）；tab 只决定渲染哪一轨的控制面板。
    pos_id 给定时附上该持仓的买入明细（position_trades）供「买入详情」面板。
    数据全部来自 trade_engine（确定性核算）；无活跃局时诚实显示空态。
    """
    from body.strategy.sim_trade import trade_engine as te
    from body.core.crawler import market_clock as mkt
    if tab not in ("unlimited", "high_pressure"):
        tab = "high_pressure"
    ctx = {"tab": tab,
           "stop_loss_ratio": te.STOP_LOSS_RATIO,
           "profit_target_ratio": te.PROFIT_TARGET_RATIO,
           "error": None, "pos_detail": None}
    # 各市场当前开闭市状态（每个市场取一个代表标的；面板状态条 + 决策参考）
    try:
        ctx["market_status"] = mkt.market_status(
            ["sh600519", "AAPL", "GC=F", "XAUUSD=X", "USDCNY=X"])
    except Exception as e:
        logging.getLogger("sim_trade").warning("market_status 失败: %s", e)
        ctx["market_status"] = []
    acc = te.get_active_account(tab)
    if not acc:
        if tab == "unlimited":
            acc = _ensure_unlimited_account()  # 无限轨常驻：无账户自动建
        if not acc:
            ctx.update(has_account=False, account=None, positions=[], events=[], runs=[])
            return ctx
    aid = acc["id"]
    summary = te.account_summary(aid)
    detail = te.position_detail(aid)
    ctx.update(has_account=True, account=summary,
               positions=detail.get("positions", []),
               events=te.recent_events(aid), runs=te.recent_runs(limit=10))
    if pos_id:
        pd = te.position_trades(aid, pos_id)
        if pd.get("status") == "ok":
            ctx["pos_detail"] = pd
    return ctx


def _render_sim_panel(request, tab, **extra):
    """渲染当前 tab 的实况面板（htmx 局部刷新目标）。"""
    ctx = _sim_trade_ctx(tab)
    ctx.update(extra)
    return _render(request, "partials/sim_trade_live.html", **ctx)


def _sim_block_msg(r):
    """把 trade_engine 的 blocked 结果转成友好错误文案；闭市时给出市场/时段/下次开盘。"""
    reason = r.get("reason", "")
    d = r.get("detail") or {}
    if reason == "market_closed":
        nxt = d.get("next_open") or ""
        return "市场闭市 · %s%s" % (d.get("label") or d.get("session") or "",
                                 ("，%s" % nxt) if nxt else "")
    m = {"no_quote": "取不到当前价格（数据源不可用或该标的不支持）",
         "no_atr": "风控价补全失败：取不到该标的历史波动率（数据源限流），请显式填写止损/止盈价",
         "invalid_sl_tp": "止损/止盈价非法",
         "insufficient_margin": "现金/保证金不足",
         "account_not_found": "无活跃账户",
         "market_not_supported": "该市场暂不支持"}
    return m.get(reason, reason)


def _trade_journal_ctx():
    """AI 交易日记页上下文：最近经验图谱 + ECharts Graph 数据（节点/边）+ 列表。"""
    from body.strategy.sim_trade import trade_engine as te
    res = te.list_experience_graphs(limit=50)
    graphs = res.get("graphs") or []
    nodes_map, links, seen = {}, [], set()
    hard_flags = []
    for g in graphs:
        try:
            d = json.loads(g.get("graph_json") or "{}")
        except Exception:
            continue
        trig = d.get("trigger_event") or g.get("event_title") or "图谱"
        chain = d.get("transmission_chain") or []
        nodes_map.setdefault(trig, {"name": trig, "category": 0, "symbolSize": 22})
        for c in chain:
            n, r, t = c.get("node"), c.get("relation"), c.get("target")
            if not (n and t):
                continue
            nodes_map.setdefault(n, {"name": n, "category": 1, "symbolSize": 16})
            nodes_map.setdefault(t, {"name": t, "category": 2, "symbolSize": 16})
            key = (n, t, r)
            if key not in seen:
                seen.add(key)
                links.append({"source": n, "target": t, "value": r})
        hard_flags.append({
            "id": g["id"], "title": g["event_title"], "created_at": g["created_at"],
            "trigger": trig, "lesson": d.get("core_lesson") or "",
            "is_hard_rule": bool(d.get("is_hard_rule")),
            "chain": ["%s（%s）%s" % (c.get("node"), c.get("relation"), c.get("target"))
                      for c in chain if c.get("node") and c.get("target")],
        })
    graph_spec = {"height": None, "nodes": list(nodes_map.values()),
                  "links": links, "categories": 3}
    return {"graphs": hard_flags, "graph_count": len(hard_flags),
            "graph_spec": json.dumps(graph_spec, ensure_ascii=False)}


def register_routes(app):
    """注册模拟盘域路由（/sim-trade 页 + 局部刷新 + API step）。"""
    @app.get("/sim-trade", response_class=HTMLResponse)
    def sim_trade_page(request: Request, tab: str = Query("high_pressure")):
        """双轨制模拟交易推演页（tab 切换：无限资金轨 / 高压生存轨）。模拟盘，不构成投资建议。"""
        return _render(request, "pages/sim_trade.html", title="高压生存与推演",
                       active="sim-trade", **_sim_trade_ctx(tab))

    @app.get("/partials/sim-trade-live", response_class=HTMLResponse)
    def sim_trade_live(request: Request, tab: str = Query("high_pressure")):
        """当前 tab 的实况面板（htmx 轮询 / tab 切换共用）。"""
        return _render(request, "partials/sim_trade_live.html", **_sim_trade_ctx(tab))

    @app.get("/trade-journal", response_class=HTMLResponse)
    def trade_journal_page(request: Request):
        """AI 交易日记页：经验微图可视化（ECharts Graph）+ 最近复盘列表。模拟盘复盘，不构成投资建议。"""
        return _render(request, "pages/trade_journal.html", title="AI 交易日记",
                       active="trade-journal", **_trade_journal_ctx())

    @app.get("/partials/trade-journal-graph", response_class=HTMLResponse)
    def trade_journal_graph(request: Request):
        """AI 交易日记图表面板（htmx 轮询）。"""
        return _render(request, "partials/trade_journal_graph.html", **_trade_journal_ctx())

    @app.post("/api/sim-trade/step", response_class=HTMLResponse)
    async def sim_trade_step(request: Request, instruction: str = Form(""),
                             mode: str = Form("high_pressure"),
                             tab: str = Form("high_pressure")):
        """手动跑一步模拟交易决策（确定性编排：子Agent取证→审查→执行）。返回当前 tab 实况面板。"""
        try:
            from body.scheduler.agent_tree import run_sim_round
            run_sim_round(
                instruction.strip() or "综合研判当前市场，给出本步模拟交易决策。", mode=mode)
        except Exception as e:
            logging.getLogger("sim_trade").error("手动推演失败: %s", e)
            return _render_sim_panel(request, tab, error="决策失败：%s" % e)
        return _render_sim_panel(request, tab)

    @app.post("/api/sim-trade/start", response_class=HTMLResponse)
    async def sim_trade_start(request: Request, mode: str = Form("high_pressure"),
                              capital: float = Form(100000.0),
                              profit_target_pct: float = Form(20.0),
                              deadline: str = Form(""),
                              tab: str = Form("high_pressure")):
        """高压生存轨：手动创建一局（初始资金 / 目标盈利% / 日期限制）；结束当前局后开新局。"""
        from body.strategy.sim_trade import trade_engine as te
        ptr = profit_target_pct / 100.0
        if ptr <= 0:
            return _render_sim_panel(request, tab, error="目标盈利必须为正。")
        dl = _parse_deadline(deadline)
        acc = te.get_active_account("high_pressure")
        if acc:
            te.end_round(acc["id"], "manual", "round_restarted")  # 只结束当前高压局，不影响无限轨
        r = te.start_round(mode, initial_capital=capital,
                           profit_target_ratio=ptr, deadline=dl)
        if r.get("status") != "ok":
            return _render_sim_panel(request, tab, error="开局失败：%s" % r.get("reason", ""))
        return _render_sim_panel(request, tab)

    @app.post("/api/sim-trade/buy", response_class=HTMLResponse)
    async def sim_trade_buy(request: Request, symbol: str = Form(...), qty: float = Form(...),
                            side: str = Form("buy"), leverage: Optional[float] = Form(None),
                            tab: str = Form("unlimited")):
        """买入（双轨通用）：指定标的与数量；同标的同方向重复买入自动加仓合并（加权均价）。

        按当前 tab 取对应轨的活跃账户（双轨独立、可同时进行）。无限轨无活跃账户时自动建
        （现货式，杠杆 1）；高压轨需先开局（杠杆锁定、受现金约束）。杠杆由 trade_engine 按模式决定。
        """
        from body.strategy.sim_trade import trade_engine as te
        sym = symbol.strip().upper()
        if not sym or qty <= 0:
            return _render_sim_panel(request, tab, error="请填写标的与正数量。")
        acc = te.get_active_account(tab)
        if not acc:
            if tab != "unlimited":
                return _render_sim_panel(request, tab, error="高压生存轨暂无活跃局，请先开局。")
            te.start_round("unlimited")
            acc = te.get_active_account("unlimited")
        r = te.open_position(acc["id"], sym, "buy", float(qty))
        if r.get("status") != "ok":
            return _render_sim_panel(request, tab, error="买入失败：%s" % _sim_block_msg(r))
        return _render_sim_panel(request, tab)

    @app.post("/api/sim-trade/buy-json")
    async def sim_trade_buy_json(body: dict):
        """模拟盘买入（JSON）：供股票/商品/详情页「买入」按钮调用。

        body：symbol/qty 必填，side（默认 buy）/leverage/tab/sl_price/tp_price 可选。
        sl_price/tp_price 留空则按 ATR 默认风控价（T60 补全）；仍缺边且无显式价时
        open_position 返回 no_atr（fail-closed）。周末休市 → blocked market_closed。
        """
        from body.strategy.sim_trade import trade_engine as te
        sym = str(body.get("symbol") or "").strip().upper()
        try:
            qty = float(body.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        tab = body.get("tab") or "unlimited"
        if not sym or qty <= 0:
            return {"status": "blocked", "error": "请填写标的与正数量。"}

        def _num(v):
            """容错浮点转换：None/''/非法 → None。"""
            try:
                return float(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None

        acc = te.get_active_account(tab)
        if not acc:
            if tab != "unlimited":
                return {"status": "blocked", "error": "高压生存轨暂无活跃局，请先开局。"}
            te.start_round("unlimited")
            acc = te.get_active_account("unlimited")
        r = te.open_position(acc["id"], sym, "buy", qty,
                             leverage=_num(body.get("leverage")),
                             sl_price=_num(body.get("sl_price")),
                             tp_price=_num(body.get("tp_price")))
        if r.get("status") != "ok":
            return {"status": r.get("status", "blocked"), "error": _sim_block_msg(r)}
        p = r.get("position") or {}
        return {"status": "ok",
                "message": "已买入（模拟盘）：%s ×%.4f" % (sym, qty),
                "position": {"id": p.get("id"), "symbol": p.get("symbol"),
                             "entry_price": p.get("entry_price"),
                             "sl_price": p.get("sl_price"), "tp_price": p.get("tp_price")}}

    @app.post("/api/sim-trade/sell", response_class=HTMLResponse)
    async def sim_trade_sell(request: Request, position_id: int = Form(...),
                             qty: Optional[float] = Form(None), tab: str = Form("unlimited")):
        """卖出：按持仓卖出。qty 留空=全仓卖出；填数量=部分卖出（按均价计已实现盈亏）。"""
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account(tab) or (_ensure_unlimited_account() if tab == "unlimited" else None)
        if not acc:
            return _render_sim_panel(request, tab, error="暂无活跃局。")
        sell_qty = float(qty) if qty not in (None, "") else None
        r = te.close_position(acc["id"], position_id=position_id, qty=sell_qty)
        if r.get("status") not in ("ok", "partial"):
            return _render_sim_panel(request, tab, error="卖出失败：%s" % _sim_block_msg(r))
        return _render_sim_panel(request, tab)

    @app.post("/api/sim-trade/early-close", response_class=HTMLResponse)
    async def sim_trade_early_close(request: Request, tab: str = Form("high_pressure")):
        """提前结束清空虚拟账户：强平全部持仓 + 结束本局（双轨均可用）。

        提前结束 = 强制结算（force=True）：盘未达预期即失败，用现价强制平仓结算，
        不因市场闭市（结算暂停）失败/等待；闭市时用最后可得价结算，无价才拒。
        """
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account(tab)
        if not acc:
            return _render_sim_panel(request, tab, error="暂无活跃局。")
        r = te.early_close_round(acc["id"], force=True)
        if r.get("status") != "ok":
            return _render_sim_panel(request, tab, error="提前结束失败：%s" % r.get("reason", ""))
        return _render_sim_panel(request, tab)

    @app.get("/partials/sim-trade-position/{position_id}", response_class=HTMLResponse)
    def sim_trade_position(request: Request, position_id: int, tab: str = Query("unlimited")):
        """单个持仓的买入详情局部面板：历史买入（时间/数量/价/花费）+ 累计投入 + 加仓/卖出。"""
        ctx = _sim_trade_ctx(tab, pos_id=position_id)
        ctx.update(tab=tab)
        return _render(request, "partials/sim_trade_position.html", **ctx)

    @app.post("/api/sim-trade/close", response_class=HTMLResponse)
    async def sim_trade_close(request: Request, position_id: Optional[int] = Form(None),
                              close_all: str = Form(""), tab: str = Form("unlimited")):
        """按持仓平仓或全部平仓（确定性实现盈亏）；保留供批量全平使用。"""
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account(tab) or (_ensure_unlimited_account() if tab == "unlimited" else None)
        if not acc:
            return _render_sim_panel(request, tab, error="暂无活跃局。")
        r = te.close_position(acc["id"], position_id=position_id,
                              close_all=(close_all == "1"))
        if r.get("status") not in ("ok", "partial"):
            return _render_sim_panel(request, tab, error="平仓失败：%s" % _sim_block_msg(r))
        return _render_sim_panel(request, tab)
