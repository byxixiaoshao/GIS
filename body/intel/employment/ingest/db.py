"""就业情报模块数据库连接（独立 SQLite，WAL）。"""
import os
import sqlite3

_HERE = os.path.dirname(os.path.abspath(__file__))   # body/intel/employment/ingest
_MOD = os.path.dirname(_HERE)                        # body/intel/employment
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_MOD)))  # = workspace/（数据在 <workspace>/data/）
DB_PATH = os.environ.get("JOBS_DB_PATH", os.path.join(_ROOT, "data", "jobs.db"))

_SCHEMA = os.path.join(_MOD, "schema.sql")


def connect(db_path=None):
    """连接并保证 schema 就绪（幂等）。"""
    p = db_path or DB_PATH
    os.makedirs(os.path.dirname(p), exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    _init_schema(conn)
    return conn


def _init_schema(conn):
    """执行 schema.sql + 幂等加列。"""
    with open(_SCHEMA, encoding="utf-8") as f:
        conn.executescript(f.read())
    _add_columns(conn)


# 幂等加列（ALTER ADD COLUMN 重复会报错，逐列检查）
_DATA_YEAR_TABLES = ["occupation_skills", "recruitment_demand", "industry_trends",
                     "regional_industry", "policy_events", "major_employment"]


def _add_columns(conn):
    """幂等加 data_year 列（逐表逐列检查）。"""
    for t in _DATA_YEAR_TABLES:
        try:
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(%s)" % t)]
        except Exception:
            continue
        if "data_year" not in cols:
            try:
                conn.execute("ALTER TABLE %s ADD COLUMN data_year TEXT" % t)
            except Exception:
                pass
    conn.commit()


def tables(conn):
    """返回全部表名。"""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    return [r["name"] for r in rows]


def count(conn, table):
    """表行数；异常 → -1。"""
    try:
        return conn.execute('SELECT COUNT(*) AS c FROM "%s"' % table).fetchone()["c"]
    except Exception:
        return -1
