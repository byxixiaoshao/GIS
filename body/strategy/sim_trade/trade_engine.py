#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双轨制模拟交易引擎（模拟盘，仅供验证预测胜率）。

职责边界（铁律）：
- 纯 typed code：价格、净值、盈亏、保证金、强平、胜率全部确定性计算，LLM 不参与数值。
- fail-closed 价格：取不到实时价 → 拒绝该笔（blocked no_quote）+ 记 rejected_no_price 事件，
  绝不用假数据/估算价。
- 合约乘数缺失 → blocked unknown_contract，不猜测。
- 交易写接口只经 open_position/close_position 暴露给确定性编排/finance-macro MCP 的 trade 工具；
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
    from body.core.crawler import market_clock as mc
except Exception:
    from body.core.crawler import market_clock as mc

try:  # 交易白名单配置（api.yml trade.whitelist，缺失回退硬编码）
    from body.strategy.sim_trade.trade_config import load_trade_whitelist
except ImportError:  # 兼容包内/顶层两种导入方式
    from body.strategy.sim_trade.trade_config import load_trade_whitelist

log = logging.getLogger("trade_engine")

HERE = os.path.dirname(os.path.abspath(__file__))  # body/strategy/sim_trade
# 项目根 = dirname³(HERE)：sim_trade → strategy → body → workspace
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
DATA_DIR = os.path.join(_PROJECT_ROOT, "data")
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
# 期货乘数统一由 api.yml trade.whitelist.futures_multiplier 驱动，缺失回退硬编码
_FUTURES_MULTIPLIER = load_trade_whitelist()["futures_multiplier"]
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
    """连接 trade.db（WAL + busy_timeout），建 schema；返回 sqlite3.Row 连接。"""
    db_path = db_path or TRADE_DB  # 调用时读全局，便于测试指向临时库
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    _init_schema(conn)
    return conn


def _init_schema(conn):
    """建模拟盘核心表（accounts/positions/... + 索引），CREATE IF NOT EXISTS 幂等。"""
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
      realized_pnl REAL,
      sl_price REAL,                       -- 逐笔止损价（buy: 现价≤SL 触发 / sell: 现价≥SL 触发）
      tp_price REAL                        -- 逐笔止盈价（buy: 现价≥TP 触发 / sell: 现价≤TP 触发）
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
    CREATE TABLE IF NOT EXISTS experience_graphs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      event_title TEXT NOT NULL,
      graph_json TEXT NOT NULL,          -- 标准 JSON（微图：trigger_event/transmission_chain/core_lesson/is_hard_rule）
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_exp_graphs_created ON experience_graphs(created_at);
    """)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS mc_predictions(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      asset TEXT NOT NULL,              -- 标的代码（GC=F 等）
      ts REAL NOT NULL,                 -- 预测时点（epoch 秒）
      days INTEGER NOT NULL,            -- 推演天数
      current_price REAL, p5 REAL, p50 REAL, p95 REAL, prob_up REAL,
      actual_price REAL, actual_ts REAL, approx INTEGER DEFAULT 0,  -- 回填（approx=1 为最新价近似）
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_mc_pred_asset ON mc_predictions(asset, ts);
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
    # T51 逐笔风控：缺 sl_price/tp_price 列时补齐
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(positions)")}
    if pcols and "sl_price" not in pcols:
        conn.execute("ALTER TABLE positions ADD COLUMN sl_price REAL")
    if pcols and "tp_price" not in pcols:
        conn.execute("ALTER TABLE positions ADD COLUMN tp_price REAL")
    # 高压轨费用/惩罚机制：accounts 债务/冻结字段补齐（2026-12-15）
    acols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)")}
    if acols:
        if "debt_principal" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN debt_principal REAL DEFAULT 0")
        if "debt_rate_daily" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN debt_rate_daily REAL DEFAULT 0.0005")
        if "last_interest_ts" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN last_interest_ts TEXT")
        if "accrued_interest" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN accrued_interest REAL DEFAULT 0")
        if "frozen" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN frozen INTEGER DEFAULT 0")
        if "frozen_at" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN frozen_at TEXT")
        if "freeze_reason" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN freeze_reason TEXT")
        if "neg_since" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN neg_since TEXT")
        # 拒单副作用（2026-12-24）：降 credit + 冷却（禁开），不扣余额
        if "credit_score" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN credit_score REAL DEFAULT 100")
        if "cooldown_until" not in acols:
            conn.execute("ALTER TABLE accounts ADD COLUMN cooldown_until TEXT")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS trade_costs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      account_id INTEGER NOT NULL,
      ts TEXT NOT NULL,
      kind TEXT NOT NULL,               -- open_fee | close_fee | penalty | freeze_fee
      base_cost REAL NOT NULL,          -- 基础摩擦税（可 0）
      penalty_multiplier REAL NOT NULL DEFAULT 1.0,
      total_cost REAL NOT NULL,
      balance_after REAL NOT NULL,
      debt_after REAL NOT NULL,
      flags TEXT,                       -- JSON 数组：惩罚标签
      reason TEXT                       -- 触发原因（open/close/_correction_gate/_open_gates）
    );
    CREATE TABLE IF NOT EXISTS debt_events(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      account_id INTEGER NOT NULL,
      ts TEXT NOT NULL,
      kind TEXT NOT NULL,               -- incur | interest | repay_interest | repay_principal | freeze | unfreeze | clear
      amount REAL NOT NULL DEFAULT 0,
      interest_paid REAL NOT NULL DEFAULT 0,
      principal_paid REAL NOT NULL DEFAULT 0,
      balance_after REAL NOT NULL DEFAULT 0,
      reason TEXT
    );
    """)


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


# ---------- 高压轨费用/惩罚/债务机制（2026-12-15） ----------
_FLAG_PENALTY = {
    "correction_blocked": 0.5,
    "correction_revise": 0.5,
    "no_evidence_id": 0.3,
    "counter_trend_no_sl_tp": 0.4,
    "low_consistency": 0.2,
}
_PENALTY_MAX_MULTIPLIER = 3.0
_DEBT_RATE_DEFAULT = 0.0005
_DEBT_RATE_FROZEN = 0.001
_FREEZE_HOURS = 24
_FREEZE_DEBT_RATIO = 0.20
# 高压轨费用/惩罚（2026-12-15，可配）：
# OPEN_FEE_RATE 为开/平仓摩擦税率（×名义价值）。默认 0=不启用摩擦税（不推翻现有 open/close 现金核算）；
# 需启用时配为如 0.001（0.1% × 名义价值）。PENALTY_BASE_COST 为门禁/审查惩罚基础金额。
OPEN_FEE_RATE = 0.0          # 开/平仓摩擦税（可配，0=关闭摩擦税；如 0.001=0.1%×名义价值）
PENALTY_BASE_COST = 100.0    # 门禁/审查惩罚基础金额（可配）


def _parse_ts(ts):
    """字符串时间 → datetime；解析失败返回 None。"""
    if not ts:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(ts, fmt)
        except Exception:
            continue
    return None


def _now_plus(seconds):
    return (datetime.now() + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def demote_credit(account_id, amount=5, reason=""):
    """拒单降 credit_score（下限0），不扣余额。写 log。返回新 credit_score。"""
    conn = _conn()
    try:
        row = conn.execute("SELECT credit_score FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not row:
            return None
        cur = float(row["credit_score"] or 100.0)
        new = max(0.0, cur - float(amount or 5))
        conn.execute("UPDATE accounts SET credit_score=? WHERE id=?", (new, account_id))
        conn.commit()
    finally:
        conn.close()
    log_event(account_id, "reject", {"action": "demote_credit", "credit_before": cur,
                                     "credit_after": new, "amount": amount, "reason": reason})
    return new


def set_cooldown(account_id, seconds=1800, reason=""):
    """触发冷却（禁开）：cooldown_until = now + seconds。写 log。返回 cooldown_until。"""
    until = _now_plus(seconds)
    conn = _conn()
    try:
        conn.execute("UPDATE accounts SET cooldown_until=? WHERE id=?", (until, account_id))
        conn.commit()
    finally:
        conn.close()
    log_event(account_id, "cooldown", {"cooldown_until": until, "seconds": seconds, "reason": reason})
    return until


def get_cooldown(account_id):
    """剩余冷却秒（>0 禁开）。0=无冷却。"""
    conn = _conn()
    row = conn.execute("SELECT cooldown_until FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not row or not row["cooldown_until"]:
        return 0
    try:
        end = _parse_ts(row["cooldown_until"])
    except Exception:
        return 0
    if not end:
        return 0
    remain = (end - datetime.now()).total_seconds()
    return remain if remain > 0 else 0


PENALTY_DAILY_CAP = 300.0    # 惩罚税每日上限（可配）；单次封顶 PENALTY_BASE_COST×3.0


def penalty_daily_ok(account_id, base_cost, flags, daily_cap=None, dup_window_min=60):
    """惩罚税每日上限 + 同一决策去重：

    - 当日（自然日）kind=penalty 累计 + 本次 > daily_cap → ok=False reason=daily_cap（不扣）
    - 近 dup_window_min 分钟已有一笔同 flags penalty → ok=False reason=duplicate（不重复扣）
    返回 {"ok": bool, "reason": ""|"daily_cap"|"duplicate"}。
    """
    cap = daily_cap if daily_cap is not None else PENALTY_DAILY_CAP
    conn = _conn()
    try:
        today = _now()[:10]
        tot = conn.execute(
            "SELECT COALESCE(SUM(total_cost),0) FROM trade_costs "
            "WHERE account_id=? AND kind='penalty' AND ts LIKE ?", (account_id, today + "%")).fetchone()[0] or 0
        if float(tot) + float(base_cost or 0) > cap:
            return {"ok": False, "reason": "daily_cap"}
        since = _now_plus(-dup_window_min * 60)
        rows = conn.execute(
            "SELECT flags FROM trade_costs WHERE account_id=? AND kind='penalty' AND ts>=?",
            (account_id, since)).fetchall()
        fset = set(flags or [])
        for r in rows:
            try:
                if set(json.loads(r["flags"] or "[]")) == fset:
                    return {"ok": False, "reason": "duplicate"}
            except Exception:
                continue
    finally:
        conn.close()
    return {"ok": True, "reason": ""}


# 未成交/拦截类罚金 flags（应冲正；已成交后违规 flags 如 counter_trend_no_sl_tp 不冲正）
_REJECT_FLAGS = {"correction_blocked", "correction_revise", "no_evidence_id"}


def refund_unfilled_penalties(account_id):
    """冲正未成交罚金（2026-12-24 修正惩罚机制挂错阶段）：

    退回 kind=penalty 中全部为"未成交/拦截"类 flags（correction_*/no_evidence_id）的扣款——
    这些是审查 blocked|revise / 缺 evidence_id / 覆盖不足 / 一致性门禁拦截（未实际开仓）被误扣；
    恢复余额，清除由此产生的负余额债务/利息，写修正日志。

    已成交后违规的 penalty（flags 含 counter_trend_no_sl_tp / low_consistency 且已成交）不冲正。
    返回 {"refunded", "count", "items":[{id,ts,amount,flags}]}。
    """
    conn = _conn()
    rows = conn.execute(
        "SELECT id,ts,total_cost,flags FROM trade_costs WHERE account_id=? AND kind='penalty' ORDER BY id",
        (account_id,)).fetchall()
    refund = []
    for r in rows:
        try:
            fl = set(json.loads(r["flags"] or "[]"))
        except Exception:
            fl = set()
        if fl and fl.issubset(_REJECT_FLAGS):
            refund.append({"id": r["id"], "ts": r["ts"], "amount": float(r["total_cost"] or 0),
                           "flags": r["flags"]})
    total = sum(x["amount"] for x in refund)
    row = conn.execute("SELECT cash,debt_principal,accrued_interest FROM accounts WHERE id=?",
                       (account_id,)).fetchone()
    if total <= 0 or not row:
        conn.close()
        return {"refunded": 0.0, "count": 0, "items": []}
    cash_before = float(row["cash"] or 0.0)
    cash_after = cash_before + total
    conn.execute(
        "UPDATE accounts SET cash=?, debt_principal=0, accrued_interest=0, "
        "last_interest_ts=NULL, neg_since=NULL WHERE id=?", (cash_after, account_id))
    conn.commit()
    log_event(account_id, "correction", {"action": "refund_unfilled_penalties",
                                          "count": len(refund), "total": total, "items": refund,
                                          "balance_before": cash_before, "balance_after": cash_after,
                                          "note": "冲正未成交罚金（惩罚机制挂错阶段修正）"})
    conn.close()
    return {"refunded": total, "count": len(refund), "items": refund}


def _get_account_row(account_id):
    """读 accounts 行（row_factory=Row）。查不到返回 None。"""
    conn = _conn()
    try:
        return conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    finally:
        conn.close()


def _record_debt_event(account_id, kind, amount=0.0, interest_paid=0.0,
                       principal_paid=0.0, balance_after=0.0, reason=""):
    """写 debt_events 明细（可追溯）。"""
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO debt_events(account_id, ts, kind, amount, interest_paid, "
            "principal_paid, balance_after, reason) VALUES(?,?,?,?,?,?,?,?)",
            (account_id, _now(), kind, amount, interest_paid, principal_paid,
             balance_after, reason))
        conn.commit()
    finally:
        conn.close()


def _settle_interest(account_id):
    """结算负资金利息（仅 high_pressure 且 cash<0）。fail-closed：rate 非法→默认；
    last_ts 缺失→created_at 起算；冻结后惩罚等级提至 0.1%/日。

    返回 {"settled","interest","accrued_interest","rate","elapsed_sec"[,reason]}。
    cash>=0 或非 high_pressure → 不累计。
    """
    row = _get_account_row(account_id)
    if not row:
        return {"settled": False, "reason": "no_account"}
    if row["mode"] != "high_pressure":
        return {"settled": False, "reason": "not_high_pressure"}
    cash = row["cash"] or 0.0
    if cash >= 0:
        return {"settled": False, "reason": "non_negative"}
    rate = row["debt_rate_daily"]
    try:
        rate = float(rate)
    except Exception:
        rate = None
    if not rate or rate <= 0:
        rate = _DEBT_RATE_DEFAULT
    if (row["frozen"] or 0):
        rate = max(rate, _DEBT_RATE_FROZEN)
    last_ts = _parse_ts(row["last_interest_ts"])
    if last_ts is None:
        last_ts = _parse_ts(row["created_at"]) or datetime.now()
    now = datetime.now()
    elapsed = max(0.0, (now - last_ts).total_seconds())
    interest = abs(cash) * rate * elapsed / 86400.0
    accrued = (row["accrued_interest"] or 0.0) + interest
    new_debt = max(row["debt_principal"] or 0.0, abs(cash))
    neg_since = row["neg_since"]
    if not neg_since:
        neg_since = _now()
    conn = _conn()
    try:
        conn.execute(
            "UPDATE accounts SET accrued_interest=?, last_interest_ts=?, debt_principal=?, "
            "neg_since=COALESCE(neg_since, ?) WHERE id=?",
            (accrued, _now(), new_debt, neg_since, account_id))
        conn.commit()
    finally:
        conn.close()
    if interest > 0:
        _record_debt_event(account_id, "interest", amount=round(interest, 6),
                           balance_after=round(accrued, 6), reason="accrued")
    return {"settled": True, "interest": round(interest, 6),
            "accrued_interest": round(accrued, 6), "rate": rate,
            "elapsed_sec": int(elapsed)}


def _check_freeze(account_id):
    """冻结判定：连续负资金≥24h 或 debt>初始资金×20%，任一先到 → frozen=1（只读）。

    返回 {"frozen","reason"}。非 high_pressure → 不冻结。
    """
    row = _get_account_row(account_id)
    if not row:
        return {"frozen": False, "reason": "no_account"}
    if row["mode"] != "high_pressure":
        return {"frozen": False, "reason": "not_high_pressure"}
    if (row["frozen"] or 0):
        return {"frozen": True, "reason": row["freeze_reason"] or "frozen"}
    cash = row["cash"] or 0.0
    debt = row["debt_principal"] or 0.0
    neg_since = _parse_ts(row["neg_since"])
    reason = ""
    frozen = False
    if neg_since is not None:
        elapsed_h = (datetime.now() - neg_since).total_seconds() / 3600.0
        if elapsed_h >= _FREEZE_HOURS:
            frozen = True
            reason = "negative_balance_24h"
    if not frozen and debt > (row["initial_capital"] or 0.0) * _FREEZE_DEBT_RATIO:
        frozen = True
        reason = "debt_over_20pct"
    if frozen:
        conn = _conn()
        try:
            conn.execute("UPDATE accounts SET frozen=1, frozen_at=?, freeze_reason=? WHERE id=?",
                         (_now(), reason, account_id))
            conn.commit()
        finally:
            conn.close()
        _record_debt_event(account_id, "freeze", amount=round(debt, 6),
                           balance_after=round(cash, 6), reason=reason)
        log_event(account_id, "freeze", {"reason": reason, "debt_principal": debt,
                                          "cash": cash, "frozen_at": _now()})
    return {"frozen": frozen, "reason": reason}


def _apply_cost_math(amount, flags, cash_before):
    """惩罚倍率 + 成本核算（纯计算，typed code）。返回 (mult, total, cash)。"""
    mult = 1.0
    for f in flags:
        mult += _FLAG_PENALTY.get(f, 0.0)
    mult = min(_PENALTY_MAX_MULTIPLIER, mult)
    total = round(float(amount or 0.0) * mult, 6)
    cash = round(cash_before - total, 6)
    return mult, total, cash


def _apply_cost_update_account(conn, account_id, cash, debt, neg_since):
    """更新账户现金/债务（cash<0 记 neg_since；>=0 清债）。返回更新后 debt。"""
    if cash < 0:
        debt = max(debt, abs(cash))
        if not neg_since:
            conn.execute("UPDATE accounts SET cash=?, debt_principal=?, neg_since=? WHERE id=?",
                         (cash, debt, _now(), account_id))
        else:
            conn.execute("UPDATE accounts SET cash=?, debt_principal=? WHERE id=?",
                         (cash, debt, account_id))
    else:
        conn.execute(
            "UPDATE accounts SET cash=?, debt_principal=0, accrued_interest=0, "
            "last_interest_ts=NULL, neg_since=NULL WHERE id=?",
            (cash, account_id))
    return debt


def _apply_cost_insert_cost(conn, account_id, kind, amount, mult, total, cash, debt, flags, reason):
    """写 trade_costs 明细（可追溯）。"""
    conn.execute(
        "INSERT INTO trade_costs(account_id, ts, kind, base_cost, penalty_multiplier, "
        "total_cost, balance_after, debt_after, flags, reason) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (account_id, _now(), kind, round(float(amount or 0.0), 6), mult, total,
         cash, debt, json.dumps(flags, ensure_ascii=False) if flags else "",
         reason))


def _apply_cost_finalize(account_id, cash, total, debt, amount, mult, kind, flags, reason):
    """债务/日志/冻结收尾（记账明细 + 冻结判定）。"""
    _record_debt_event(account_id, "incur" if cash < 0 else "clear", amount=total,
                       balance_after=cash, reason=reason or kind)
    log_event(account_id, "cost", {"kind": kind, "base_cost": amount, "multiplier": mult,
                                   "total_cost": total, "balance_after": cash,
                                   "debt_after": debt, "flags": flags, "reason": reason})
    _check_freeze(account_id)


def apply_cost(account_id, amount, flags=None, kind="penalty", reason=""):
    """统一扣款入口（高压轨）。允许扣成负；明细写 trade_costs。

    amount: 基础摩擦税（如 0.1%×名义价值，可配）；flags: 惩罚标签列表。
    倍率 = min(3.0, 1.0 + Σ FLAG_PENALTY[f])；total = amount × 倍率；cash -= total。
    cash<0 → 触发债务（debt_principal 跟踪 + neg_since）；cash>=0 → 债务清零停止计息。
    unlimited 轨不扣费（skipped=True）。fail-closed：查不到账户 → blocked。
    返回 {"base_cost","penalty_multiplier","total_cost","balance_after","debt_after"[,"skipped"][,"status"]}。
    """
    row = _get_account_row(account_id)
    if not row:
        return {"status": "blocked", "reason": "no_account"}
    if row["mode"] != "high_pressure":
        return {"base_cost": 0.0, "penalty_multiplier": 1.0, "total_cost": 0.0,
                "balance_after": round(row["cash"] or 0.0, 6), "debt_after": 0.0,
                "skipped": True}
    flags = flags or []
    mult, total, cash = _apply_cost_math(amount, flags, row["cash"] or 0.0)
    debt = row["debt_principal"] or 0.0
    neg_since = row["neg_since"]
    conn = _conn()
    try:
        debt = _apply_cost_update_account(conn, account_id, cash, debt, neg_since)
        conn.commit()
    finally:
        conn.close()
    conn = _conn()
    try:
        _apply_cost_insert_cost(conn, account_id, kind, amount, mult, total, cash, debt, flags, reason)
        conn.commit()
    finally:
        conn.close()
    _apply_cost_finalize(account_id, cash, total, debt, amount, mult, kind, flags, reason)
    return {"base_cost": round(float(amount or 0.0), 6), "penalty_multiplier": mult,
            "total_cost": total, "balance_after": cash, "debt_after": debt}


def _repay_allocation(proceeds, interest, principal):
    """先息后本分配（纯函数）：从 proceeds 先抵 interest 再抵 principal。

    返回 (interest_paid, principal_paid, remain)。proceeds<=0 → 全零。
    """
    proceeds = max(0.0, float(proceeds or 0.0))
    interest = max(0.0, float(interest or 0.0))
    principal = max(0.0, float(principal or 0.0))
    pay_i = min(interest, proceeds)
    remain = proceeds - pay_i
    pay_p = min(principal, remain)
    remain -= pay_p
    return pay_i, pay_p, remain


def _apply_close_proceeds(account_id, proceeds):
    """平仓盈利/入金还款：先还利息再还本金，余下进 cash。仅 high_pressure。

    proceeds: 可用于还款的金额（如 close 的 pnl>0 / 外部入金）。
    记账（typed code）：pay_i 抵利息、pay_p 抵本金（减少 debt_principal，即减少负 cash 的
    名义敞口）、remain 进 cash；cash>=0 时债务清零停止计息。
    返回 {"interest_paid","principal_paid","remain","cash_after","cleared"}。
    proceeds<=0 或非 high_pressure → 不还款（remain=proceeds 原样返回）。
    """
    row = _get_account_row(account_id)
    if not row or row["mode"] != "high_pressure":
        return {"interest_paid": 0.0, "principal_paid": 0.0,
                "remain": float(proceeds or 0.0), "cash_after": (row["cash"] if row else 0.0),
                "cleared": False}
    if not proceeds or proceeds <= 0:
        return {"interest_paid": 0.0, "principal_paid": 0.0,
                "remain": float(proceeds or 0.0), "cash_after": round(row["cash"] or 0.0, 6),
                "cleared": (row["cash"] or 0.0) >= 0}
    interest = row["accrued_interest"] or 0.0
    principal = row["debt_principal"] or 0.0
    pay_i, pay_p, remain = _repay_allocation(proceeds, interest, principal)
    # cash 变动：proceeds 全额入账，先扣已付利息（pay_i），本金偿还不改变现金
    # （-cash 即负名义敞口，减少 debt_principal 即清偿该部分）→ 余下进 cash。
    new_cash = round((row["cash"] or 0.0) + proceeds - pay_i, 6)
    new_int = round(interest - pay_i, 6)
    new_pri = round(principal - pay_p, 6)
    cleared = new_cash >= 0
    conn = _conn()
    try:
        if cleared:
            conn.execute(
                "UPDATE accounts SET cash=?, accrued_interest=0, debt_principal=0, "
                "last_interest_ts=NULL, neg_since=NULL WHERE id=?",
                (new_cash, account_id))
        else:
            # 仍未还清：debt_principal 跟踪当前负敞口（abs(cash)），利息减已付
            conn.execute(
                "UPDATE accounts SET cash=?, accrued_interest=?, debt_principal=?, "
                "last_interest_ts=?, neg_since=COALESCE(neg_since, ?) WHERE id=?",
                (new_cash, new_int, max(0.0, abs(new_cash)), _now(), _now(), account_id))
        conn.commit()
    finally:
        conn.close()
    if pay_i > 0:
        _record_debt_event(account_id, "repay_interest", amount=pay_i,
                           interest_paid=pay_i, balance_after=new_int,
                           reason="close_proceeds")
    if pay_p > 0:
        _record_debt_event(account_id, "repay_principal", amount=pay_p,
                           principal_paid=pay_p, balance_after=new_pri,
                           reason="close_proceeds")
    if cleared:
        _record_debt_event(account_id, "clear", amount=remain,
                           balance_after=0.0, reason="close_proceeds_cleared")
    return {"interest_paid": round(pay_i, 6), "principal_paid": round(pay_p, 6),
            "remain": round(remain, 6), "cash_after": new_cash, "cleared": cleared}


def unfreeze_account(account_id, review_json):
    """人工解冻：需复盘 JSON（含 review_verdict/debt_plan），typed code 校验。

    非法/无复盘 → blocked（不自动解冻）。成功 → frozen=0 + log_event("unfreeze")。
    """
    if isinstance(review_json, str):
        try:
            review = json.loads(review_json)
        except Exception as e:
            return {"status": "blocked", "reason": "invalid_review:非法 JSON: %s" % e}
    elif isinstance(review_json, dict):
        review = review_json
    else:
        return {"status": "blocked", "reason": "invalid_review:review_json 必须为对象或 JSON 字符串"}
    if not (review.get("review_verdict") and review.get("debt_plan")):
        return {"status": "blocked", "reason": "invalid_review:缺少 review_verdict/debt_plan"}
    row = _get_account_row(account_id)
    if not row:
        return {"status": "blocked", "reason": "no_account"}
    conn = _conn()
    try:
        conn.execute("UPDATE accounts SET frozen=0, frozen_at=NULL, freeze_reason=NULL WHERE id=?",
                     (account_id,))
        conn.commit()
    finally:
        conn.close()
    _record_debt_event(account_id, "unfreeze", amount=0.0,
                       balance_after=round(row["cash"] or 0.0, 6),
                       reason="manual_review")
    log_event(account_id, "unfreeze", {"review_verdict": review.get("review_verdict"),
                                        "debt_plan": review.get("debt_plan")})
    return {"status": "ok"}


def settle_all_active():
    """后台定时结算：遍历全部未结束的 high_pressure 账户，结算利息 + 冻结判定。

    供后台线程每 ≤1 小时调用一次（_settle_interest 幂等，重复调用安全）。
    返回 {"settled": n, "accounts": [account_id,...]}。
    """
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id FROM accounts WHERE status='open' AND mode='high_pressure'").fetchall()
    finally:
        conn.close()
    ids = [r["id"] for r in rows]
    for aid in ids:
        try:
            _settle_interest(aid)
            _check_freeze(aid)
            # BUG-4：周期触发完整风控（逐笔 SL/TP + 账户级强平/止盈/deadline）。
            # 此前 check_round 仅在开/平仓时调用，TP 价格穿越不自动平仓；
            # 30 分钟周期捕获（deps._capture_loop）现在也触发，修复“TP 未自动平仓”。
            check_round(aid)
        except Exception:
            pass
    return {"settled": len(ids), "accounts": ids}


def get_account_debt(account_id):
    """只读：高压轨债务/冻结快照（供 MCP/页面展示）。

    返回 {"status","cash","debt_principal","accrued_interest","neg_since","frozen","freeze_reason","freeze_at"}。
    查不到账户 → blocked（fail-closed）。
    """
    row = _get_account_row(account_id)
    if not row:
        return {"status": "blocked", "reason": "no_account"}
    return {"status": "ok", "account_id": account_id, "mode": row["mode"],
            "cash": round(row["cash"] or 0.0, 6),
            "debt_principal": round(row["debt_principal"] or 0.0, 6),
            "accrued_interest": round(row["accrued_interest"] or 0.0, 6),
            "neg_since": row["neg_since"],
            "frozen": bool(row["frozen"]),
            "frozen_at": row["frozen_at"],
            "freeze_reason": row["freeze_reason"]}


def _validate_graph(graph):
    """校验微图 JSON 结构（typed code，fail-closed）。合法返回 None，非法返回原因字符串。"""
    if not isinstance(graph, dict):
        return "graph 必须为 JSON 对象"
    if not (graph.get("trigger_event") and isinstance(graph.get("trigger_event"), str)):
        return "缺少非空 trigger_event"
    chain = graph.get("transmission_chain")
    if not isinstance(chain, list) or not chain:
        return "transmission_chain 必须为非空列表"
    for i, item in enumerate(chain):
        if not isinstance(item, dict):
            return "transmission_chain[%d] 必须为对象" % i
        if not (item.get("node") and item.get("relation") and item.get("target")):
            return "transmission_chain[%d] 需含 node/relation/target" % i
    if not (graph.get("core_lesson") and isinstance(graph.get("core_lesson"), str)):
        return "缺少非空 core_lesson"
    return None


def save_experience_graph(event_title, graph_json):
    """保存经验微图（模拟盘复盘）。graph_json 可为 dict 或 JSON 字符串。

    校验失败（非法 JSON / 缺字段）→ blocked invalid_graph:<原因>，不写入、不静默。
    成功 → {"status":"ok","id":...}。仅 ReflectionAgent / 每日复盘 / 决策链调用。
    """
    if not (event_title and isinstance(event_title, str) and event_title.strip()):
        return {"status": "blocked", "reason": "invalid_graph:缺少 event_title"}
    if isinstance(graph_json, str):
        try:
            graph = json.loads(graph_json)
        except Exception as e:
            return {"status": "blocked", "reason": "invalid_graph:graph_json 非法 JSON: %s" % e}
    elif isinstance(graph_json, dict):
        graph = graph_json
    else:
        return {"status": "blocked", "reason": "invalid_graph:graph_json 必须为对象或 JSON 字符串"}
    err = _validate_graph(graph)
    if err:
        return {"status": "blocked", "reason": "invalid_graph:%s" % err}
    conn = _conn()
    try:
        cur = conn.execute("INSERT INTO experience_graphs(event_title, graph_json, created_at) VALUES(?,?,?)",
                           (event_title, json.dumps(graph, ensure_ascii=False), _now()))
        conn.commit()
        return {"status": "ok", "id": cur.lastrowid}
    finally:
        conn.close()


def get_relevant_graphs(keyword, limit=10):
    """按关键词检索经验微图（大小写不敏感，event_title / graph_json LIKE）。

    空关键词 → blocked；无命中 → {"status":"ok","graphs":[]}（不编造图谱）。
    按 created_at 倒序返回 [{id,event_title,graph_json,created_at}]。
    """
    if not (keyword and isinstance(keyword, str) and keyword.strip()):
        return {"status": "blocked", "reason": "invalid_keyword"}
    try:
        limit = int(limit or 10)
    except Exception:
        limit = 10
    if limit < 1:
        limit = 10
    like = "%" + keyword.strip() + "%"
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT id,event_title,graph_json,created_at FROM experience_graphs "
            "WHERE event_title LIKE ? OR graph_json LIKE ? COLLATE NOCASE "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (like, like, limit)).fetchall()
        graphs = [{"id": r["id"], "event_title": r["event_title"],
                   "graph_json": r["graph_json"], "created_at": r["created_at"]} for r in rows]
        return {"status": "ok", "graphs": graphs}
    finally:
        conn.close()


def list_experience_graphs(limit=50):
    """最近经验图谱（只读，无关键词过滤）：供 /trade-journal 页面与每日复盘日期判断。"""
    try:
        limit = int(limit or 50)
    except Exception:
        limit = 50
    if limit < 1:
        limit = 50
    conn = _conn()
    try:
        rows = conn.execute("SELECT id,event_title,graph_json,created_at FROM experience_graphs "
                            "ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return {"status": "ok", "graphs": [{"id": r["id"], "event_title": r["event_title"],
                                            "graph_json": r["graph_json"],
                                            "created_at": r["created_at"]} for r in rows]}
    finally:
        conn.close()


# ---------------- MC 预测存档 / 事后校准（T32） ----------------
def save_mc_prediction(asset, days, result, ts=None):
    """MC 推演存档（每次 ok 落库，供事后回填 actual_price 与校准对比）。

    result 需含 current_price/p5/p50/p95/probability_up（缺项 fail-closed 不写）。
    """
    if not (asset and isinstance(asset, str) and asset.strip()):
        return {"status": "blocked", "reason": "missing_asset"}
    try:
        days = int(days)
    except Exception:
        return {"status": "blocked", "reason": "invalid_days"}
    r = result or {}
    vals = {"price": r.get("current_price"), "p5": r.get("p5"),
            "p50": r.get("p50"), "p95": r.get("p95"),
            "prob_up": r.get("probability_up")}
    if any(v is None for v in vals.values()):
        return {"status": "blocked", "reason": "incomplete_prediction"}
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO mc_predictions(asset,ts,days,current_price,p5,p50,p95,prob_up,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (asset.strip(), float(ts or time.time()), days,
             float(vals["price"]), float(vals["p5"]), float(vals["p50"]),
             float(vals["p95"]), float(vals["prob_up"]), _now()))
        conn.commit()
        return {"status": "ok", "id": cur.lastrowid}
    finally:
        conn.close()


def backfill_mc_predictions(limit=50):
    """回填已到期的 MC 预测（elapsed>=days）：用该标的最新价作 actual_price（approx=1）。

    未到期跳过；取不到价跳过（fail-open，不估算）。返回 {filled, candidates}。
    """
    try:
        limit = int(limit)
    except Exception:
        limit = 50
    conn = _conn()
    try:
        rows = conn.execute("SELECT id, asset, ts, days FROM mc_predictions "
                            "WHERE actual_price IS NULL AND approx=0 ORDER BY ts DESC LIMIT ?",
                            (max(1, limit),)).fetchall()
    finally:
        conn.close()
    filled = 0
    if not rows:
        return {"status": "ok", "filled": 0, "candidates": 0}
    conn = _conn()
    try:
        for r in rows:
            elapsed = time.time() - float(r["ts"])
            if elapsed < float(r["days"]) * 86400:
                continue
            q = get_realtime_price(r["asset"])
            price = q[0] if q else None
            if not price or price <= 0:
                continue
            conn.execute("UPDATE mc_predictions SET actual_price=?, actual_ts=?, approx=1 "
                          "WHERE id=?", (float(price), time.time(), r["id"]))
            conn.commit()
            filled += 1
    finally:
        conn.close()
    return {"status": "ok", "filled": filled, "candidates": len(rows)}


def list_mc_predictions(limit=50):
    """最近 MC 预测存档（只读），含已回填的 actual_price；供校准对比与 /trade-journal。"""
    try:
        limit = int(limit)
    except Exception:
        limit = 50
    conn = _conn()
    try:
        rows = conn.execute("SELECT id,asset,ts,days,current_price,p5,p50,p95,prob_up,"  
                            "actual_price,actual_ts,approx,created_at FROM mc_predictions "
                            "ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return {"status": "ok", "predictions": [
            {"id": r["id"], "asset": r["asset"], "ts": r["ts"], "days": r["days"],
             "current_price": r["current_price"], "p5": r["p5"], "p50": r["p50"],
             "p95": r["p95"], "prob_up": r["prob_up"], "actual_price": r["actual_price"],
             "actual_ts": r["actual_ts"], "approx": bool(r["approx"]),
             "created_at": r["created_at"]} for r in rows]}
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
        from body.core.data_engine import tools_api as ta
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
                p = float(p)
                src = hit.get("type") or "equity"
                # T39② 多源一致性：场内股票/ETF 本地库价 vs 新浪实时价偏差 >1% 告警并标记源
                # （场外基金净值 vs 实时估值天然偏离，跳过；新浪价走 T37 60s TTL 缓存不打网络）
                if src in ("stock", "etf"):
                    try:
                        q = ta._sina_cn_quote(s)
                        if q and q[0]:
                            _dpct = abs(float(q[0]) - p) / p * 100
                            if _dpct > 1.0:
                                log.warning("价格分歧 %s: 本地库 %.3f vs 新浪 %.3f (+%.2f%%)",
                                            s, p, float(q[0]), _dpct)
                                src = "%s_diverged" % src
                    except Exception:
                        pass
                return (p, src)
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


def get_realtime_prices(symbols, limit=100):
    """批量取实时价（多标的入口，T39③）。

    逐个复用 get_realtime_price（单标的 TTL 缓存 + 本地库优先，命中不打网络），
    返回 [{symbol, price, source, ok}]；取不到价的 ok=False、price=None（不伪造）。
    """
    out = []
    for s in list(symbols or [])[:max(1, int(limit or 100))]:
        try:
            price, source = get_realtime_price(s)
        except Exception as e:
            price, source = None, "price_error:%s" % type(e).__name__
        out.append({"symbol": str(s), "price": price, "source": source,
                    "ok": bool(price and price > 0)})
    return out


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
    """按 id 读账户；不存在返回 None。"""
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
    """净值 = 现金 + Σ(保证金 + 浮动盈亏)。返回 dict；price_ok=False 表示有持仓取不到价（不据此强平）。

    高压轨：前置结算负资金利息 + 冻结判定（typed code，非 LLM）。
    """
    _settle_interest(account_id)
    _check_freeze(account_id)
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
                                "current_price": None, "pnl": None, "margin": pos["margin"],
                                "multiplier": pos["multiplier"]})
                continue
            pnl = _position_pnl(pos, price)
            pos_value += pos["margin"] + pnl
            details.append({"symbol": pos["symbol"], "id": pos["id"], "contract_type": _ct, "side": pos["side"],
                            "qty": pos["qty"], "entry_price": pos["entry_price"],
                            "current_price": price, "pnl": round(pnl, 2), "margin": pos["margin"],
                            "multiplier": pos["multiplier"], "source": src})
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
def _atr_price(symbol, price=None, period=14):
    """ATR(14) 近似：close × 14 日日波动 σ（无 intraday OHLC，以 1σ 日波动近似真实波幅）。

    样本不足/波动率不可达 → None（不阻塞开仓，该笔无逐笔 SL/TP）。
    """
    try:
        from body.core.data_engine import tools_api as _t
        v = json.loads(_t.quant_asset_volatility(str(symbol), window=int(period)))
    except Exception:
        v = {}
    if not isinstance(v, dict) or v.get("status") != "ok":
        return None
    vol = v.get("volatility")
    if not isinstance(vol, (int, float)) or vol <= 0:
        return None
    px = price if isinstance(price, (int, float)) and price > 0 else None
    if px is None:
        px, _s = get_realtime_price(symbol)
    if not px or px <= 0:
        return None
    return px * vol


def compute_position_sizing(prob_up, vol, entry, sl, equity, multiplier=1.0,
                            risk_budget=0.02, kelly_cap=0.25, base_vol=0.015):
    """T52 概率加权仓位（凯利 + 波动缩放 + 风险预算），纯函数 typed code，fail-closed。

    prob_up/vol/entry/equity 任一缺失或非法 → blocked（不伪造 qty）。
    凯利 f=2·prob_up−1 clamp [0,kelly_cap]（四分之一凯利上限）；波动高于基线 base_vol → 减仓；
    单笔风险 ≤ risk_budget×equity（以 |entry−sl|×qty×multiplier 计，sl 缺失时仅凯利）。
    """
    try:
        p = float(prob_up); v = float(vol); e = float(entry); eq = float(equity)
        m = float(multiplier or 1.0)
        rb = float(risk_budget or 0.02); cap = float(kelly_cap or 0.25); bv = float(base_vol or 0.015)
    except (TypeError, ValueError):
        return {"status": "blocked", "reason": "invalid_input"}
    if p <= 0 or p >= 1 or v <= 0 or e <= 0 or eq <= 0 or m <= 0:
        return {"status": "blocked", "reason": "invalid_input"}
    kelly = max(0.0, min(2.0 * p - 1.0, cap))
    vol_scale = min(1.0, bv / v)
    frac = kelly * vol_scale
    if frac <= 0:
        return {"status": "ok", "qty": 0.0, "kelly_frac": 0.0, "vol_scale": 0.0,
                "note": "prob_up 中性，仓位 0"}
    qty = frac * eq / (e * m)
    try:
        s = float(sl)
        risk_sl = abs(e - s)
    except (TypeError, ValueError):
        risk_sl = None
    if risk_sl and risk_sl > 0:
        qty = min(qty, rb * eq / (risk_sl * m))
    return {"status": "ok", "qty": round(qty, 6), "kelly_frac": round(kelly, 4),
            "vol_scale": round(vol_scale, 4), "note": "凯利+波动缩放+风险预算"}


def _open_precheck_account(account_id, acc, symbol):
    """高压轨开仓前账户级校验（冻结/拒单冷却/负资金）。返回 blocked 信封或 None。"""
    if acc["mode"] == "high_pressure":
        if acc.get("frozen"):
            log_event(account_id, "reject", {"action": "open", "symbol": symbol,
                                             "reason": "account_frozen",
                                             "freeze_reason": acc.get("freeze_reason")})
            return {"status": "blocked", "reason": "account_frozen",
                    "detail": {"freeze_reason": acc.get("freeze_reason"),
                               "note": "账户已冻结（只读），禁止新开仓"}}
        # 拒单冷却（禁开）：cooldown_until 未到 → 禁止新开仓（不扣余额，只记 reject）
        _cd = get_cooldown(account_id)
        if _cd > 0:
            log_event(account_id, "reject", {"action": "open", "symbol": symbol,
                                             "reason": "cooldown", "remain_sec": round(_cd, 0)})
            return {"status": "blocked", "reason": "cooldown",
                    "detail": {"remain_sec": round(_cd, 0),
                                "note": "拒单冷却期（禁开），期间禁止新开仓（不扣余额）"}}
        if (acc["cash"] or 0.0) < 0:
            log_event(account_id, "reject", {"action": "open", "symbol": symbol,
                                             "reason": "negative_balance_no_open",
                                             "cash": round(acc["cash"], 2),
                                             "debt": round(acc["debt_principal"] or 0.0, 2)})
            return {"status": "blocked", "reason": "negative_balance_no_open",
                    "detail": {"cash": round(acc["cash"], 2),
                                "debt_principal": round(acc["debt_principal"] or 0.0, 2),
                                "note": "负资金（现金<0）：禁止新开仓，只能平仓/还债"}}
    return None


def _open_resolve_sl_tp(account_id, side, sl_price, tp_price, price, symbol, qty):
    """T51 逐笔 SL/TP 解析 + ATR 补全。返回 (sl, tp, err)；err=blocked 信封或 None。"""
    sl = tp = None
    if sl_price is not None or tp_price is not None:
        try:
            sl = float(sl_price) if sl_price is not None else None
            tp = float(tp_price) if tp_price is not None else None
        except (TypeError, ValueError):
            return None, None, {"status": "blocked", "reason": "invalid_sl_tp",
                                "detail": {"note": "sl_price/tp_price 非法", "sl_price": sl_price, "tp_price": tp_price}}
        if side == "buy":
            if sl is not None and not (0 < sl < price):
                return None, None, {"status": "blocked", "reason": "invalid_sl_tp", "detail": {"sl": sl, "price": price}}
            if tp is not None and not (tp > price):
                return None, None, {"status": "blocked", "reason": "invalid_sl_tp", "detail": {"tp": tp, "price": price}}
        else:  # sell
            if sl is not None and not (sl > price):
                return None, None, {"status": "blocked", "reason": "invalid_sl_tp", "detail": {"sl": sl, "price": price}}
            if tp is not None and not (0 < tp < price):
                return None, None, {"status": "blocked", "reason": "invalid_sl_tp", "detail": {"tp": tp, "price": price}}
    _explicit = sl_price is not None or tp_price is not None
    if sl is None or tp is None:
        atr = _atr_price(symbol, price)
        if atr and atr > 0:
            if side == "buy":
                if sl is None: sl = price - 2 * atr
                if tp is None: tp = price + 3 * atr
            else:
                if sl is None: sl = price + 2 * atr
                if tp is None: tp = price - 3 * atr
        elif not _explicit:
            # T61：既未显式设 SL/TP 又 ATR 不可达（限流）→ 该笔无任何逐笔风控，
            # 违背「每笔必设 SL」硬规则 → fail-closed 拒开仓（显式给了 SL/TP 则照常，已有风控）。
            log_event(account_id, "reject", {"action": "open", "symbol": symbol, "side": side,
                                             "qty": qty, "reason": "no_atr",
                                             "note": "ATR 不可达且未显式设 SL/TP，该笔无逐笔风控"})
            return None, None, {"status": "blocked", "reason": "no_atr",
                                "detail": {"symbol": symbol, "side": side, "qty": qty,
                                           "note": "ATR 不可达且未显式设 SL/TP，该笔无逐笔风控，拒绝开仓（fail-closed）"}}
    return sl, tp, None


def _open_upsert_position(conn, account_id, symbol, side, qty, price, lev, multiplier, margin, sl, tp, asset_class):
    """同标的同向加仓（加权均价）或新建持仓。返回 (pos_id, opened_ts, existing_bool, ts)。"""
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
        conn.execute("UPDATE positions SET qty=?, entry_price=?, margin=?, leverage=?, sl_price=?, tp_price=? WHERE id=?",
                     (new_qty, new_entry, new_cost, lev,
                      ex["sl_price"] if sl is None else sl, ex["tp_price"] if tp is None else tp, ex["id"]))
        pos_id = ex["id"]
        opened_ts = ex["opened_at"]
    else:
        cur = conn.execute(
            "INSERT INTO positions(account_id, symbol, asset_class, side, qty, entry_price, leverage,"
            " multiplier, margin, status, opened_at, sl_price, tp_price) VALUES(?,?,?,?,?,?,?,?,?, 'open', ?, ?, ?)",
            (account_id, symbol.upper(), asset_class, side, qty, price, lev, multiplier, margin, ts, sl, tp))
        pos_id = cur.lastrowid
        opened_ts = ts
    return pos_id, opened_ts, bool(existing), ts


def open_position(account_id, symbol, side, qty, leverage=None, sl_price=None, tp_price=None):
    """开仓。返回 MCP 风格信封：ok / blocked(reason)。typed code 校验+核算。"""
    acc = get_account(account_id)
    if not acc:
        return {"status": "blocked", "reason": "account_not_found"}
    if acc["status"] != "open":
        return {"status": "blocked", "reason": "round_ended"}
    # 高压轨费用/惩罚：结算利息 + 冻结判定（仅 high_pressure 生效；unlimited 跳过）
    _settle_interest(account_id)
    _check_freeze(account_id)
    acc = get_account(account_id)  # 结算后重读（cash/debt 可能变化）
    _pre = _open_precheck_account(account_id, acc, symbol)
    if _pre is not None:
        return _pre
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
    # 覆盖所有市场（cn/us/hk）：src 形如 sina_<mkt>_cache_stale，统一拒绝陈旧缓存价。
    if src and src.endswith("_cache_stale"):
        log_event(account_id, "reject", {"action": "open", "symbol": symbol, "asset_class": asset_class,
                                         "reason": "stale_price", "price_source": src})
        return {"status": "blocked", "reason": "stale_price",
                "detail": {"symbol": symbol, "price_source": src,
                           "note": "价格来自旧缓存，拒绝以陈旧价开仓（防脏 entry_price）"}}
    # T51 逐笔 SL/TP：显式优先（决策信号带 sl_price/tp_price），未显式给的边按 ATR(14) 默认补全
    # （SL=入场±2×ATR、TP=入场±3×ATR，buy 减/加、sell 加/减）。显式传参需与 side 方向一致，
    # 非法 → blocked（fail-closed）。两都未给且 ATR 不可达 → sl/tp=None（该笔无逐笔风控，仅账户级强平）。
    sl, tp, _sl_tp_err = _open_resolve_sl_tp(account_id, side, sl_price, tp_price, price, symbol, qty)
    if _sl_tp_err is not None:
        return _sl_tp_err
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
    # 高压轨开仓摩擦税（typed code 计算并扣除；OPEN_FEE_RATE 可配，0=关闭）。
    # 扣费允许 cash 扣成负（后续禁止新开仓），不因此拒单；明细写 trade_costs。
    _fee_after = None
    if acc["mode"] == "high_pressure" and OPEN_FEE_RATE > 0:
        _fee = round(OPEN_FEE_RATE * notional, 6)
        _fee_after = apply_cost(account_id, _fee, kind="open_fee", reason="open_position")
    conn = _conn()
    try:
        pos_id, opened_ts, _merged, ts = _open_upsert_position(
            conn, account_id, symbol, side, qty, price, lev, multiplier, margin, sl, tp, asset_class)
        # 占用保证金从现金扣除（unlimited 也扣，可为负=透支）；开仓费已前置扣除
        base_cash = (_fee_after["balance_after"] if _fee_after is not None else acc["cash"])
        new_cash = base_cash - margin
        conn.execute("UPDATE accounts SET cash=? WHERE id=?", (new_cash, account_id))
        conn.execute("INSERT INTO trades(account_id, position_id, symbol, side, action, price, qty, pnl, created_at)"
                     " VALUES(?,?,?,?, 'open', ?, ?, NULL, ?)",
                     (account_id, pos_id, symbol.upper(), side, price, qty, ts))
        conn.commit()
        log_event(account_id, "mcp_call", {"action": "open_position", "position_id": pos_id,
                                           "symbol": symbol.upper(), "side": side, "qty": qty,
                                           "price": price, "price_source": src, "asset_class": asset_class,
                                           "multiplier": multiplier, "leverage": lev,
                                           "merged": _merged, "opened_at": opened_ts,
                                           "notional": round(notional, 2), "margin": round(margin, 2)})
    finally:
        conn.close()
    # 开仓后检查高压触发（强平/达标）
    risk = check_round(account_id)
    return {"status": "ok", "action": "open", "position_id": pos_id, "symbol": symbol.upper(),
            "side": side, "qty": qty, "price": price, "price_source": src,
            "asset_class": asset_class, "multiplier": multiplier, "leverage": lev,
            "notional": round(notional, 2), "margin": round(margin, 2),
            "sl_price": (round(sl, 4) if sl else None), "tp_price": (round(tp, 4) if tp else None),
            "risk": risk}


# ---------------- 平仓 ----------------
def close_position(account_id, position_id=None, symbol=None, side=None, close_all=False, qty=None, force=False, skip_check=False):
    """平仓。可按 position_id，或 symbol(+side)，或 close_all=True 全部平。

    qty 给定且小于持仓数量时为部分卖出（按持仓均价计已实现盈亏，仅减仓不关仓）。
    force=True：强制结算（绕过 market_closed 闭市守卫；仍要求可取到实时价，无价不结算）。
    用于异常恢复——已 ended 账户残留持仓强制平仓（用户明确要结算）。
    skip_check=True：平仓后不触发 check_round（提前结束用，避免 target_reached 覆盖记录）。
    """
    if position_id is None and not symbol and not close_all:
        return {"status": "blocked", "reason": "no_target_specified"}
    # 高压轨：结算利息 + 冻结判定。冻结时只读（仅 summary/detail 可读）；
    # force=True（强制结算/强平）例外，始终允许平仓（清风险不困仓）。
    if not force:
        _settle_interest(account_id)
        _check_freeze(account_id)
        _acc = get_account(account_id)
        if _acc and _acc["mode"] == "high_pressure" and _acc.get("frozen"):
            log_event(account_id, "reject", {"action": "close", "reason": "account_frozen",
                                             "freeze_reason": _acc.get("freeze_reason")})
            return {"status": "blocked", "reason": "account_frozen",
                    "detail": {"freeze_reason": _acc.get("freeze_reason"),
                               "note": "账户已冻结（只读），禁止平仓；仅可读 summary/detail，或 force 强制结算"}}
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
    results = [_close_one(account_id, pos, sell_qty, force) for pos in rows]
    # 平仓后检查高压触发（skip_check=True 提前结束/强制结算用，不触发自动判定）
    risk = check_round(account_id) if not skip_check else None
    ok = all(x["status"] == "ok" for x in results)
    return {"status": "ok" if ok else "partial", "closed": results, "risk": risk}


def _close_precheck(account_id, pos, force):
    """平仓前守卫（市场开闭市/实时价/陈旧价/脏 entry）。返回 (price, src, err)；err=blocked 信封或 None。"""
    # 市场开闭市（真实市场约束）：闭市不能平仓；force=True（强制结算）例外
    mst = mc.get_session(pos["symbol"])
    if not force and not mst["allow"]:
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "market_closed",
                                         "market": mst["market"], "session": mst["session"],
                                         "label": mst["label"], "next_open": mst["next_open_label"]})
        return None, None, {"status": "blocked", "reason": "market_closed", "position_id": pos["id"],
                "symbol": pos["symbol"], "detail": {"market": mst["market_label"],
                            "session": mst["session"], "label": mst["label"],
                            "next_open": mst["next_open_label"]}}
    price, src = get_realtime_price(pos["symbol"])
    if price is None:
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "no_quote", "price_source": src})
        return None, None, {"status": "blocked", "reason": "no_quote", "position_id": pos["id"], "symbol": pos["symbol"]}
    # T16 防脏统计：拒绝以陈旧缓存价平仓（与开仓同守卫，避免脏价污染 realized_pnl/win_rate）。
    if src and src.endswith("_cache_stale"):
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "stale_price", "price_source": src})
        return None, None, {"status": "blocked", "reason": "stale_price", "position_id": pos["id"], "symbol": pos["symbol"],
                "detail": {"price_source": src, "note": "价格来自旧缓存，拒绝以陈旧价平仓（防脏统计）"}}
    # T20：脏 entry_price 守卫——entry 与现价乖离超阈值即视为脏价，拒绝平仓防污染胜率统计。
    # force=True（强制结算）绕过：entry 为历史真实成交，现价真实，乖离大是趋势非脏价。
    _cls = pos.get("asset_class") or (classify(pos["symbol"]) or (None,))[0]
    _dev = abs(pos["entry_price"] - price) / price if price else 0.0
    if not force and _dev > ENTRY_DEV_LIMIT.get(_cls, 5.0):
        log_event(account_id, "reject", {"action": "close", "position_id": pos["id"],
                                         "symbol": pos["symbol"], "reason": "dirty_entry",
                                         "deviation": round(_dev, 2)})
        return None, None, {"status": "blocked", "reason": "dirty_entry", "position_id": pos["id"], "symbol": pos["symbol"],
                "detail": {"entry_price": pos["entry_price"], "current_price": price,
                           "deviation": round(_dev, 2),
                           "note": "entry_price 与现价乖离超阈值（脏价），拒绝平仓防污染胜率统计"}}
    return price, src, None


def _close_cash_plan(acc, close_cost, pnl):
    """平仓现金核算（typed code）：回补保证金 + 已实现盈亏；高压轨 pnl>0 先息后本还款。

    返回 (cash, pay_i, pay_p, new_int, new_pri, cleared)。
    """
    cash = (acc["cash"] or 0.0) + close_cost
    interest = acc["accrued_interest"] or 0.0
    principal = acc["debt_principal"] or 0.0
    pay_i = pay_p = 0.0
    if acc["mode"] == "high_pressure" and pnl > 0:
        pay_i, pay_p, _rem = _repay_allocation(pnl, interest, principal)
        cash += pnl - pay_i   # 全款入账，先扣利息；本金偿还不改变现金（减负敞口）
        new_int = max(0.0, interest - pay_i)
        new_pri = max(0.0, principal - pay_p)
    else:
        cash += pnl
        new_int = interest
        new_pri = principal
    cleared = cash >= 0
    if cleared:
        new_int = 0.0
        new_pri = 0.0
    return cash, pay_i, pay_p, new_int, new_pri, cleared


def _close_update_position(conn, pos, close_qty, close_cost, total_realized, partial, ts, price):
    """更新持仓：部分卖出减仓（保持 open）或全部平仓（status=closed）。"""
    if partial:
        conn.execute("UPDATE positions SET qty=?, margin=?, realized_pnl=? WHERE id=?",
                     (pos["qty"] - close_qty, pos["margin"] - close_cost, total_realized, pos["id"]))
    else:
        conn.execute("UPDATE positions SET status='closed', closed_at=?, close_price=?, realized_pnl=? WHERE id=?",
                     (ts, price, total_realized, pos["id"]))


def _close_update_account(conn, account_id, cash, new_int, new_pri, acc, ts, cleared):
    """更新账户现金/债务：清债 / 高压轨保留债务 / unlimited 仅改现金。"""
    if cleared:
        conn.execute("UPDATE accounts SET cash=?, accrued_interest=0, debt_principal=0, "
                     "last_interest_ts=NULL, neg_since=NULL WHERE id=?", (cash, account_id))
    elif acc["mode"] == "high_pressure":
        conn.execute("UPDATE accounts SET cash=?, accrued_interest=?, debt_principal=?, "
                     "last_interest_ts=?, neg_since=COALESCE(neg_since, ?) WHERE id=?",
                     (cash, new_int, new_pri, ts, ts, account_id))
    else:
        conn.execute("UPDATE accounts SET cash=? WHERE id=?", (cash, account_id))


def _close_insert_trade(conn, account_id, pos, price, close_qty, pnl, ts):
    """写平仓成交记录（可追溯）。"""
    conn.execute("INSERT INTO trades(account_id, position_id, symbol, side, action, price, qty, pnl, created_at)"
                 " VALUES(?,?,?,?, 'close', ?, ?, ?, ?)",
                 (account_id, pos["id"], pos["symbol"], pos["side"], price, close_qty, pnl, ts))


def _close_record_repay(account_id, acc, pnl, pay_i, pay_p, new_int, new_pri, cleared):
    """高压轨还款/清债明细（可追溯）：先息后本。"""
    if acc["mode"] == "high_pressure" and pnl > 0:
        if pay_i > 0:
            _record_debt_event(account_id, "repay_interest", amount=pay_i,
                               interest_paid=pay_i, balance_after=new_int, reason="close_proceeds")
        if pay_p > 0:
            _record_debt_event(account_id, "repay_principal", amount=pay_p,
                               principal_paid=pay_p, balance_after=new_pri, reason="close_proceeds")
        if cleared:
            _record_debt_event(account_id, "clear", amount=0.0, balance_after=0.0,
                               reason="close_proceeds_cleared")


def _close_one(account_id, pos, sell_qty=None, force=False):
    """平单笔：取现价→实现盈亏→现金回补(保证金+盈亏)→更新持仓/成交/胜率。

    sell_qty 给定且 < 持仓数量时部分卖出：按均价成本比例回补现金与已实现盈亏，
    剩余仓位保持 open（entry_price/杠杆/乘数不变）；卖完全部则关仓。
    force=True 绕过 market_closed（强制结算）；仍保留 no_quote / stale_price / dirty_entry 守卫
    （无价不结算，脏价仍拒，防统计污染）。
    """
    # 市场开闭市（真实市场约束）：闭市不能平仓；force=True（强制结算）例外
    price, src, _err = _close_precheck(account_id, pos, force)
    if _err is not None:
        return _err
    partial = (sell_qty is not None and 0 < sell_qty < pos["qty"])
    close_qty = sell_qty if partial else pos["qty"]
    ratio = close_qty / pos["qty"]
    close_cost = pos["margin"] * ratio
    pnl = _position_pnl(pos, price) * ratio
    prev_realized = pos.get("realized_pnl") or 0.0  # 之前部分卖出已落袋的累计
    total_realized = prev_realized + pnl
    # 高压轨平仓摩擦税（typed code 计算并扣除；OPEN_FEE_RATE 可配，0=关闭）
    acc = get_account(account_id)
    if acc["mode"] == "high_pressure" and OPEN_FEE_RATE > 0:
        _fee = round(OPEN_FEE_RATE * price * close_qty * pos["multiplier"], 6)
        apply_cost(account_id, _fee, kind="close_fee", reason="close_position")
        acc = get_account(account_id)  # 扣费后重读
    # 平仓现金核算（typed code）：回补保证金 + 已实现盈亏；
    # 高压轨 pnl>0 时先息后本还款（pay_i 抵利息、pay_p 抵本金、余进 cash），cash>=0 清债。
    cash, pay_i, pay_p, new_int, new_pri, cleared = _close_cash_plan(acc, close_cost, pnl)
    conn = _conn()
    try:
        ts = _now()
        _close_update_position(conn, pos, close_qty, close_cost, total_realized, partial, ts, price)
        _close_update_account(conn, account_id, cash, new_int, new_pri, acc, ts, cleared)
        _close_insert_trade(conn, account_id, pos, price, close_qty, pnl, ts)
        conn.commit()
        log_event(account_id, "mcp_call", {"action": "close_position", "position_id": pos["id"],
                                           "symbol": pos["symbol"], "side": pos["side"], "qty": close_qty,
                                           "partial": partial, "entry_price": pos["entry_price"],
                                           "close_price": price, "close_source": src,
                                           "realized_pnl": round(pnl, 2)})
    finally:
        conn.close()
    # 高压轨还款/清债明细（可追溯）：先息后本
    _close_record_repay(account_id, acc, pnl, pay_i, pay_p, new_int, new_pri, cleared)
    return {"status": "ok", "action": "close", "position_id": pos["id"], "symbol": pos["symbol"],
            "side": pos["side"], "qty": close_qty, "partial": partial,
            "entry_price": pos["entry_price"],
            "close_price": price, "realized_pnl": round(pnl, 2),
            "cash_after": round(cash, 6),
            "debt_after": round(new_pri, 6),
            "interest_paid": round(pay_i, 6), "principal_paid": round(pay_p, 6),
            "debt_cleared": bool(cleared)}


def force_close_all(account_id, reason):
    """强平全部持仓（高压触发）。force=True 绕过冻结/闭市守卫（清风险不困仓）。"""
    log_event(account_id, "risk", {"action": "force_close_all", "reason": reason})
    return close_position(account_id, close_all=True, force=True)


def early_close_round(account_id, force=False):
    """提前结束清空虚拟账户：强平全部持仓 + 结束本局（仅 open 状态，两种轨均可用）。

    无限轨本无「局」概念，提前结束同样把当前持仓全部按现价平掉、标记本段结束。
    force=True：强制结算（绕过闭市守卫），用于闭市时段用户明确要提前结束/异常恢复。
    """
    acc = get_account(account_id)
    if not acc:
        return {"status": "blocked", "reason": "account_not_found"}
    if acc["status"] != "open":
        return {"status": "blocked", "reason": "account_not_open"}
    # 平仓（skip_check：提前结束不触发自动 target_reached 判定，由 end_round 明确记录 early_close）
    closed = close_position(account_id, close_all=True, force=force, skip_check=True)
    # 防「账户 ended 但持仓残留」：平仓失败（闭市/无价/脏价）→ 不结束本局，明确报错
    if closed.get("status") != "ok":
        return {"status": "blocked", "reason": "close_failed",
                "detail": "提前结束平仓失败（%s）：持仓未清空，未结束本局；"
                          "闭市时段请用 force=true 强制结算" % closed.get("reason", "unknown"),
                "closed": closed.get("closed", [])}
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
# T51 重入保护：_check_position_stops 内 close_position → check_round → 本函数，防死循环
_STOP_CHECKING = False


def _check_one_position_stop(account_id, pos, moved, triggered):
    """单持仓 T51 触发判定 + T53 移动止损/保本。moved/triggered 传入列表，append 保持原位置。"""
    price, src = get_realtime_price(pos["symbol"])
    if price is None:
        return
    atr = _atr_price(pos["symbol"], price)
    cur_sl, cur_tp = pos.get("sl_price"), pos.get("tp_price")
    # T53 移动止损/保本（buy）：盈利≥max(5%入场, 1×ATR) 抬 SL 至保本；盈利≥1×ATR 按 0.5×ATR trailing
    if pos["side"] == "buy" and atr and atr > 0:
        entry = pos["entry_price"]
        new_sl = cur_sl
        if price - entry >= max(0.05 * entry, atr) and (new_sl is None or new_sl < entry):
            new_sl = entry  # 保本
        if price - entry >= atr and (new_sl is None or new_sl < price - 0.5 * atr):
            new_sl = price - 0.5 * atr
        if new_sl is not None and abs(new_sl - (cur_sl or 0)) > 1e-9:
            c2 = _conn()
            try:
                c2.execute("UPDATE positions SET sl_price=? WHERE id=?", (new_sl, pos["id"]))
                c2.commit()
                moved.append({"position_id": pos["id"], "symbol": pos["symbol"],
                              "sl_price": round(new_sl, 4)})
            finally:
                c2.close()
            cur_sl = new_sl
    # 触发判定（用移动后的 cur_sl）
    hit = None
    if pos["side"] == "buy":
        if cur_sl is not None and price <= cur_sl:
            hit = "stop_loss"
        elif cur_tp is not None and price >= cur_tp:
            hit = "take_profit"
    else:
        if cur_sl is not None and price >= cur_sl:
            hit = "stop_loss"
        elif cur_tp is not None and price <= cur_tp:
            hit = "take_profit"
    if hit:
        res = close_position(account_id, position_id=pos["id"])
        triggered.append({"position_id": pos["id"], "symbol": pos["symbol"], "side": pos["side"],
                          "hit": hit, "price": price, "sl_price": cur_sl, "tp_price": cur_tp,
                          "result": res.get("status")})
        log_event(account_id, "risk", {"action": "position_stop", "position_id": pos["id"],
                                       "symbol": pos["symbol"], "side": pos["side"], "hit": hit,
                                       "price": price, "sl_price": cur_sl, "tp_price": cur_tp})


def _check_position_stops(account_id):
    """T51 逐笔 SL/TP 检查 + T53 移动止损/保本（复用 close_position）。

    触发（buy: 价≤SL 或 ≥TP；sell: 价≥SL 或 ≤TP）即平仓；T53 仅 buy 侧抬 SL（保本 + 0.5×ATR trailing）。
    无价跳过（不据缺失数据强平，与 check_round price_ok 同理）；重入被 _STOP_CHECKING 拦截。
    """
    global _STOP_CHECKING
    if _STOP_CHECKING:
        return {"checked": False, "reason": "reentrant"}
    _STOP_CHECKING = True
    try:
        conn = _conn()
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM positions WHERE account_id=? AND status='open' "
            "AND (sl_price IS NOT NULL OR tp_price IS NOT NULL)", (account_id,)).fetchall()]
        conn.close()
        triggered, moved = [], []
        for pos in rows:
            _check_one_position_stop(account_id, pos, moved, triggered)
        return {"checked": True, "triggered": triggered, "moved": moved}
    finally:
        _STOP_CHECKING = False


def _claim_end(account_id):
    """原子认领结束：status open→ended（条件更新）。返回 True 表示本次认领成功（唯一结束者）。

    防高频/并发重复：第一个认领者执行 force_close_all + end_round；后续认领失败（已 ended）
    不重复，check_round 因 status != open 不再判定（循环停止）。
    """
    conn = _conn()
    try:
        cur = conn.execute("UPDATE accounts SET status='ended' WHERE id=? AND status='open'",
                           (account_id,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def check_round(account_id):
    """高压模式：净值 ≤0.8×初始 → 强平+结束(stop_loss)；净值 ≥盈利目标 → 结束(target_reached)。

    unlimited 不做止损强平。price_ok=False（有持仓取不到价）→ 跳过判断（不据缺失数据强平）。
    入口先做 T51 逐笔 SL/TP（触发即平仓），再账户级强平。
    """
    acc = get_account(account_id)
    if not acc or acc["status"] != "open":
        return {"checked": False, "reason": "no_open_account"}
    stops = _check_position_stops(account_id)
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
            if _claim_end(account_id):
                force_close_all(account_id, "deadline_reached: now >= %s" % dl)
                end_round(account_id, "deadline", "deadline %s reached" % dl)
            return {"checked": False, "reason": "already_ending", "triggered": "deadline",
                    "equity": equity, "deadline": dl}
        stop_line = initial * STOP_LOSS_RATIO
        if equity <= stop_line:
            if _claim_end(account_id):
                force_close_all(account_id, f"stop_loss: equity {equity} <= {stop_line}")
                end_round(account_id, "stop_loss", f"equity {equity} <= stop_line {stop_line}")
            return {"checked": False, "reason": "already_ending", "triggered": "stop_loss",
                    "equity": equity, "stop_line": stop_line}
        target = initial * (acc["profit_target_ratio"] or PROFIT_TARGET_RATIO)
        # target 是「利润额」目标（= 初始资金 × 比例）；用利润（净值−初始）而非净值本身比较，
        # 否则初始净值已 > 利润目标 → 开局即误触发达标。
        if equity - initial >= target:
            if _claim_end(account_id):
                force_close_all(account_id, f"take_profit: profit {round(equity - initial, 2)} >= target {target}")
                end_round(account_id, "target_reached",
                          f"profit {round(equity - initial, 2)} >= target {target}")
            return {"checked": False, "reason": "already_ending", "triggered": "target_reached",
                    "equity": equity, "target": target}
    return {"checked": True, "triggered": None, "equity": equity, "stops": stops}


def end_round(account_id, result, reason):
    """结束一局：accounts.status=ended，写 sim_runs 结果/胜率。

    幂等：sim_runs 已结束（无 ended_at IS NULL 行）→ 不重复写（防高频/并发重复）。
    """
    conn = _conn()
    try:
        # 幂等检查：sim_runs 已有结果（无 NULL 行）→ 已结束，不重复写
        r = conn.execute("SELECT 1 FROM sim_runs WHERE account_id=? AND ended_at IS NULL LIMIT 1",
                         (account_id,)).fetchone()
        if not r:
            return {"status": "blocked", "reason": "already_ended"}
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
        return {"status": "ok", "result": result, "reason": reason}
    finally:
        conn.close()


# ---------------- 只读汇总（供子 Agent / MCP / 页面）----------------
def _summary_realized(account_id):
    """已平仓累计 realized_pnl（可追溯）。"""
    conn = _conn()
    try:
        row = conn.execute("SELECT COALESCE(SUM(realized_pnl),0) s FROM positions "
                           "WHERE status='closed' AND account_id=?", (account_id,)).fetchone()
        return round(row["s"] or 0.0, 2)
    finally:
        conn.close()


def _summary_metrics(acc, eq):
    """账户指标核算（总盈亏/市值/浮盈/收益率/强平线余量）。返回 8 元组。"""
    total_pnl = eq["equity"] - acc["initial_capital"]
    # 口径修正：market_value=名义市值(Σ qty*现价*multiplier)；margin_pnl_value 保留旧口径(保证金占用+浮盈)
    nominal_value = round(sum((p.get("qty") or 0) * (p.get("current_price") or p.get("entry_price") or 0)
                              * (p.get("multiplier") or 1) for p in (eq.get("positions") or [])), 2)
    market_value = nominal_value
    margin_pnl_value = round(eq["equity"] - eq["cash"], 2)
    # unrealized_pnl 必须与 positions Σpnl 口径一致（原 total_pnl-realized 混入已平仓 margin/手续费）
    unrealized_pnl = round(eq["equity"] - eq["cash"] - eq["margin_total"], 2)
    ret_pct = round(total_pnl / acc["initial_capital"] * 100, 2)
    # T26②：距强平线余量 %（仅 high_pressure 有强平线）
    stop_line = round(acc["initial_capital"] * STOP_LOSS_RATIO, 2) if acc["mode"] == "high_pressure" else None
    near_stop_loss = (round((eq["equity"] - stop_line) / max(1.0, stop_line) * 100, 2)
                      if stop_line else None)
    return (total_pnl, nominal_value, market_value, margin_pnl_value,
            unrealized_pnl, ret_pct, stop_line, near_stop_loss)


def _summary_market_status(symbols):
    """市场时段 + 可交易性 + 统一北京时间（local_now_bj）。返回 (sessions, tradeable, local_now_bj)。"""
    try:
        sessions = mc.market_status(symbols)
    except Exception:
        sessions = []
    tradeable = any(bool(s.get("allow")) for s in sessions)
    # BUG-2：统一北京时间时序基准（account/事件/行情比对）。market_session 的
    # detail.local_now 为市场当地时区（美股=美东），不能当事件时序；local_now_bj 供统一比对。
    local_now_bj = None
    for _s in sessions:
        _bj = ((_s.get("detail") or {}).get("local_now_bj"))
        if _bj:
            local_now_bj = _bj
            break
    if local_now_bj is None:
        try:
            from zoneinfo import ZoneInfo
            local_now_bj = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S %a")
        except Exception:
            local_now_bj = datetime.now().strftime("%Y-%m-%d %H:%M:%S %a")
    return sessions, tradeable, local_now_bj


def account_summary(account_id):
    """账户概览：现金/持仓市值(保证金+浮盈亏)/净值/总盈亏/胜率/模式。"""
    acc = get_account(account_id)
    if not acc:
        return {"status": "blocked", "reason": "account_not_found"}
    eq = compute_equity(account_id)  # 内部已结算利息+冻结判定
    acc = get_account(account_id)  # 结算后重读（债务/冻结字段可能更新）
    wr = win_rate(account_id)
    realized = _summary_realized(account_id)
    total_pnl, nominal_value, market_value, margin_pnl_value, unrealized_pnl, ret_pct, stop_line, near_stop_loss = _summary_metrics(acc, eq)
    symbols = [p.get("symbol") for p in (eq.get("positions") or []) if p.get("symbol")]
    if not symbols:
        symbols = ["sh600519", "AAPL", "hk00700", "USDCNY=X"]  # 无持仓时给 cn/us/hk/fx 代表性市场
    sessions, tradeable, local_now_bj = _summary_market_status(symbols)
    return {"status": "ok", "account_id": account_id, "mode": acc["mode"],
            "leverage": acc["leverage"], "initial_capital": acc["initial_capital"],
            "profit_target_ratio": acc.get("profit_target_ratio"), "deadline": acc.get("deadline"),
            "cash": eq["cash"], "margin_total": eq["margin_total"],
            "market_value": market_value, "margin_pnl_value": margin_pnl_value,
            "nominal_value": nominal_value,
            "market_value_note": "market_value=名义市值(Σqty*现价*multiplier); margin_pnl_value=保证金占用+浮盈(旧口径)",
            "equity": eq["equity"],
            "total_pnl": round(total_pnl, 2), "realized_pnl": realized,
            "unrealized_pnl": unrealized_pnl,
            "total_return_pct": ret_pct, "pnl_pct": ret_pct,
            "win_rate": wr["win_rate"], "closed_count": wr["closed_count"], "wins": wr["wins"],
            "open_positions": len(eq["positions"]), "price_ok": eq["price_ok"],
            "stop_loss_line": round(acc["initial_capital"] * STOP_LOSS_RATIO, 2) if acc["mode"] == "high_pressure" else None,
            "profit_target": round(acc["initial_capital"] * (acc["profit_target_ratio"] or PROFIT_TARGET_RATIO), 2) if acc["mode"] == "high_pressure" else None,
            "near_stop_loss": near_stop_loss, "market_session": sessions, "tradeable": tradeable,
            "local_now_bj": local_now_bj, "timezone": "Asia/Shanghai",
            # 高压轨债务/冻结状态（typed code，可追溯）
            "debt_principal": round(acc.get("debt_principal") or 0.0, 6),
            "accrued_interest": round(acc.get("accrued_interest") or 0.0, 6),
            "neg_since": acc.get("neg_since"),
            "frozen": bool(acc.get("frozen")),
            "frozen_at": acc.get("frozen_at"),
            "freeze_reason": acc.get("freeze_reason")}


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
        p["return_pct_label"] = "保证金收益率"  # 术语修正：return_pct 是保证金收益率，非价格涨幅
        _d = 1 if p.get("side") == "buy" else -1
        if p.get("current_price") and p.get("entry_price"):
            p["price_change_pct"] = round((p["current_price"] - p["entry_price"])
                                          / p["entry_price"] * 100 * _d, 2)
        else:
            p["price_change_pct"] = None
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
    """按 id 读唤醒任务；不存在返回 None。"""
    conn = _conn()
    try:
        r = conn.execute("SELECT * FROM wake_tasks WHERE id=?", (task_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def list_wakes(status="pending", limit=50):
    """列唤醒任务（status 过滤 + limit，时间倒序）；status 空=全部。"""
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
            from body.external.webui.wake_engine import wake_poll_script
        except Exception:
            from body.external.webui.wake_engine import wake_poll_script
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
    """取消未触发唤醒任务；不存在 blocked(task_not_found)，已非 pending 返回 already。"""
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
