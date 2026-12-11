#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双轨制模拟交易引擎（模拟盘，仅供验证预测胜率）。

职责边界（铁律）：
- 纯 typed code：价格、净值、盈亏、保证金、强平、胜率全部确定性计算，LLM 不参与数值。
- fail-closed 价格：取不到实时价 → 拒绝该笔（blocked no_quote）+ 记 rejected_no_price 事件，
  绝不用假数据/估算价。
- 合约乘数缺失 → blocked unknown_contract，不猜测。
- 交易写接口只经 open_position/close_position 暴露给 ChiefAgent/finance-macro MCP 的 trade 工具；
  子 Agent 只读 account_summary/position_detail，永不含写权限。

双轨制：
- unlimited（无限制）：忽略资金约束（可透支/任意仓位），只为验证预测胜率，不设止损强平。
- high_pressure（高压）：预设初始资金+盈利目标+杠杆；净值 ≤ 0.8×初始资金 → 自动强平全部+结束该局。
"""
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta

try:  # 兼容包内/顶层两种导入方式
    from monitor import market_clock as mc
except Exception:
    import market_clock as mc

log = logging.getLogger("trade_engine")

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(HERE), "data")
TRADE_DB = os.path.join(DATA_DIR, "trade.db")

# 风控常量（铁律，Q3）
STOP_LOSS_RATIO = 0.8    # 净值 ≤ 80%×初始资金 → 强平 + 结束该局
PROFIT_TARGET_RATIO = 1.2  # 净值 ≥ 120%×初始资金 → 达标结束该局（盈利目标默认 +20%）
LEVERAGE_MIN, LEVERAGE_MAX = 1, 30
NOTIONAL_CAP = 5_000_000.0  # T20：开仓名义规模上限（防异常大名义/脏价污染账户概览；正常局≤3M）
# T20：entry_price 合理区间——|entry/现价−1| 超阈值即视为脏价。阈值按资产类真实波动幅度设定，
# 仅拦截异常（fx 汇率对几乎不会 10x），不误杀合法大幅波动单。
ENTRY_DEV_LIMIT = {"fx": 10.0, "equity": 5.0, "commodity": 5.0}

# 合约乘数规格表（用户确认：严格合约规格，缺失 → unknown_contract）
_FUTURES_MULTIPLIER = {"CL=F": 1000, "BZ=F": 1000, "GC=F": 100}  # 期货：桶/盎司每手
_SPOT_MULTIPLIER = {"XAUUSD=X": 1}  # 伦敦金现：1 单位 = 1 盎司
_FX_MULTIPLIER = 100000  # 外汇标准手
# 股票/基金/ETF 乘数恒为 1（按股/份）

# 杠杆按标的默认（外汇 20 / 期货·大宗 10 / 股票·基金 1）
_LEVERAGE_BY_CLASS = {"fx": 20, "commodity": 10, "equity": 1}

# 商品 yfinance 代码 → tools_api get_commodities 缓存 key
_COMMODITY_KEY = {"CL=F": "crude_oil", "BZ=F": "brent",
                  "GC=F": "gold", "XAUUSD=X": "gold_spot"}


# ---------------- DB ----------------
def _conn(db_path=None):
    db_path = db_path or TRADE_DB  # 调用时读全局，便于测试指向临时库
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    _init_schema(conn)
    return conn


def _init_schema(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS accounts(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      mode TEXT NOT NULL,                -- unlimited | high_pressure
      initial_capital REAL NOT NULL,
      cash REAL NOT NULL,
      leverage INTEGER,                  -- high_pressure 生效；unlimited 可空
      profit_target_ratio REAL,          -- 高压盈利目标倍数（默认 1.2）
      status TEXT NOT NULL DEFAULT 'open',  -- open | ended
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS positions(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      account_id INTEGER NOT NULL,
      symbol TEXT NOT NULL,
      asset_class TEXT NOT NULL,         -- fx | commodity | equity
      side TEXT NOT NULL,                -- buy | sell
      qty REAL NOT NULL,
      entry_price REAL NOT NULL,
      leverage INTEGER NOT NULL,
      multiplier REAL NOT NULL,
      margin REAL NOT NULL,              -- 占用保证金
      status TEXT NOT NULL DEFAULT 'open',  -- open | closed
      opened_at TEXT NOT NULL,
      closed_at TEXT,
      close_price REAL,
      realized_pnl REAL
    );
    CREATE TABLE IF NOT EXISTS trades(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      account_id INTEGER NOT NULL,
      position_id INTEGER,
      symbol TEXT NOT NULL,
      side TEXT NOT NULL,
      action TEXT NOT NULL,              -- open | close | force_close
      price REAL NOT NULL,
      qty REAL NOT NULL,
      pnl REAL,                          -- 平仓时已实现盈亏
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS sim_runs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      account_id INTEGER NOT NULL,
      mode TEXT NOT NULL,
      initial_capital REAL NOT NULL,
      leverage INTEGER,
      result TEXT,                       -- target_reached | stop_loss | manual | open
      trigger_reason TEXT,
      win_rate REAL,
      closed_count INTEGER,
      final_equity REAL,
      started_at TEXT NOT NULL,
      ended_at TEXT
    );
    CREATE TABLE IF NOT EXISTS events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      account_id INTEGER,
      ts TEXT NOT NULL,
      kind TEXT NOT NULL,                -- intel | decision | mcp_call | reject | round | risk
      detail TEXT NOT NULL               -- JSON（决策链：情报→决策→MCP 调用 / 拒绝原因）
    );
    CREATE TABLE IF NOT EXISTS wake_tasks(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT,                        -- 唤醒任务标题（通知/列表展示）
      instruction TEXT NOT NULL,         -- 唤醒后 AI 要执行的指令（自然语言）
      trigger_at TEXT NOT NULL DEFAULT '',   -- 触发时间（%Y-%m-%d %H:%M:%S）；condition 任务为 ''
      trigger_type TEXT NOT NULL DEFAULT 'time',  -- time | condition
      condition TEXT,                    -- 可选：条件 JSON（condition 触发时判定）
      poll_interval INTEGER DEFAULT 60,  -- condition 轮询间隔秒（relaunch 恢复用）
      timeout_sec INTEGER DEFAULT 0,     -- condition 超时秒（0=不超时；relaunch 恢复用）
      timeout_action TEXT DEFAULT 'silent',  -- condition 超时的行为：silent（不唤醒）| notify（超时也唤醒）
      status TEXT NOT NULL DEFAULT 'pending',  -- pending | fired | cancelled
      created_at TEXT NOT NULL,
      fired_at TEXT
    );
    """)
    # deadline（高压轨日期限制，可空）：历史库缺列时补齐（ALTER 仅在列不存在时生效）
    for table in ("accounts", "sim_runs"):
        cols = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}
        if "deadline" not in cols:
            conn.execute("ALTER TABLE %s ADD COLUMN deadline TEXT" % table)
    # wake_tasks 兼容旧库：缺 trigger_type / poll_interval / timeout_sec 列时补齐
    wcols = {r[1] for r in conn.execute("PRAGMA table_info(wake_tasks)")}
    if wcols and "trigger_type" not in wcols:
        conn.execute("ALTER TABLE wake_tasks ADD COLUMN trigger_type TEXT NOT NULL DEFAULT 'time'")
    if wcols and "poll_interval" not in wcols:
        conn.execute("ALTER TABLE wake_tasks ADD COLUMN poll_interval INTEGER DEFAULT 60")
    if wcols and "timeout_sec" not in wcols:
        conn.execute("ALTER TABLE wake_tasks ADD COLUMN timeout_sec INTEGER DEFAULT 0")
    if wcols and "timeout_action" not in wcols:
        conn.execute("ALTER TABLE wake_tasks ADD COLUMN timeout_action TEXT DEFAULT 'silent'")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_event(account_id, kind, detail):
    """写决策链/风控/拒绝事件（可追溯）。detail 为 dict。"""
    conn = _conn()
    try:
        conn.execute("INSERT INTO events(account_id, ts, kind, detail) VALUES(?,?,?,?)",
                     (account_id, _now(), kind, json.dumps(detail, ensure_ascii=False, default=str)))
        conn.commit()
    finally:
        conn.close()


# ---------------- 标的分类 / 乘数 / 杠杆 ----------------
def classify(symbol):
    """返回 (asset_class, multiplier) 或 None（无法确定乘数 → unknown_contract）。

    分类顺序：期货/现货显式表 → 其它 =F（乘数缺失，拒绝）→ =X 外汇 → 股票/基金/ETF。
    """
    s = str(symbol or "").strip().upper()
    if not s:
        return None
    if s in _FUTURES_MULTIPLIER:
        return ("commodity", float(_FUTURES_MULTIPLIER[s]))
    if s in _SPOT_MULTIPLIER:
        return ("commodity", float(_SPOT_MULTIPLIER[s]))
    if s.endswith("=F"):
        return None  # 期货但乘数表缺失，不猜测
    if s.endswith("=X"):
        return ("fx", float(_FX_MULTIPLIER))
    return ("equity", 1.0)  # 股票/基金/ETF，价格经 search_asset 校验（fail-closed）


def default_leverage(asset_class):
    return _LEVERAGE_BY_CLASS.get(asset_class, 1)


def clamp_leverage(lev):
    return max(LEVERAGE_MIN, min(LEVERAGE_MAX, int(lev)))


# ---------------- 实时价（复用既有工具，fail-closed）----------------
def get_realtime_price(symbol):
    """返回 (price, source) 或 (None, reason)。复用 tools_api 既有函数，不新建抓取。"""
    s = str(symbol or "").strip().upper()
    cls, _ = classify(s) or (None, None)
    try:
        import tools_api as ta
    except Exception as e:  # tools_api 不可用 → 视为取不到价
        return None, f"tools_api_unavailable:{e}"
    try:
        if cls == "commodity":
            key = _COMMODITY_KEY.get(s)
            if not key:
                return None, "no_commodity_key"
            p = ta._commodity_realtime_price(key)
            return (float(p), "commodities_cache") if p else (None, "no_quote")
        if cls == "fx":
            raw = ta.get_forex_pair(s)
            d = json.loads(raw) if isinstance(raw, str) else raw
            if d.get("found"):
                rate = (d.get("pair") or {}).get("rate")
                return (float(rate), "fx") if rate else (None, "no_quote")
            return None, "no_quote"
        # equity：stock/fund/etf。先查本地库（search_asset），查不到走新浪实时价回退
        # （T13：债基/货基/小盘 ETF 不在宇宙库，但 fetch_stock/fund 新浪有价，避免「查得到价却买不到」）
        hit = ta.search_asset(s)
        if hit.get("found"):
            p = (hit.get("asset") or {}).get("price_or_nav")
            if p:
                return (float(p), hit.get("type") or "equity")
        q = ta._sina_cn_quote(s)
        if q:
            src = "sina_cn_cache_stale" if q[3] else "sina_cn_fallback"
            return (float(q[0]), src)
        # T19：美股/港股回退（本地库无价时与 A股同用新浪源 + cache 表跨进程共享，
        # 修「MCP 进程取得到、直连取不到」的报价源不一致）
        for _fn, _tag in ((ta._sina_us_quote, "sina_us"), (ta._sina_hk_quote, "sina_hk")):
            q = _fn(s)
            if q:
                src = "%s_cache_stale" % _tag if q[3] else "%s_fallback" % _tag
                return (float(q[0]), src)
        return None, "no_quote"
    except Exception as e:
        log.warning("取价失败 %s: %s", s, e)
        return None, f"price_error:{e}"


# ---------------- 账户 / 局 ----------------
def start_round(mode, initial_capital=100000.0, leverage=None, profit_target_ratio=None,
                deadline=None):
    """开启一局：新建 account + sim_run。mode ∈ {unlimited, high_pressure}。

    deadline 为高压轨的日期限制（'YYYY-MM-DD HH:MM:SS'，可空）：到点 check_round 自动平仓结束
    （result='deadline'）。unlimited 轨无 deadline。
    """
    if mode not in ("unlimited", "high_pressure"):
        return {"status": "blocked", "reason": "invalid_mode"}
    if initial_capital <= 0:
        return {"status": "blocked", "reason": "invalid_initial_capital"}
    if profit_target_ratio is None:
        profit_target_ratio = PROFIT_TARGET_RATIO
    lev = clamp_leverage(leverage) if leverage else None
    conn = _conn()
    try:
        ts = _now()
        cur = conn.execute(
            "INSERT INTO accounts(mode, initial_capital, cash, leverage, profit_target_ratio,"
            " deadline, status, created_at) VALUES(?,?,?,?,?,?,'open',?)",
            (mode, float(initial_capital), float(initial_capital), lev,
             float(profit_target_ratio), deadline, ts))
        acc_id = cur.lastrowid
        conn.execute("INSERT INTO sim_runs(account_id, mode, initial_capital, leverage, deadline,"
                     " result, trigger_reason, started_at)"
                     " VALUES(?,?,?,?,?, 'open', 'round_started', ?)",
                     (acc_id, mode, float(initial_capital), lev, deadline, ts))
        conn.commit()
        log_event(acc_id, "round", {"action": "start_round", "mode": mode,
                                    "initial_capital": initial_capital, "leverage": lev,
                                    "profit_target_ratio": profit_target_ratio,
                                    "deadline": deadline})
        return {"status": "ok", "account_id": acc_id, "mode": mode,
                "initial_capital": initial_capital, "leverage": lev,
                "profit_target_ratio": profit_target_ratio, "deadline": deadline}
    finally:
        conn.close()


def get_active_account(mode=None):
    """最近一个未结束的账户（页面/守护操作对象）；无则 None。

    mode 给定时只取该轨（unlimited / high_pressure）的活跃账户，使两条轨可同时各自进行、互不干扰。
    """
    conn = _conn()
    try:
        if mode in ("unlimited", "high_pressure"):
            r = conn.execute("SELECT * FROM accounts WHERE status='open' AND mode=? ORDER BY id DESC LIMIT 1",
                             (mode,)).fetchone()
        else:
            r = conn.execute("SELECT * FROM accounts WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def get_account(account_id):
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


# ---------------- 净值 / 持仓估值 ----------------
def _position_pnl(pos, cur_price):
    """单持仓浮动盈亏（typed code）。buy: (cur-entry)*qty*mult；sell: (entry-cur)*qty*mult。"""
    d = 1 if pos["side"] == "buy" else -1
    return (cur_price - pos["entry_price"]) * pos["qty"] * pos["multiplier"] * d


def compute_equity(account_id):
    """净值 = 现金 + Σ(保证金 + 浮动盈亏)。返回 dict；price_ok=False 表示有持仓取不到价（不据此强平）。"""
    acc = get_account(account_id)
    if not acc:
        return None
    conn = _conn()
    price_ok = True
    pos_value = 0.0
    margin_total = 0.0
    details = []
    try:
        rows = conn.execute("SELECT * FROM positions WHERE account_id=? AND status='open'",
                            (account_id,)).fetchall()
        for r in rows:
            pos = dict(r)
            price, src = get_realtime_price(pos["symbol"])
            margin_total += pos["margin"]
            _ct = (classify(pos["symbol"]) or (None,))[0]
            if price is None:
                price_ok = False
                details.append({"symbol": pos["symbol"], "id": pos["id"], "contract_type": _ct, "side": pos["side"],
                                "qty": pos["qty"], "entry_price": pos["entry_price"],
                                "current_price": None, "pnl": None, "margin": pos["margin"]})
                continue
            pnl = _position_pnl(pos, price)
            pos_value += pos["margin"] + pnl
            details.append({"symbol": pos["symbol"], "id": pos["id"], "contract_type": _ct, "side": pos["side"],
                            "qty": pos["qty"], "entry_price": pos["entry_price"],
                            "current_price": price, "pnl": round(pnl, 2), "margin": pos["margin"], "source": src})
        equity = acc["cash"] + pos_value
        return {"account_id": account_id, "cash": round(acc["cash"], 2),
                "margin_total": round(margin_total, 2), "equity": round(equity, 2),
                "initial_capital": acc["initial_capital"], "mode": acc["mode"],
                "price_ok": price_ok, "positions": details}
    finally:
        conn.close()


# ---------------- 胜率 ----------------
def win_rate(account_id=None):
    """胜率 = 盈利平仓数 / 已平仓数。account_id=None 统计全局。"""
    conn = _conn()
    try:
        if account_id:
            rows = conn.execute("SELECT realized_pnl FROM positions WHERE status='closed' AND account_id=?",
                                (account_id,)).fetchall()
        else:
            rows = conn.execute("SELECT realized_pnl FROM positions WHERE status='closed'").fetchall()
        closed = len(rows)
        wins = sum(1 for r in rows if (r["realized_pnl"] or 0) > 0)
        return {"closed_count": closed, "wins": wins,
                "win_rate": round(wins / closed, 4) if closed else None}
    finally:
        conn.close()


# ---------------- 开仓 ----------------
def open_position(account_id, symbol, side, qty, leverage=None):
    """开仓。返回 MCP 风格信封：ok / blocked(reason)。typed code 校验+核算。"""
    acc = get_account(account_id)
    if not acc:
        return {"status": "blocked", "reason": "account_not_found"}
    if acc["status"] != "open":
        return {"status": "blocked", "reason": "round_ended"}
    side = str(side or "").strip().lower()
    if side not in ("buy", "sell"):
        return {"status": "blocked", "reason": "invalid_side"}
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        return {"status": "blocked", "reason": "invalid_qty"}
    if qty <= 0:
        return {"status": "blocked", "reason": "invalid_qty"}
    cls_mult = classify(symbol)
    if cls_mult is None:
        log_event(account_id, "reject", {"action": "open", "symbol": symbol, "reason": "unknown_contract"})
        return {"status": "blocked", "reason": "unknown_contract"}
    asset_class, multiplier = cls_mult
    # 市场开闭市（真实市场约束）：标的对应市场闭市 → 拒绝开仓
    mst = mc.get_session(symbol)
    if not mst["allow"]:
        log_event(account_id, "reject", {"action": "open", "symbol": symbol, "asset_class": asset_class,
                                         "reason": "market_closed", "market": mst["market"],
                                         "session": mst["session"], "label": mst["label"],
                                         "next_open": mst["next_open_label"]})
        return {"status": "blocked", "reason": "market_closed",
                "detail": {"symbol": symbol, "market": mst["market_label"], "session": mst["session"],
                           "label": mst["label"], "next_open": mst["next_open_label"]}}
    # 杠杆：未指定按标的默认；指定则 clamp [1,30]。三轨统一语义（T15）：
    # 高压轨锁账户级杠杆；无限轨不再强制 1x（否则无法用小保证金做多/空高波资产），
    # 同样尊重显式参数/标的默认，但仍无保证金硬约束（现金可透支）。
    lev = clamp_leverage(leverage) if leverage else default_leverage(asset_class)
    if acc["mode"] == "high_pressure" and acc["leverage"]:
        lev = acc["leverage"]  # 高压模式锁定账户级杠杆
    # 实时价（fail-closed）
    price, src = get_realtime_price(symbol)
    if price is None:
        log_event(account_id, "reject", {"action": "open", "symbol": symbol, "asset_class": asset_class,
                                         "reason": "no_quote", "price_source": src})
        return {"status": "blocked", "reason": "no_quote", "detail": {"symbol": symbol, "price_source": src}}
    # T16 防脏 entry_price：价格来自旧缓存（新浪失败回退且缓存过旧）→ 拒绝以陈旧价开仓。
    # 不做 entry vs 现价偏离阈值（会误杀合法大幅波动单）；诚实守卫是拒绝陈旧缓存价。
    if src == "sina_cn_cache_stale":
        log_event(account_id, "reject", {"action": "open", "symbol": symbol, "asset_class": asset_class,
                                         "reason": "stale_price", "price_source": src})
        return {"status": "blocked", "reason": "stale_price",
                "detail": {"symbol": symbol, "price_source": src,
                           "note": "价格来自旧缓存，拒绝以陈旧价开仓（防脏 entry_price）"}}
    notional = price * qty * multiplier
    # T20：名义规模上限（防异常大名义/脏价污染账户概览；正常局 ≤ 100k×30 杠杆 = 3M）
    if notional > NOTIONAL_CAP:
        log_event(account_id, "reject", {"action": "open", "symbol": symbol, "side": side, "qty": qty,
                                         "reason": "notional_too_large", "notional": round(notional, 2)})
        return {"status": "blocked", "reason": "notional_too_large",
                "detail": {"notional": round(notional, 2), "cap": NOTIONAL_CAP,
                           "note": "名义规模超上限，拒绝（防脏价/异常大名义污染账户）"}}
    margin = notional / lev
    # 资金约束：仅 high_pressure 受限；unlimited 忽略（可透支）
    if acc["mode"] == "high_pressure":
        if margin > acc["cash"] + 1e-9:
            log_event(account_id, "reject", {"action": "open", "symbol": symbol, "side": side, "qty": qty,
                                             "margin": round(margin, 2), "cash": round(acc["cash"], 2),
                                             "reason": "insufficient_margin"})
            return {"status": "blocked", "reason": "insufficient_margin",
                    "detail": {"margin_required": round(margin, 2), "cash": round(acc["cash"], 2)}}
    conn = _conn()
    try:
        ts = _now()
        # 同标的同方向已有持仓 → 加仓：加权均价、累加数量与投入，保留首次开仓时间
        existing = conn.execute(
            "SELECT * FROM positions WHERE account_id=? AND symbol=? AND side=? AND status='open' ORDER BY id LIMIT 1",
            (account_id, symbol.upper(), side)).fetchone()
        if existing:
            ex = dict(existing)
            new_qty = ex["qty"] + qty
            new_cost = ex["margin"] + margin
            new_entry = (ex["entry_price"] * ex["qty"] + price * qty) / new_qty
            conn.execute("UPDATE positions SET qty=?, entry_price=?, margin=?, leverage=? WHERE id=?",
                         (new_qty, new_entry, new_cost, lev, ex["id"]))
            pos_id = ex["id"]
            opened_ts = ex["opened_at"]
        else:
            cur = conn.execute(
                "INSERT INTO positions(account_id, symbol, asset_class, side, qty, entry_price, leverage,"
                " multiplier, margin, status, opened_at) VALUES(?,?,?,?,?,?,?,?,?, 'open', ?)",
                (account_id, symbol.upper(), asset_class, side, qty, price, lev, multiplier, margin, ts))
            pos_id = cur.lastrowid
            opened_ts = ts
        # 占用保证金从现金扣除（unlimited 也扣，可为负=透支）
        new_cash = acc["cash"] - margin
        conn.execute("UPDATE accounts SET cash=? WHERE id=?", (new_cash, account_id))
        conn.execute("INSERT INTO trades(account_id, position_id, symbol, side, action, price, qty, pnl, created_at)"
                     " VALUES(?,?,?,?, 'open', ?, ?, NULL, ?)",
                     (account_id, pos_id, symbol.upper(), side, price, qty, ts))
        conn.commit()
        log_event(account_id, "mcp_call", {"action": "open_position", "position_id": pos_id,
                                           "symbol": symbol.upper(), "side": side, "qty": qty,
                                           "price": price, "price_source": src, "asset_class": asset_class,
                                           "multiplier": multiplier, "leverage": lev,
                                           "merged": bool(existing), "opened_at": opened_ts,
                                           "notional": round(notional, 2), "margin": round(margin, 2)})
    finally:
        conn.close()
    # 开仓后检查高压触发（强平/达标）
    risk = check_round(account_id)
    return {"status": "ok", "action": "open", "position_id": pos_id, "symbol": symbol.upper(),
            "side": side, "qty": qty, "price": price, "price_source": src,
            "asset_class": asset_class, "multiplier": multiplier, "leverage": lev,
            "notional": round(notional, 2), "margin": round(margin, 2), "risk": risk}


# ---------------- 平仓 ----------------
def close_position(account_id, position_id=None, symbol=None, side=None, close_all=False, qty=None):
    """平仓。可按 position_id，或 symbol(+side)，或 close_all=True 全部平。

    qty 给定且小于持仓数量时为部分卖出（按持仓均价计已实现盈亏，仅减仓不关仓）。
    """
    if position_id is None and not symbol and not close_all:
        return {"status": "blocked", "reason": "no_target_specified"}
    conn = _conn()
    try:
        q = "SELECT * FROM positions WHERE account_id=? AND status='open'"
        args = [account_id]
        if position_id is not None:
            q += " AND id=?"
            args.append(position_id)
        elif symbol:
            q += " AND symbol=?"
            args.append(str(symbol).upper())
            if side:
                q += " AND side=?"
                args.append(str(side).lower())
        q += " ORDER BY id"
        rows = [dict(r) for r in conn.execute(q, args).fetchall()]
    finally:
        conn.close()
    if not rows:
        return {"status": "blocked", "reason": "position_not_found"}
    try:
        sell_qty = float(qty) if qty is not None else None
    except (TypeError, ValueError):
        sell_qty = None
    if sell_qty is not None and sell_qty <= 0:
        return {"status": "blocked", "reason": "invalid_qty"}
    results = [_close_one(account_id, pos, sell_qty) for pos in rows]
    # 平仓后检查高压触发
    risk = check_round(account_id)
    ok = all(x["status"] == "ok" for x in results)
    return {"status": "ok" if ok else "partial", "closed": results, "risk": risk}


def _close_one(account_id, pos, sell_qty=None):
    """平单笔：取现价→实现盈亏→现金回补(保证金+盈亏)→更新持仓/成交/胜率。

    sell_qty 给定且 < 持仓数量时部分卖出：按均价成本比例回补现金与已实现盈亏，
    剩余仓位保持 open（entry_price/杠杆/乘数不变）；卖完全部则关仓。
    """
    # 市场开闭市（真实市场约束）：闭市不能平仓
    mst = mc.get_session(pos["symbol"])
    if not mst["allow"]:
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "market_closed",
                                         "market": mst["market"], "session": mst["session"],
                                         "label": mst["label"], "next_open": mst["next_open_label"]})
        return {"status": "blocked", "reason": "market_closed", "position_id": pos["id"],
                "symbol": pos["symbol"], "detail": {"market": mst["market_label"],
                            "session": mst["session"], "label": mst["label"],
                            "next_open": mst["next_open_label"]}}
    price, src = get_realtime_price(pos["symbol"])
    if price is None:
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "no_quote", "price_source": src})
        return {"status": "blocked", "reason": "no_quote", "position_id": pos["id"], "symbol": pos["symbol"]}
    # T16 防脏统计：拒绝以陈旧缓存价平仓（与开仓同守卫，避免脏价污染 realized_pnl/win_rate）。
    if src == "sina_cn_cache_stale":
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "stale_price", "price_source": src})
        return {"status": "blocked", "reason": "stale_price", "position_id": pos["id"], "symbol": pos["symbol"],
                "detail": {"price_source": src, "note": "价格来自旧缓存，拒绝以陈旧价平仓（防脏统计）"}}
    # T20：脏 entry_price 守卫——entry 与现价乖离超阈值即视为脏价，拒绝平仓防污染胜率统计。
    _cls = pos.get("asset_class") or (classify(pos["symbol"]) or (None,))[0]
    _dev = abs(pos["entry_price"] - price) / price if price else 0.0
    if _dev > ENTRY_DEV_LIMIT.get(_cls, 5.0):
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "dirty_entry",
                                         "deviation": round(_dev, 2)})
        return {"status": "blocked", "reason": "dirty_entry", "position_id": pos["id"], "symbol": pos["symbol"],
                "detail": {"entry_price": pos["entry_price"], "current_price": price,
                           "deviation": round(_dev, 2),
                           "note": "entry_price 与现价乖离超阈值（脏价），拒绝平仓防污染胜率统计"}}
    partial = (sell_qty is not None and 0 < sell_qty < pos["qty"])
    close_qty = sell_qty if partial else pos["qty"]
    ratio = close_qty / pos["qty"]
    close_cost = pos["margin"] * ratio
    pnl = _position_pnl(pos, price) * ratio
    prev_realized = pos.get("realized_pnl") or 0.0  # 之前部分卖出已落袋的累计
    total_realized = prev_realized + pnl
    acc = get_account(account_id)
    new_cash = acc["cash"] + close_cost + pnl
    conn = _conn()
    try:
        ts = _now()
        if partial:
            conn.execute("UPDATE positions SET qty=?, margin=?, realized_pnl=? WHERE id=?",
                         (pos["qty"] - close_qty, pos["margin"] - close_cost, total_realized, pos["id"]))
        else:
            conn.execute("UPDATE positions SET status='closed', closed_at=?, close_price=?, realized_pnl=? WHERE id=?",
                         (ts, price, total_realized, pos["id"]))
        conn.execute("UPDATE accounts SET cash=? WHERE id=?", (new_cash, account_id))
        conn.execute("INSERT INTO trades(account_id, position_id, symbol, side, action, price, qty, pnl, created_at)"
                     " VALUES(?,?,?,?, 'close', ?, ?, ?, ?)",
                     (account_id, pos["id"], pos["symbol"], pos["side"], price, close_qty, pnl, ts))
        conn.commit()
        log_event(account_id, "mcp_call", {"action": "close_position", "position_id": pos["id"],
                                           "symbol": pos["symbol"], "side": pos["side"], "qty": close_qty,
                                           "partial": partial, "entry_price": pos["entry_price"],
                                           "close_price": price, "close_source": src,
                                           "realized_pnl": round(pnl, 2)})
    finally:
        conn.close()
    return {"status": "ok", "action": "close", "position_id": pos["id"], "symbol": pos["symbol"],
            "side": pos["side"], "qty": close_qty, "partial": partial,
            "entry_price": pos["entry_price"],
            "close_price": price, "realized_pnl": round(pnl, 2)}


def force_close_all(account_id, reason):
    """强平全部持仓（高压触发）。"""
    log_event(account_id, "risk", {"action": "force_close_all", "reason": reason})
    return close_position(account_id, close_all=True)


def early_close_round(account_id):
    """提前结束清空虚拟账户：强平全部持仓 + 结束本局（仅 open 状态，两种轨均可用）。

    无限轨本无「局」概念，提前结束同样把当前持仓全部按现价平掉、标记本段结束。
    """
    acc = get_account(account_id)
    if not acc:
        return {"status": "blocked", "reason": "account_not_found"}
    if acc["status"] != "open":
        return {"status": "blocked", "reason": "account_not_open"}
    closed = close_position(account_id, close_all=True)
    log_event(account_id, "round", {"action": "early_close", "reason": "manual_early_close"})
    end_round(account_id, "early_close", "manual early close: cleared all positions")
    summary = account_summary(account_id)
    return {"status": "ok", "action": "early_close", "closed": closed.get("closed", []),
            "summary": summary}


def position_trades(account_id, position_id):
    """持仓买入明细：逐笔买入（时间/数量/成交价/花费）+累计投入，供「买入详情」页展示。

    花费=成交价×数量×乘数（无限轨=全款成本；高压轨=名义敞口，实际占用保证金=名义/杠杆）。
    """
    conn = _conn()
    try:
        pos = conn.execute("SELECT * FROM positions WHERE id=? AND account_id=?",
                           (position_id, account_id)).fetchone()
        if not pos:
            return {"status": "blocked", "reason": "position_not_found"}
        pos = dict(pos)
        mult = pos["multiplier"] or 1.0
        lev = pos["leverage"] or 1.0
        rows = conn.execute("SELECT price, qty, created_at FROM trades "
                            "WHERE account_id=? AND position_id=? AND action='open' ORDER BY id",
                            (account_id, position_id)).fetchall()
        buys, buy_qty_sum, buy_cost_sum = [], 0.0, 0.0
        for r in rows:
            qty = r["qty"] or 0.0
            # 逐笔买入实际占用资金 = 名义/杠杆（无限轨杠杆1=全款成本）
            cost = (r["price"] or 0.0) * qty * mult / lev
            buy_qty_sum += qty
            buy_cost_sum += cost
            buys.append({"time": r["created_at"], "qty": qty, "price": r["price"], "cost": round(cost, 2)})
        sells = conn.execute("SELECT price, qty, pnl, created_at FROM trades "
                             "WHERE account_id=? AND position_id=? AND action='close' ORDER BY id",
                             (account_id, position_id)).fetchall()
        sell_list = [{"time": s["created_at"], "qty": s["qty"], "price": s["price"],
                      "realized_pnl": round(s["pnl"] or 0.0, 2)} for s in sells]
    finally:
        conn.close()
    return {"status": "ok", "position": pos, "buys": buys, "sells": sell_list,
            "buy_qty_sum": round(buy_qty_sum, 8), "buy_cost_sum": round(buy_cost_sum, 2),
            "current_qty": pos["qty"], "avg_entry_price": pos["entry_price"],
            "current_cost": round(pos["margin"], 2), "multiplier": mult, "leverage": lev}


# ---------------- 局判断（强平/达标）----------------
def check_round(account_id):
    """高压模式：净值 ≤0.8×初始 → 强平+结束(stop_loss)；净值 ≥盈利目标 → 结束(target_reached)。

    unlimited 不做止损强平。price_ok=False（有持仓取不到价）→ 跳过判断（不据缺失数据强平）。
    """
    acc = get_account(account_id)
    if not acc or acc["status"] != "open":
        return {"checked": False, "reason": "no_open_account"}
    eq = compute_equity(account_id)
    if eq is None:
        return {"checked": False, "reason": "account_not_found"}
    if not eq["price_ok"]:
        log_event(account_id, "risk", {"action": "check_round_skipped", "reason": "price_unavailable"})
        return {"checked": False, "reason": "price_unavailable", "equity": eq["equity"]}
    initial = acc["initial_capital"]
    equity = eq["equity"]
    if acc["mode"] == "high_pressure":
        # 日期限制：到点（now ≥ deadline）平仓结束，不依赖净值触发
        dl = acc.get("deadline")
        if dl and _now() >= dl:
            force_close_all(account_id, "deadline_reached: now >= %s" % dl)
            end_round(account_id, "deadline", "deadline %s reached" % dl)
            return {"checked": True, "triggered": "deadline", "equity": equity, "deadline": dl}
        stop_line = initial * STOP_LOSS_RATIO
        if equity <= stop_line:
            force_close_all(account_id, f"stop_loss: equity {equity} <= {stop_line}")
            end_round(account_id, "stop_loss", f"equity {equity} <= stop_line {stop_line}")
            return {"checked": True, "triggered": "stop_loss", "equity": equity, "stop_line": stop_line}
        target = initial * (acc["profit_target_ratio"] or PROFIT_TARGET_RATIO)
        # target 是「利润额」目标（= 初始资金 × 比例）；用利润（净值−初始）而非净值本身比较，
        # 否则初始净值已 > 利润目标 → 开局即误触发达标。
        if equity - initial >= target:
            force_close_all(account_id, f"take_profit: profit {round(equity - initial, 2)} >= target {target}")
            end_round(account_id, "target_reached", f"profit {round(equity - initial, 2)} >= target {target}")
            return {"checked": True, "triggered": "target_reached", "equity": equity, "target": target}
    return {"checked": True, "triggered": None, "equity": equity}


def end_round(account_id, result, reason):
    """结束一局：accounts.status=ended，写 sim_runs 结果/胜率。"""
    conn = _conn()
    try:
        ts = _now()
        eq = compute_equity(account_id)
        wr = win_rate(account_id)
        conn.execute("UPDATE accounts SET status='ended' WHERE id=?", (account_id,))
        conn.execute("UPDATE sim_runs SET result=?, trigger_reason=?, win_rate=?, closed_count=?,"
                     " final_equity=?, ended_at=? WHERE account_id=? AND ended_at IS NULL",
                     (result, reason, wr["win_rate"], wr["closed_count"],
                      eq["equity"] if eq else None, ts, account_id))
        conn.commit()
        log_event(account_id, "round", {"action": "end_round", "result": result, "reason": reason,
                                        "win_rate": wr["win_rate"], "final_equity": eq["equity"] if eq else None})
    finally:
        conn.close()


# ---------------- 只读汇总（供子 Agent / MCP / 页面）----------------
def account_summary(account_id):
    """账户概览：现金/持仓市值(保证金+浮盈亏)/净值/总盈亏/胜率/模式。"""
    acc = get_account(account_id)
    if not acc:
        return {"status": "blocked", "reason": "account_not_found"}
    eq = compute_equity(account_id)
    wr = win_rate(account_id)
    total_pnl = eq["equity"] - acc["initial_capital"]
    conn = _conn()
    try:
        row = conn.execute("SELECT COALESCE(SUM(realized_pnl),0) s FROM positions "
                           "WHERE status='closed' AND account_id=?", (account_id,)).fetchone()
        realized = round(row["s"] or 0.0, 2)
    finally:
        conn.close()
    market_value = round(eq["equity"] - eq["cash"], 2)
    ret_pct = round(total_pnl / acc["initial_capital"] * 100, 2)
    # T26②：距强平线余量 %（仅 high_pressure 有强平线）；T27：市场时段 + 当前可交易性（复用 market_clock）
    stop_line = round(acc["initial_capital"] * STOP_LOSS_RATIO, 2) if acc["mode"] == "high_pressure" else None
    near_stop_loss = (round((eq["equity"] - stop_line) / max(1.0, stop_line) * 100, 2)
                      if stop_line else None)
    symbols = [p.get("symbol") for p in (eq.get("positions") or []) if p.get("symbol")]
    if not symbols:
        symbols = ["sh600519", "AAPL", "hk00700", "USDCNY=X"]  # 无持仓时给 cn/us/hk/fx 代表性市场
    try:
        sessions = mc.market_status(symbols)
    except Exception:
        sessions = []
    tradeable = any(bool(s.get("allow")) for s in sessions)
    return {"status": "ok", "account_id": account_id, "mode": acc["mode"],
            "leverage": acc["leverage"], "initial_capital": acc["initial_capital"],
            "profit_target_ratio": acc.get("profit_target_ratio"), "deadline": acc.get("deadline"),
            "cash": eq["cash"], "margin_total": eq["margin_total"],
            "market_value": market_value, "equity": eq["equity"],
            "total_pnl": round(total_pnl, 2), "realized_pnl": realized,
            "unrealized_pnl": round(total_pnl - realized, 2),
            "total_return_pct": ret_pct, "pnl_pct": ret_pct,
            "win_rate": wr["win_rate"], "closed_count": wr["closed_count"], "wins": wr["wins"],
            "open_positions": len(eq["positions"]), "price_ok": eq["price_ok"],
            "stop_loss_line": round(acc["initial_capital"] * STOP_LOSS_RATIO, 2) if acc["mode"] == "high_pressure" else None,
            "profit_target": round(acc["initial_capital"] * (acc["profit_target_ratio"] or PROFIT_TARGET_RATIO), 2) if acc["mode"] == "high_pressure" else None,
            "near_stop_loss": near_stop_loss, "market_session": sessions, "tradeable": tradeable}


def position_detail(account_id):
    """详细持仓：逐笔标的/方向/数量/开仓价/现价/浮盈亏/仓位比例（占净值）。"""
    eq = compute_equity(account_id)
    if eq is None:
        return {"status": "blocked", "reason": "account_not_found"}
    equity = eq["equity"] or 0
    positions = []
    for p in eq["positions"]:
        p = dict(p)
        p["price_stale"] = p.get("current_price") is None
        p["last_price"] = p.get("current_price")
        p["open_price"] = p.get("entry_price")
        p["unrealized_pnl"] = p.get("pnl")
        p["return_pct"] = (round((p.get("pnl") or 0) / p["margin"] * 100, 2)
                           if p.get("margin") and p.get("pnl") is not None else None)
        p["weight_pct"] = round((p["margin"] + (p.get("pnl") or 0)) / equity * 100, 2) if equity else None
        positions.append(p)
    return {"status": "ok", "account_id": account_id, "equity": eq["equity"],
            "price_ok": eq["price_ok"], "positions": positions}


def recent_events(account_id=None, limit=50):
    """决策链/风控/拒绝事件（页面日志区数据源）。"""
    conn = _conn()
    try:
        if account_id:
            rows = conn.execute("SELECT * FROM events WHERE account_id=? ORDER BY id DESC LIMIT ?",
                                (account_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in reversed(rows):  # 旧→新，便于日志阅读
            out.append({"id": r["id"], "account_id": r["account_id"], "ts": r["ts"],
                        "kind": r["kind"], "detail": json.loads(r["detail"])})
        return out
    finally:
        conn.close()


def recent_runs(limit=20):
    """历史局结果（sim_runs）。"""
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM sim_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ---------------- 唤醒任务（一次性：到点/条件触发 AI 一轮）----------------
def _parse_trigger(trigger_at=None, in_seconds=None):
    """归一化触发时间为 %Y-%m-%d %H:%M:%S；返回 (ts_str, sleep_seconds)。"""
    now = datetime.now()
    if in_seconds is not None:
        try:
            n = float(in_seconds)
        except (TypeError, ValueError):
            n = 0.0
        n = max(1, min(n, 30 * 86400))  # 1s ~ 30 天
        return (now + timedelta(seconds=n)).strftime("%Y-%m-%d %H:%M:%S"), round(n, 1)
    if trigger_at:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                t = datetime.strptime(trigger_at, fmt)
                delta = (t - now).total_seconds()
                return t.strftime("%Y-%m-%d %H:%M:%S"), max(0.0, round(delta, 1))
            except ValueError:
                continue
    return None, None


def register_wake(instruction, in_seconds=None, trigger_at=None, condition=None, title=None,
                 trigger_type="time", poll_interval=60, timeout_sec=0, timeout_action="silent"):
    """注册一次性唤醒任务。

    trigger_type="time"：到点/给定秒数后由 AiCode 侧后台任务（terminal notify=true 起 sleep）通知 AI；
    trigger_type="condition"：监控条件满足时由后台轮询命令（wake_engine.wake_poll_script 生成）触发。
    poll_interval/timeout_sec/timeout_action 用于 condition 任务：轮询间隔、超时秒（0=不超时）、
    超时行为（silent=不唤醒 / notify=超时也唤醒），并落库供 relaunch_wake 恢复。
    处理完调用 fire_wake 标记已触发（一次性）。
    """
    if not instruction or not str(instruction).strip():
        return {"status": "blocked", "reason": "missing_instruction"}
    trigger_type = trigger_type or "time"
    sleep_sec = None
    if trigger_type == "condition":
        if not condition or not str(condition).strip():
            return {"status": "blocked", "reason": "missing_condition",
                    "detail": "trigger_type=condition 需给 condition（JSON 描述监控条件）"}
        ts = ""
    else:
        ts, sleep_sec = _parse_trigger(trigger_at=trigger_at, in_seconds=in_seconds)
        if ts is None:
            return {"status": "blocked", "reason": "invalid_trigger",
                    "detail": "需给 in_seconds 或合法 trigger_at（如 2026-12-11 22:00:00）"}
    now = _now()
    conn = _conn()
    try:
        cur = conn.execute("INSERT INTO wake_tasks(title, instruction, trigger_at, trigger_type, condition,"
                           " poll_interval, timeout_sec, timeout_action, status, created_at)"
                           " VALUES(?,?,?,?,?,?,?,?, 'pending', ?)",
                           (title, str(instruction).strip(), ts, trigger_type, condition,
                            int(poll_interval or 60), int(timeout_sec or 0),
                            str(timeout_action or "silent"), now))
        task_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    if trigger_type == "condition":
        launch = ("条件轮询命令（AI 用 terminal notify=true 起后台任务；条件满足 exit 1 / "
                  "超时 exit 0[silent] 或 exit 1[notify]）")
    elif sleep_sec and sleep_sec > 0:
        launch = f"sleep {int(sleep_sec)}"
    else:
        launch = "now"
    return {"status": "ok", "task_id": task_id, "title": title, "instruction": str(instruction).strip(),
            "trigger_type": trigger_type, "trigger_at": ts, "condition": condition,
            "poll_interval": int(poll_interval or 60), "timeout_sec": int(timeout_sec or 0),
            "timeout_action": str(timeout_action or "silent"),
            "sleep_seconds": sleep_sec, "launch_hint": launch, "one_shot": True}


def get_wake(task_id):
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM wake_tasks WHERE id=?", (task_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def list_wakes(status="pending", limit=50):
    conn = _conn()
    try:
        if status:
            rows = conn.execute("SELECT * FROM wake_tasks WHERE status=? ORDER BY id DESC LIMIT ?",
                                (status, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM wake_tasks ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def due_wakes():
    """已到触发时间且仍 pending 的一次性任务（AI 启动/轮询时补触发用）。

    每个任务附 launch_hint：可直接照做的恢复动作（time 任务已到期 → 直接 fire；未到期的走 relaunch_wake）。
    """
    now = _now()
    conn = _conn()
    try:
        rows = conn.execute("SELECT * FROM wake_tasks WHERE status='pending' AND trigger_type='time'"
                            " AND trigger_at<=? ORDER BY id", (now,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["launch_hint"] = ("已到期：直接 fire（sim_trade(action='wake_fire', task_id=%d)）" % d["id"])
            out.append(d)
        return out
    finally:
        conn.close()


def relaunch_wake(task_id):
    """为 pending 任务重新生成后台恢复命令（服务端/进程重启后 AI 一键恢复，T23）。

    time 任务：返回剩余 sleep 秒数 + 可粘贴命令（已到点 → sleep 0，AI 直接 fire）；
    condition 任务：按落库的 poll_interval/timeout_sec/timeout_action 重新生成轮询脚本 + python 命令。
    """
    r = get_wake(task_id)
    if not r:
        return {"status": "blocked", "reason": "task_not_found"}
    if r["status"] != "pending":
        return {"status": "ok", "task_id": task_id, "already": r["status"],
                "launch_command": None, "detail": "非 pending，无需恢复"}
    if r["trigger_type"] == "condition":
        try:
            cond = json.loads(r["condition"]) if isinstance(r["condition"], str) else r["condition"]
        except Exception as e:
            return {"status": "blocked", "reason": "invalid_condition", "detail": str(e)[:120]}
        try:
            from wake_engine import wake_poll_script
        except Exception:
            from monitor.wake_engine import wake_poll_script
        script = wake_poll_script(task_id, cond,
                                 poll_interval=int(r.get("poll_interval") or 60),
                                 timeout_sec=float(r.get("timeout_sec") or 0),
                                 timeout_action=str(r.get("timeout_action") or "silent"))
        launch = "/root/monitor-venv/bin/python3 %s" % script
        return {"status": "ok", "task_id": task_id, "trigger_type": "condition",
                "launch_command": launch, "script_path": script,
                "poll_interval": int(r.get("poll_interval") or 60),
                "timeout_sec": int(r.get("timeout_sec") or 0),
                "timeout_action": str(r.get("timeout_action") or "silent"),
                "condition": r["condition"],
                "launch_hint": ("terminal action=start、notify=true、command='%s'、title='wake-%d'"
                                "（条件满足 exit 1→fire；TIMEOUT exit 0[silent] 不 fire）"
                                % (launch, task_id))}
    try:
        t = datetime.strptime(r["trigger_at"], "%Y-%m-%d %H:%M:%S")
        delta = (t - datetime.now()).total_seconds()
    except Exception:
        delta = 0.0
    sleep_sec = max(0.0, round(delta, 1))
    if sleep_sec <= 0:
        hint = "已到点（sleep 0）→ 直接 sim_trade(action='wake_fire', task_id=%d)" % task_id
    else:
        hint = ("terminal action=start、notify=true、command='sleep %d'、title='wake-%d'"
                % (int(sleep_sec), task_id))
    return {"status": "ok", "task_id": task_id, "trigger_type": "time",
            "launch_command": "sleep %d" % int(sleep_sec), "sleep_seconds": sleep_sec,
            "trigger_at": r["trigger_at"], "launch_hint": hint}


def fire_wake(task_id):
    """标记已触发（一次性；幂等：已 fired/cancelled 不再重复触发）。"""
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM wake_tasks WHERE id=?", (task_id,)).fetchone()
        if not r:
            return {"status": "blocked", "reason": "task_not_found"}
        if r["status"] != "pending":
            return {"status": "ok", "task_id": task_id, "already": r["status"]}
        conn.execute("UPDATE wake_tasks SET status='fired', fired_at=? WHERE id=?", (_now(), task_id))
        conn.commit()
        return {"status": "ok", "task_id": task_id, "fired": True}
    finally:
        conn.close()


def cancel_wake(task_id):
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM wake_tasks WHERE id=?", (task_id,)).fetchone()
        if not r:
            return {"status": "blocked", "reason": "task_not_found"}
        if r["status"] != "pending":
            return {"status": "ok", "task_id": task_id, "already": r["status"]}
        conn.execute("UPDATE wake_tasks SET status='cancelled' WHERE id=?", (task_id,))
        conn.commit()
        return {"status": "ok", "task_id": task_id, "cancelled": True}
    finally:
        conn.close()
