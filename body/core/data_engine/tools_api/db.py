import hashlib
import os
import sqlite3
import time
import logging
from body.external.webui import alerts
from body.utils import timeutil
from body.utils import apiconfig


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
DATA_DIR = os.path.join(ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "tools.db")
_SINA_URL = str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list="))
_WSCN_MACRO_URL = str(apiconfig.get("macro", "wscn_macrodatas_url",
                       "https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas"))
_CME_BASE = str(apiconfig.get("cme", "fedwatch_url", "https://cmegroup-tools.quikstrike.net"))
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("tools_api")


# S7+ 拆库：表按域迁到独立库文件。domain 决定 get_conn 连哪个库。
_DB_FILES = {
    "main": os.path.join(DATA_DIR, "tools.db"),          # 公共行情/新闻快照：news/stocks/funds
    "policy": os.path.join(DATA_DIR, "policy.db"),       # 政策域：policies
    "commodities": os.path.join(DATA_DIR, "commodities.db"),  # 商品域：commodities
    "macro": os.path.join(DATA_DIR, "macro.db"),         # 宏观域：macro_series/macro_events
    "shared": os.path.join(DATA_DIR, "shared.db"),       # 共享：cache/source_health/watchlist/alerts
    "matrix": os.path.join(DATA_DIR, "matrix.db"),       # B1 分析域：matrix_cache
}


def get_conn(domain="main", db_path=None):
    """按域打开数据库（WAL + busy_timeout，与 tools_api 同约定）。

    domain 决定连哪个域库：main=tools.db（公共）、policy/commodities/macro/shared/matrix=各域库。
    外部调用 get_conn() 无参时默认 main（公共表），与拆分前行为一致。
    """
    db_path = db_path or _DB_FILES.get(domain, _DB_FILES["main"])
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    _init_schema(conn, domain)
    return conn


def _init_schema(conn, domain="main"):
    """按域建表（幂等）。main 建公共快照表；policy/commodities 建各自域表；
    macro/shared/matrix 的表由 macro_data/source_health/alerts/relationship 各自建。"""
    if domain == "main":
        _init_schema_main(conn)
    elif domain == "policy":
        _init_schema_policy(conn)
    elif domain == "commodities":
        _init_schema_commodities(conn)
    elif domain == "macro":
        # 幂等建 macro 域表（与 macro_data/db.py 同 DDL）：确保美债回退
        # （_bond_yield_fallback 查 macro_series）在 fresh 库也不报 no such table。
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
        CREATE INDEX IF NOT EXISTS idx_macro_series_sid_date ON macro_series(series_id, date);
        """)
    # shared/matrix：表由 source_health/alerts/relationship 各自建，此处不建
    conn.commit()


def _init_schema_main(conn):
    """建 tools.db 主表（news/stocks/funds）+ 索引 + url/title 去重索引；
    先做旧库列迁移（region/market/hash），幂等。"""
    # 旧 news 表（无 region 列）先补列，再执行含 idx_news_region 的建库脚本，
    # 否则索引创建会因列不存在而失败（fresh 库则 news 表尚未建，迁移自动跳过）。
    _migrate_news_region(conn)
    _migrate_stocks_market(conn)
    _migrate_news_hash(conn)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS news (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        summary TEXT,
        url TEXT,
        source TEXT,
        category TEXT DEFAULT '其他',
        region TEXT DEFAULT 'OT',
        published TEXT,
        url_hash TEXT,
        title_hash TEXT,
        hash_done INTEGER DEFAULT 0,
        created_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_news_category ON news(category);
    CREATE INDEX IF NOT EXISTS idx_news_region ON news(region);
    CREATE INDEX IF NOT EXISTS idx_news_published ON news(published);
    -- 去重：url 或 title 任一 hash 命中即视为重复（与 news_engine 同约定）
    CREATE UNIQUE INDEX IF NOT EXISTS idx_tools_news_url
        ON news(url_hash) WHERE url_hash IS NOT NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS idx_tools_news_title
        ON news(title_hash) WHERE title_hash IS NOT NULL;

    CREATE TABLE IF NOT EXISTS stocks (
        symbol TEXT PRIMARY KEY,
        name TEXT,
        price REAL,
        change_pct REAL,
        prev_close REAL,
        market TEXT DEFAULT '其他',
        updated_at TEXT
    );

    CREATE TABLE IF NOT EXISTS funds (
        code TEXT PRIMARY KEY,
        name TEXT,
        nav REAL,
        change_pct REAL,
        nav_date TEXT,
        updated_at TEXT
    );
    """)
    conn.commit()


def _init_schema_policy(conn):
    """建 policies 表 + (title,publish_time) 唯一索引 + 旧库迁移；幂等。"""
    conn.execute("""
    CREATE TABLE IF NOT EXISTS policies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        source TEXT,
        publish_time TEXT,
        region TEXT,
        content TEXT,
        url TEXT,
        created_at TEXT
    );
    """)
    _migrate_policies(conn)
    _migrate_policies_time(conn)
    # policies 按 (title, publish_time) 唯一，避免重复抓取产生重复行
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_policies_uniq
        ON policies(title, publish_time)
    """)
    conn.commit()


def _init_schema_commodities(conn):
    """建 commodities 表（code+date 主键）；幂等。"""
    conn.execute("""
    CREATE TABLE IF NOT EXISTS commodities (
        code TEXT NOT NULL,
        date TEXT NOT NULL,
        close REAL,
        name TEXT,
        PRIMARY KEY (code, date)
    );
    """)
    conn.commit()


def _migrate_news_hash(conn):
    """旧 news 表补 url_hash/title_hash/hash_done 三列，并为历史行补算 hash（分批）。

    存量行可能早有重复 title/url（旧入库不去重）。若全部补上 hash 再建唯一索引，
    CREATE UNIQUE INDEX 会直接失败、之后所有连接都报错。故补算时逐行查冲突：
    与已有 hash 或本批前序行撞车的行不参与唯一索引（hash 留 NULL），
    同时置 hash_done=1 防止下次连接把 NULL 行再捞回来重算（会死循环崩库）。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(news)").fetchall()}
    if not cols:
        return  # fresh 库：建库脚本已含三列
    for col, typ in (("url_hash", "TEXT"), ("title_hash", "TEXT"),
                     ("hash_done", "INTEGER DEFAULT 0")):
        if col not in cols:
            conn.execute("ALTER TABLE news ADD COLUMN %s %s" % (col, typ))
    LIMIT = 500
    while True:
        rows = conn.execute(
            "SELECT id, title, url FROM news "
            "WHERE hash_done IS NULL OR hash_done = 0 LIMIT ?", (LIMIT,)).fetchall()
        if not rows:
            break
        for r in rows:
            uh, th = _hash(r["url"]), _hash(r["title"])
            dup = None
            if th is not None:
                dup = conn.execute(
                    "SELECT 1 FROM news WHERE title_hash=? LIMIT 1", (th,)).fetchone()
            if dup is None and uh is not None:
                dup = conn.execute(
                    "SELECT 1 FROM news WHERE url_hash=? LIMIT 1", (uh,)).fetchone()
            if dup is not None:
                # 冲突行退出唯一索引：旧 hash（可能来自本次修复前的回填）必须清空，
                # 否则重复 hash 残留、CREATE UNIQUE INDEX 仍然失败。
                conn.execute("UPDATE news SET url_hash=NULL, title_hash=NULL, "
                             "hash_done=1 WHERE id=?", (r["id"],))
            else:
                conn.execute("UPDATE news SET url_hash=?, title_hash=?, hash_done=1 "
                             "WHERE id=?", (uh, th, r["id"]))
        conn.commit()
    # 兜底网：hash_done 无法区分「正确处理过」与「修复前半成品迁移残留」——
    # 半成品可能已把重复 hash 连同 hash_done=1 一起落库，回填循环不会再碰它们。
    # 故无论标记如何，只要存在重复 hash 就把每组多余行（id 较大者）的 hash 清空。
    # 只清字段不删行，幂等；首轮清理后这里不再命中 UPDATE。
    for col in ("url_hash", "title_hash"):
        has_dup = conn.execute(
            "SELECT 1 FROM news WHERE %s IS NOT NULL "
            "GROUP BY %s HAVING COUNT(*) > 1 LIMIT 1" % (col, col)).fetchone()
        if has_dup:
            conn.execute(
                "UPDATE news SET %s=NULL WHERE %s IS NOT NULL AND id NOT IN "
                "(SELECT MIN(id) FROM news WHERE %s IS NOT NULL GROUP BY %s)"
                % (col, col, col, col))
            conn.commit()


def _migrate_policies_time(conn):
    """旧 policies 表的 publish_time 可能是 RFC2822 原文（时间归一化修复前的入库产物），
    混在 ISO 行里字符串排序会全错。分批归一为本地 'YYYY-MM-DD HH:MM:SS'；
    无法解析的置 NULL（诚实置空，且 IS NOT NULL 条件保证不重复捞起）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(policies)").fetchall()}
    if not cols or "publish_time" not in cols:
        return
    LIMIT = 500
    while True:
        rows = conn.execute(
            "SELECT id, publish_time FROM policies "
            "WHERE publish_time IS NOT NULL AND publish_time NOT LIKE '____-__-__ __:__:__' "
            "LIMIT ?", (LIMIT,)).fetchall()
        if not rows:
            break
        for r in rows:
            conn.execute("UPDATE policies SET publish_time=? WHERE id=?",
                         (timeutil.norm_local(r["publish_time"]), r["id"]))
        conn.commit()


def _hash(s):
    return hashlib.md5(str(s or "").encode()).hexdigest() if str(s or "").strip() else None


def _migrate_news_region(conn):
    """旧 news 表（无 region 列）补一列，历史行默认 'OT'。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(news)").fetchall()}
    if not cols or "region" in cols:
        return
    conn.execute("ALTER TABLE news ADD COLUMN region TEXT DEFAULT 'OT'")
    log.info("news 表已补 region 列")


def _migrate_stocks_market(conn):
    """旧 stocks 表（无 market 列）补一列，历史行默认 'A股'（原有标的为沪深/美股核心）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(stocks)").fetchall()}
    if not cols or "market" in cols:
        return
    conn.execute("ALTER TABLE stocks ADD COLUMN market TEXT DEFAULT 'A股'")
    log.info("stocks 表已补 market 列")


def _migrate_policies(conn):
    """旧 policies 表（无 content/publish_time）迁移到新 schema，保留已有数据。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(policies)").fetchall()}
    if not cols or ("publish_time" in cols and "content" in cols):
        return
    conn.executescript("""
        ALTER TABLE policies RENAME TO policies_old;
        CREATE TABLE policies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            source TEXT,
            publish_time TEXT,
            region TEXT,
            content TEXT,
            url TEXT,
            created_at TEXT
        );
        INSERT INTO policies (id,title,source,publish_time,region,content,url,created_at)
        SELECT id,title,source,COALESCE(published,''),region,'',url,created_at
        FROM policies_old;
        DROP TABLE policies_old;
    """)
    log.info("policies 表已迁移到新 schema")


# ================= 全量抓取入库 =================
