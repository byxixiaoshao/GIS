"""数据库连接与建表/upsert 工具。"""
import os
import sqlite3

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # body/intel/gaokao
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(BASE)))  # = workspace/（数据在 <workspace>/data/）
DB_PATH = os.path.join(_ROOT, "data", "gaokao.db")
SCHEMA_PATH = os.path.join(BASE, "schema.sql")


def connect(db_path: str = DB_PATH):
    """连接 gaokao.db（默认 data/gaokao.db），建目录，支持 sqlite/duckdb。"""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    if db_path.endswith(".duckdb"):
        import duckdb
        con = duckdb.connect(db_path)
        try:
            con.execute("SET default_compression_codec='zstd'")
        except Exception:
            pass
        return con
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def table_cols(con, table: str):
    """统一取表列名：SQLite PRAGMA table_info / DuckDB DESCRIBE。"""
    try:
        return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    except Exception:
        return [r[0] for r in con.execute(f"DESCRIBE {table}")]


def init_db(con: sqlite3.Connection, schema_path: str = SCHEMA_PATH) -> None:
    """初始化 schema（建表）+ 幂等迁移。"""
    with open(schema_path, encoding="utf-8") as f:
        con.executescript(f.read())
    # 迁移：旧库 university 表补列
    for col in ("national_code", "level_official", "official_as_of", "official_source",
                "whitelist", "entity_status", "alias", "campus_of", "code_status", "tier",
                "official_url", "official_url_source", "official_url_as_of", "official_url_status"):
        try:
            con.execute(f"ALTER TABLE university ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass  # 已存在
    con.commit()


def upsert(con: sqlite3.Connection, table: str, row: dict, update_cols: list = None) -> None:
    """幂等写入。默认 INSERT OR IGNORE（按 UNIQUE 冲突忽略）；
    update_cols 给定则 ON CONFLICT DO UPDATE 更新指定列（classify 等重建用）。"""
    if not row:
        return
    cols = list(row.keys())
    if update_cols:
        sql = "INSERT INTO %s (%s) VALUES (%s) ON CONFLICT DO UPDATE SET %s" % (
            table,
            ",".join(cols),
            ",".join("?" for _ in cols),
            ",".join(f"{c}=excluded.{c}" for c in update_cols),
        )
        con.execute(sql, [row[c] for c in cols])
    else:
        sql = "INSERT OR IGNORE INTO %s (%s) VALUES (%s)" % (
            table,
            ",".join(cols),
            ",".join("?" for _ in cols),
        )
        con.execute(sql, [row[c] for c in cols])
