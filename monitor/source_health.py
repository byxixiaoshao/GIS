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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DB = os.path.join(ROOT, "data", "tools.db")

# 失败记录保留时长（秒）：超过则视为陈旧，不再告警（源可能已恢复但未再抓）。
STALE_SEC = 24 * 3600


def _conn(db_path=TOOLS_DB):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS source_health ("
        "source TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT, "
        "updated_at REAL)")
    return conn


def record(source, ok, reason=""):
    """登记一次抓取结果。ok=True 清除失败原因；ok=False 记录原因。绝不抛异常。"""
    if not source:
        return
    try:
        conn = _conn()
        try:
            conn.execute(
                "INSERT INTO source_health (source,status,reason,updated_at) "
                "VALUES (?,?,?,?) "
                "ON CONFLICT(source) DO UPDATE SET "
                "status=excluded.status, reason=excluded.reason, "
                "updated_at=excluded.updated_at",
                (str(source), "ok" if ok else "error",
                 "" if ok else str(reason)[:300], time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # 健康登记不得影响主流程
        log.debug("source_health.record 失败 %s: %s", source, e)


def snapshot(db_path=TOOLS_DB, stale_sec=STALE_SEC):
    """返回当前仍应告警的失败源：[{source,reason,age_sec}]（最新在前）。"""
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
