"""模拟交易引擎 · db 模块（trade_engine/ 包拆分，行为零改动）。"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from body.strategy.sim_trade.trade_config import load_trade_whitelist


log = logging.getLogger("trade_engine")

def _pkg():
    """经包查找：测试 monkeypatch te.X 时调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.trade_engine as _t
    return _t

HERE = os.path.dirname(os.path.abspath(__file__))  # body/strategy/sim_trade


_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))


DATA_DIR = os.path.join(_PROJECT_ROOT, "data")


TRADE_DB = os.path.join(DATA_DIR, "trade.db")



def _migrate_add_col(conn, table, col, ddl):
    """迁移：给 table 加列。并发 WAL 下两连接可能同时 ALTER → 'duplicate column name'
    瞬态（check-then-alter 竞态）。捕获该错误视为已迁移（幂等），其余错误上抛。"""
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as e:
        msg = str(e).lower()
        if 'duplicate column' in msg:
            return  # 另一连接已加列（并发迁移竞态），幂等成功
        raise


def _conn(db_path=None):
    """连接 trade.db（WAL + busy_timeout），建 schema；返回 sqlite3.Row 连接。"""
    db_path = db_path or _pkg().TRADE_DB
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=30000')
    _init_schema(conn)
    return conn

def _init_schema(conn):
    """建模拟盘核心表（accounts/positions/... + 索引），CREATE IF NOT EXISTS 幂等。"""
    conn.executescript("\n    CREATE TABLE IF NOT EXISTS accounts(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      mode TEXT NOT NULL,                -- unlimited | high_pressure\n      initial_capital REAL NOT NULL,\n      cash REAL NOT NULL,\n      leverage INTEGER,                  -- high_pressure 生效；unlimited 可空\n      profit_target_ratio REAL,          -- 高压盈利目标倍数（默认 1.2）\n      status TEXT NOT NULL DEFAULT 'open',  -- open | ended\n      created_at TEXT NOT NULL\n    );\n    CREATE TABLE IF NOT EXISTS positions(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      account_id INTEGER NOT NULL,\n      symbol TEXT NOT NULL,\n      asset_class TEXT NOT NULL,         -- fx | commodity | equity\n      side TEXT NOT NULL,                -- buy | sell\n      qty REAL NOT NULL,\n      entry_price REAL NOT NULL,\n      leverage INTEGER NOT NULL,\n      multiplier REAL NOT NULL,\n      margin REAL NOT NULL,              -- 占用保证金\n      status TEXT NOT NULL DEFAULT 'open',  -- open | closed\n      opened_at TEXT NOT NULL,\n      closed_at TEXT,\n      close_price REAL,\n      realized_pnl REAL,\n      sl_price REAL,                       -- 逐笔止损价（buy: 现价≤SL 触发 / sell: 现价≥SL 触发）\n      tp_price REAL                        -- 逐笔止盈价（buy: 现价≥TP 触发 / sell: 现价≤TP 触发）\n    );\n    CREATE TABLE IF NOT EXISTS trades(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      account_id INTEGER NOT NULL,\n      position_id INTEGER,\n      symbol TEXT NOT NULL,\n      side TEXT NOT NULL,\n      action TEXT NOT NULL,              -- open | close | force_close\n      price REAL NOT NULL,\n      qty REAL NOT NULL,\n      pnl REAL,                          -- 平仓时已实现盈亏\n      created_at TEXT NOT NULL\n    );\n    CREATE TABLE IF NOT EXISTS sim_runs(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      account_id INTEGER NOT NULL,\n      mode TEXT NOT NULL,\n      initial_capital REAL NOT NULL,\n      leverage INTEGER,\n      result TEXT,                       -- target_reached | stop_loss | manual | open\n      trigger_reason TEXT,\n      win_rate REAL,\n      closed_count INTEGER,\n      final_equity REAL,\n      started_at TEXT NOT NULL,\n      ended_at TEXT\n    );\n    CREATE TABLE IF NOT EXISTS events(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      account_id INTEGER,\n      ts TEXT NOT NULL,\n      kind TEXT NOT NULL,                -- intel | decision | mcp_call | reject | round | risk\n      detail TEXT NOT NULL               -- JSON（决策链：情报→决策→MCP 调用 / 拒绝原因）\n    );\n    CREATE TABLE IF NOT EXISTS wake_tasks(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      title TEXT,                        -- 唤醒任务标题（通知/列表展示）\n      instruction TEXT NOT NULL,         -- 唤醒后 AI 要执行的指令（自然语言）\n      trigger_at TEXT NOT NULL DEFAULT '',   -- 触发时间（%Y-%m-%d %H:%M:%S）；condition 任务为 ''\n      trigger_type TEXT NOT NULL DEFAULT 'time',  -- time | condition\n      condition TEXT,                    -- 可选：条件 JSON（condition 触发时判定）\n      poll_interval INTEGER DEFAULT 60,  -- condition 轮询间隔秒（relaunch 恢复用）\n      timeout_sec INTEGER DEFAULT 0,     -- condition 超时秒（0=不超时；relaunch 恢复用）\n      timeout_action TEXT DEFAULT 'silent',  -- condition 超时的行为：silent（不唤醒）| notify（超时也唤醒）\n      status TEXT NOT NULL DEFAULT 'pending',  -- pending | fired | cancelled\n      created_at TEXT NOT NULL,\n      fired_at TEXT\n    );\n    CREATE TABLE IF NOT EXISTS experience_graphs(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      event_title TEXT NOT NULL,\n      graph_json TEXT NOT NULL,          -- 标准 JSON（微图：trigger_event/transmission_chain/core_lesson/is_hard_rule）\n      created_at TEXT NOT NULL\n    );\n    CREATE INDEX IF NOT EXISTS idx_exp_graphs_created ON experience_graphs(created_at);\n    ")
    conn.executescript('\n    CREATE TABLE IF NOT EXISTS mc_predictions(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      asset TEXT NOT NULL,              -- 标的代码（GC=F 等）\n      ts REAL NOT NULL,                 -- 预测时点（epoch 秒）\n      days INTEGER NOT NULL,            -- 推演天数\n      current_price REAL, p5 REAL, p50 REAL, p95 REAL, prob_up REAL,\n      actual_price REAL, actual_ts REAL, approx INTEGER DEFAULT 0,  -- 回填（approx=1 为最新价近似）\n      created_at TEXT NOT NULL\n    );\n    CREATE INDEX IF NOT EXISTS idx_mc_pred_asset ON mc_predictions(asset, ts);\n    ')
    for table in ('accounts', 'sim_runs'):
        cols = {r[1] for r in conn.execute('PRAGMA table_info(%s)' % table)}
        if 'deadline' not in cols:
            _migrate_add_col(conn, table, 'deadline', 'ALTER TABLE %s ADD COLUMN deadline TEXT' % table)
    wcols = {r[1] for r in conn.execute('PRAGMA table_info(wake_tasks)')}
    if wcols and 'trigger_type' not in wcols:
        _migrate_add_col(conn, 'wake_tasks', 'trigger_type', "ALTER TABLE wake_tasks ADD COLUMN trigger_type TEXT NOT NULL DEFAULT 'time'")
    if wcols and 'poll_interval' not in wcols:
        _migrate_add_col(conn, 'wake_tasks', 'poll_interval', 'ALTER TABLE wake_tasks ADD COLUMN poll_interval INTEGER DEFAULT 60')
    if wcols and 'timeout_sec' not in wcols:
        _migrate_add_col(conn, 'wake_tasks', 'timeout_sec', 'ALTER TABLE wake_tasks ADD COLUMN timeout_sec INTEGER DEFAULT 0')
    if wcols and 'timeout_action' not in wcols:
        _migrate_add_col(conn, 'wake_tasks', 'timeout_action', "ALTER TABLE wake_tasks ADD COLUMN timeout_action TEXT DEFAULT 'silent'")
    pcols = {r[1] for r in conn.execute('PRAGMA table_info(positions)')}
    if pcols and 'sl_price' not in pcols:
        _migrate_add_col(conn, 'positions', 'sl_price', 'ALTER TABLE positions ADD COLUMN sl_price REAL')
    if pcols and 'tp_price' not in pcols:
        _migrate_add_col(conn, 'positions', 'tp_price', 'ALTER TABLE positions ADD COLUMN tp_price REAL')
    acols = {r[1] for r in conn.execute('PRAGMA table_info(accounts)')}
    if acols:
        if 'debt_principal' not in acols:
            _migrate_add_col(conn, 'accounts', 'debt_principal', 'ALTER TABLE accounts ADD COLUMN debt_principal REAL DEFAULT 0')
        if 'debt_rate_daily' not in acols:
            _migrate_add_col(conn, 'accounts', 'debt_rate_daily', 'ALTER TABLE accounts ADD COLUMN debt_rate_daily REAL DEFAULT 0.0005')
        if 'last_interest_ts' not in acols:
            _migrate_add_col(conn, 'accounts', 'last_interest_ts', 'ALTER TABLE accounts ADD COLUMN last_interest_ts TEXT')
        if 'accrued_interest' not in acols:
            _migrate_add_col(conn, 'accounts', 'accrued_interest', 'ALTER TABLE accounts ADD COLUMN accrued_interest REAL DEFAULT 0')
        if 'frozen' not in acols:
            _migrate_add_col(conn, 'accounts', 'frozen', 'ALTER TABLE accounts ADD COLUMN frozen INTEGER DEFAULT 0')
        if 'frozen_at' not in acols:
            _migrate_add_col(conn, 'accounts', 'frozen_at', 'ALTER TABLE accounts ADD COLUMN frozen_at TEXT')
        if 'freeze_reason' not in acols:
            _migrate_add_col(conn, 'accounts', 'freeze_reason', 'ALTER TABLE accounts ADD COLUMN freeze_reason TEXT')
        if 'neg_since' not in acols:
            _migrate_add_col(conn, 'accounts', 'neg_since', 'ALTER TABLE accounts ADD COLUMN neg_since TEXT')
        if 'credit_score' not in acols:
            _migrate_add_col(conn, 'accounts', 'credit_score', 'ALTER TABLE accounts ADD COLUMN credit_score REAL DEFAULT 100')
        if 'cooldown_until' not in acols:
            _migrate_add_col(conn, 'accounts', 'cooldown_until', 'ALTER TABLE accounts ADD COLUMN cooldown_until TEXT')
    conn.executescript('\n    CREATE TABLE IF NOT EXISTS trade_costs(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      account_id INTEGER NOT NULL,\n      ts TEXT NOT NULL,\n      kind TEXT NOT NULL,               -- open_fee | close_fee | penalty | freeze_fee\n      base_cost REAL NOT NULL,          -- 基础摩擦税（可 0）\n      penalty_multiplier REAL NOT NULL DEFAULT 1.0,\n      total_cost REAL NOT NULL,\n      balance_after REAL NOT NULL,\n      debt_after REAL NOT NULL,\n      flags TEXT,                       -- JSON 数组：惩罚标签\n      reason TEXT                       -- 触发原因（open/close/_correction_gate/_open_gates）\n    );\n    CREATE TABLE IF NOT EXISTS debt_events(\n      id INTEGER PRIMARY KEY AUTOINCREMENT,\n      account_id INTEGER NOT NULL,\n      ts TEXT NOT NULL,\n      kind TEXT NOT NULL,               -- incur | interest | repay_interest | repay_principal | freeze | unfreeze | clear\n      amount REAL NOT NULL DEFAULT 0,\n      interest_paid REAL NOT NULL DEFAULT 0,\n      principal_paid REAL NOT NULL DEFAULT 0,\n      balance_after REAL NOT NULL DEFAULT 0,\n      reason TEXT\n    );\n    ')

def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def _parse_ts(ts):
    """字符串时间 → datetime；解析失败返回 None。"""
    if not ts:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(ts, fmt)
        except Exception:
            continue
    return None

def _now_plus(seconds):
    return (datetime.now() + timedelta(seconds=seconds)).strftime('%Y-%m-%d %H:%M:%S')

def log_event(account_id, kind, detail):
    """写决策链/风控/拒绝事件（可追溯）。detail 为 dict。"""
    conn = _conn()
    try:
        conn.execute('INSERT INTO events(account_id, ts, kind, detail) VALUES(?,?,?,?)', (account_id, _now(), kind, json.dumps(detail, ensure_ascii=False, default=str)))
        conn.commit()
    finally:
        conn.close()

__all__ = ['_conn', '_init_schema', '_now', '_parse_ts', '_now_plus', 'log_event', 'HERE', '_PROJECT_ROOT', 'DATA_DIR', 'TRADE_DB']
