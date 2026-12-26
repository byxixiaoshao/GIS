"""服务端异常告警通道：限流 / IP 封禁 / 抓取失败 → WebUI 弹通知。

守护进程（news_engine/analyzer/stock_engine/fund_engine）是独立进程，进程内状态无法
直达 WebUI。这里统一写 data/tools.db 的 alerts 表（WAL 并发安全），WebUI /api/alerts
轮询未确认告警并在页面弹 toast，用户确认后 ack、不再弹。

同 source+message 在 10 分钟内去重，避免守护进程每轮重复上报刷屏。
"""
import os
import sqlite3
import time

from . import server_config

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                       "data", "shared.db")

# 同 source+message 去重窗口（秒）默认值；实际值由 config.yml 的 alerts.dedup_window_sec 热覆盖
DEDUP_WINDOW = 600


def _dedup_window():
    """当前去重窗口（每次读取，改 config.yml 即生效，无需重启）。"""
    return server_config.get("alerts.dedup_window_sec", DEDUP_WINDOW)

_TABLE = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'warn',
    ack INTEGER NOT NULL DEFAULT 0,
    acked_at REAL
)
"""


def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(_TABLE)
    return conn


def hint(e, limit=60):
    """从异常文本取最后一行非空内容作告警摘要（如 YFRateLimitError），避免多行列表导致同因重复告警。"""
    lines = [ln.strip() for ln in str(e).splitlines() if ln.strip()]
    return (lines[-1][:limit] if lines else "")


def add_alert(source, message, level="warn"):
    """记一条告警并返回 True；同 source+message 处于去重窗口内则跳过返回 False。

    source: 来源模块名（如 stock_engine / news_engine / tools_api）
    message: 人类可读的异常描述（如「港股日K 腾讯 WAF 拦截(HTTP 501)」）
    level:   warn / error
    """
    message = str(message or "").strip()[:300]
    if not message:
        return False
    now = time.time()
    try:
        conn = _conn()
    except Exception:
        return False
    try:
        # 去重：窗口内同 source+message 未确认或已确认都不再重复弹
        row = conn.execute(
            "SELECT id, ts FROM alerts WHERE source=? AND message=? ORDER BY ts DESC LIMIT 1",
            (source, message)).fetchone()
        if row is not None and now - row["ts"] < _dedup_window():
            return False
        conn.execute(
            "INSERT INTO alerts (ts, source, message, level) VALUES (?,?,?,?)",
            (now, source, message, level))
        conn.commit()
        return True
    finally:
        conn.close()


def resolve_source(source, detail=""):
    """源恢复正常时调用：先确认该 source 全部未确认故障告警，再推一条 ok 级「已恢复」。

    不要求此前一定发过告警——不少源失败时只登记 source_health 而不发告警，
    但用户同样需要知道它已经好了。去重窗口适用，避免抖动源每轮重复推。
    """
    message = ("已恢复：" + (detail or "此前异常已消失"))[:300]
    now = time.time()
    try:
        conn = _conn()
    except Exception:
        return False
    try:
        row = conn.execute(
            "SELECT ts, level FROM alerts WHERE source=? AND ack=0 ORDER BY ts DESC LIMIT 1",
            (source,)).fetchone()
        # 窗口内已有「已恢复」通知则不重复推
        if row is not None and row["level"] == "ok" and now - row["ts"] < _dedup_window():
            return False
        conn.execute(
            "UPDATE alerts SET ack=1, acked_at=? WHERE source=? AND ack=0 AND level!='ok'",
            (now, source))
        conn.execute(
            "INSERT INTO alerts (ts, source, message, level) VALUES (?,?,?,?)",
            (now, source, message, "ok"))
        conn.commit()
        return True
    finally:
        conn.close()


def get_alerts(limit=50, include_ack=False):
    """返回告警列表（新→旧），默认只返回未确认的。"""
    conn = _conn()
    try:
        sql = ("SELECT id, ts, source, message, level, ack FROM alerts"
               + ("" if include_ack else " WHERE ack=0")
               + " ORDER BY ts DESC, id DESC LIMIT ?")
        return [dict(r) for r in conn.execute(sql, (limit,)).fetchall()]
    finally:
        conn.close()


def pending_count():
    """未确认告警总数（供健康看板统计；不受 get_alerts 的 limit 影响）。"""
    conn = _conn()
    try:
        return conn.execute("SELECT COUNT(*) FROM alerts WHERE ack=0").fetchone()[0]
    finally:
        conn.close()


def ack_alerts(ids=None):
    """确认告警：ids 为空则确认全部未确认项。返回确认条数。"""
    conn = _conn()
    try:
        now = time.time()
        if ids:
            ph = ",".join("?" for _ in ids)
            cur = conn.execute(
                "UPDATE alerts SET ack=1, acked_at=? WHERE ack=0 AND id IN (%s)" % ph,
                (now, *ids))
        else:
            cur = conn.execute(
                "UPDATE alerts SET ack=1, acked_at=? WHERE ack=0", (now,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()