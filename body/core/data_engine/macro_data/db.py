import os
import re
import sqlite3
import time
import logging
from body.utils import timeutil
from body.utils import apiconfig
from curl_cffi import requests as creq
log = logging.getLogger("macro_data")


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
DB_PATH = os.path.join(ROOT, "data", "macro.db")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
HTTP_TIMEOUT = 20
def get_conn(db_path=None):
    """打开 tools.db 并确保 macro_* 表存在（WAL + busy_timeout，与 tools_api 同约定）。
    db_path 默认调用时取模块变量（测试 monkeypatch DB_PATH 才能生效）。"""
    db_path = db_path or _pkg().DB_PATH
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS macro_series (
        series_id TEXT NOT NULL,
        date TEXT NOT NULL,
        value REAL,
        name TEXT,
        unit TEXT,
        source TEXT,
        updated_at TEXT,
        PRIMARY KEY (series_id, date)
    );
    CREATE TABLE IF NOT EXISTS macro_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_time TEXT,
        currency TEXT,
        impact TEXT,
        title TEXT,
        forecast TEXT,
        previous TEXT,
        source TEXT,
        created_at TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_macro_events_uniq
        ON macro_events(source, event_time, title);
    CREATE INDEX IF NOT EXISTS idx_macro_events_time ON macro_events(event_time);
    """)
    return conn


def _sh_row(source):
    """查 shared.db.source_health 单源行（节流时间戳用）。

    S7+ 拆库后 source_health 迁至 data/shared.db（source_health.TOOLS_DB）；
    此处直查 shared.db，勿用 macro.db（get_conn）——否则报 no such table: source_health。
    """
    try:
        import sqlite3 as _sq
        from body.external.webui import source_health as _sh
        c = _sq.connect(_sh.TOOLS_DB)
        c.row_factory = _sq.Row
        try:
            return c.execute(
                "SELECT source, status, updated_at FROM source_health WHERE source=?",
                (source,)).fetchone()
        finally:
            c.close()
    except Exception:
        return None


def _http_get(url, timeout=HTTP_TIMEOUT, retries=2):
    """curl_cffi 带 UA 拉取；直接 feedparser/裸 urllib 会被 403，必须伪装浏览器指纹。

    对瞬时连接失败（curl error 7 连接被 RST / 超时，FRED 等慢源出口时通时断）重试
    retries 次（指数退避 2s/4s）；HTTP 4xx/5xx（raise_for_status）不重试——那是确定性失败。
    """
    import time as _t
    last = None
    for attempt in range(retries + 1):
        try:
            r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                         timeout=timeout)
            r.raise_for_status()
            return r
        except Exception as e:
            # 仅对连接类瞬时错误重试；raise_for_status 的 HTTPStatusError 属确定性失败，直接抛
            msg = str(e).lower()
            transient = ("failed to connect" in msg or "connection" in msg
                         or "timed out" in msg or "timeout" in msg
                         or "curl: (7)" in msg or "curl: (28)" in msg)
            if not transient or attempt >= retries:
                raise
            last = e
            _t.sleep(2 * (attempt + 1))
    raise last


def _upsert_series(conn, points, source):
    """批量 upsert 时序点。points: [(series_id, date, value, name, unit), ...]。
    跳过 value 为 None/NaN 的点；分批提交避免长事务。"""
    now = timeutil.now_local()
    rows = [(sid, d, float(v), n, u, source, now)
            for sid, d, v, n, u in points
            if v is not None and v == v and d]
    total = 0
    for i in range(0, len(rows), 500):
        conn.executemany(
            "INSERT INTO macro_series (series_id,date,value,name,unit,source,updated_at) "
            "VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(series_id,date) DO UPDATE SET "
            "value=excluded.value, name=excluded.name, unit=excluded.unit, "
            "source=excluded.source, updated_at=excluded.updated_at",
            rows[i:i + 500])
        conn.commit()
        total += len(rows[i:i + 500])
    return total


def _month_to_date(s):
    """'2026年10月' / '2026年10月份' / '202604' → '2026-10-01'（月度序列日期口径）。"""
    s = str(s or "").strip()
    m = re.match(r"(\d{4})年(\d{1,2})月", s)
    if m:
        return "%s-%02d-01" % (m.group(1), int(m.group(2)))
    if re.fullmatch(r"\d{6}", s):
        return "%s-%s-01" % (s[:4], s[4:])
    return None


# ---------- 轻量源（纯 HTTP） ----------
