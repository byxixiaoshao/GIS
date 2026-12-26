"""数据源健康登记：记录每个信息源最近一次抓取的成功/失败，供 webui 标黄告警。

设计
- 状态落 tools.db.source_health（symbol=源名 唯一）。每源只保留最近一次结果，
  成功清空 reason，失败写 reason（超时/限流/404 等）。
- record() 尽力而为：绝不因健康登记失败影响主抓取流程（内部吞异常）。
- snapshot() 返回失败源列表，webui 渲染黄色告警条 + 受影响卡片标注。
"""
import logging
import os
import sqlite3
import time

log = logging.getLogger("source_health")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
# S7+ 拆库：source_health 为共享表，迁至 data/shared.db（原 data/tools.db）。
TOOLS_DB = os.path.join(ROOT, "data", "shared.db")

# 失败记录保留时长（秒）默认值：超过则视为陈旧，不再计入异常。实际值由
# config.yml 的 alerts.stale_sec 热覆盖。
STALE_SEC = 24 * 3600


def _stale_sec():
    """当前陈旧阈值（每次读取，改 config.yml 即生效）。"""
    from body.external.webui import server_config
    return server_config.get("alerts.stale_sec", STALE_SEC)


def _conn(db_path=TOOLS_DB):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS source_health ("
        "source TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT, "
        "updated_at REAL)")
    return conn


def record(source, ok, reason=""):
    """登记一次抓取结果。ok=True 清除失败原因；ok=False 记录原因。绝不抛异常。

    状态由 error 翻转为 ok 时，联动 alerts.resolve_source 向 WebUI 推一条「已恢复」通知——
    用户不需要翻日志就能知道被封/限流的源已经好了。
    """
    if not source:
        return
    src = str(source)
    prev = None
    try:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT status FROM source_health WHERE source=?", (src,)).fetchone()
            prev = row[0] if row else None
            conn.execute(
                "INSERT INTO source_health (source,status,reason,updated_at) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(source) DO UPDATE SET "
                "status=excluded.status, reason=excluded.reason, "
                "updated_at=excluded.updated_at",
                (src, "ok" if ok else "error",
                 "" if ok else str(reason)[:300], time.time()))
            conn.commit()
        finally:
            conn.close()
        if ok and prev == "error":
            from body.external.webui import alerts
            alerts.resolve_source(src, "抓取恢复正常")
    except Exception as e:  # 健康登记不得影响主流程
        log.debug("source_health.record 失败 %s: %s", source, e)


def snapshot(db_path=TOOLS_DB, stale_sec=None):
    """返回当前仍应告警的失败源：[{source,reason,age_sec}]（最新在前）。"""
    stale_sec = _stale_sec() if stale_sec is None else stale_sec
    try:
        conn = sqlite3.connect(db_path)
        try:
            now = time.time()
            rows = conn.execute(
                "SELECT source,reason,updated_at FROM source_health "
                "WHERE status='error' ORDER BY updated_at DESC").fetchall()
            out = []
            for src, reason, ts in rows:
                age = now - (ts or 0)
                if age <= stale_sec:
                    out.append({"source": src, "reason": reason or "不可达",
                                "age_sec": int(age)})
            return out
        finally:
            conn.close()
    except Exception as e:
        log.debug("source_health.snapshot 失败: %s", e)
        return []


def all_rows(db_path=TOOLS_DB):
    """返回全部源的健康记录（最新在前）：[{source,status,reason,updated_at,age_sec,stale}]。

    供数据源健康看板展示全部源（不只是失败源）；stale 表示超过保留期的陈旧记录。
    """
    try:
        conn = sqlite3.connect(db_path)
        stale_sec = _stale_sec()
        try:
            now = time.time()
            rows = conn.execute(
                "SELECT source,status,reason,updated_at FROM source_health "
                "ORDER BY (status='error') DESC, updated_at DESC").fetchall()
            out = []
            for src, status, reason, ts in rows:
                age = now - (ts or 0)
                out.append({
                    "source": src, "status": status, "reason": reason or "",
                    "updated_at": ts, "age_sec": int(age),
                    "stale": age > stale_sec})
            return out
        finally:
            conn.close()
    except Exception as e:
        log.debug("source_health.all_rows 失败: %s", e)
        return []


def counts(db_path=TOOLS_DB):
    """健康概览：{ok:n, error:n}。供仪表盘快速显示。"""
    try:
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT status,COUNT(*) FROM source_health GROUP BY status"
            ).fetchall()
            return {s: n for s, n in rows}
        finally:
            conn.close()
    except Exception:
        return {}


if __name__ == "__main__":
    import json
    print(json.dumps(snapshot(), ensure_ascii=False, indent=2))
    print("counts:", counts())
