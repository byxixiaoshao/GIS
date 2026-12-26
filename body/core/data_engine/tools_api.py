#!/usr/bin/env python3
"""tools_api.py — 数据底座与"工具化"查询接口。

设计原则：
  - AI 一律通过本模块封装的工具函数访问数据，绝不直接读整个 SQLite、不全量读取。
  - 每个工具函数必须带参数、限制返回条数，返回极简干净 JSON（去掉 url_hash 等内部字段）。
  - 数据底座独立库 data/tools.db，与运行中的 webapp 库隔离，互不影响。
  - 抓取失败仅记录并跳过，不影响其他源。

四张表：news（含分类 金融/科技/战争/资源/其他）、stocks、funds、policies。
"""
import datetime
import hashlib
import json
import logging
import os
import re
import threading
import time
import sqlite3
import sys

from body.external.webui import activity
import akshare as ak
from curl_cffi import requests as creq
from body.utils import net

# 复用同目录既有引擎（按文件名顶层导入，与 monitor 其它模块一致）
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, _ROOT)
_MON = os.path.join(_ROOT, "body")
if _MON not in sys.path:
    sys.path.insert(0, _MON)
from body.external.webui import alerts
from body.utils import apiconfig
from body.external.webui import server_config
from body.utils import timeutil
from body.core.data_engine import fund_engine as fe
from body.core.data_engine import stock_engine as se

# 精确计算层（纯函数，无 I/O）；quant_* 工具桥接它，数值一律由 quant_calc 算出
from body.core.crawler import quant_calc as qc

# 政策抓取复用 finance_macro（顶层模块，需把其目录加入 sys.path）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
FINANCE_MACRO_DIR = os.path.join(ROOT, "finance_macro")
if FINANCE_MACRO_DIR not in sys.path:
    sys.path.insert(0, FINANCE_MACRO_DIR)

DATA_DIR = os.path.join(ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "tools.db")

# 接口 URL 统一走 api.yml（缺省=原硬编码值）
_SINA_URL = str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list="))
_WSCN_MACRO_URL = str(apiconfig.get("macro", "wscn_macrodatas_url",
                       "https://api-one-wscn.awtmt.com/apiv1/finance/macrodatas"))
_CME_BASE = str(apiconfig.get("cme", "fedwatch_url", "https://cmegroup-tools.quikstrike.net"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("tools_api")

CATEGORIES = ("金融", "科技", "战争", "资源", "其他")

# 新闻/政策的地域标签（全球宏观监控网络用；ME=中东 MiddleEast）
REGIONS = ("CN", "US", "EU", "JP", "HK", "ME", "OT")


def detect_region(title, summary=""):
    """按标题/摘要内容推断地域标签，返回 REGIONS 之一（无命中归 OT）。

    单一事实源：复用 finance_macro.core_engine.detect_region（确定性关键词，
    含 US/CN/EU/JP/HK/ME/OT），保证新闻与政策打标口径一致、不写死中美。
    """
    try:
        import body.core.data_engine.core_engine as _ce
        return _ce.detect_region(title, summary)
    except Exception:
        return "OT"

# ---------------- 分类关键词（按优先级，越靠前越优先） ----------------
# 一条新闻可能命中多类，按命中数取最多；同分时按下面顺序取优先级高者。
CATEGORY_KEYWORDS = {
    "战争": ["战争", "军事", "导弹", "无人机", "俄乌", "乌克兰", "以色列", "哈马斯",
             "加沙", "北约", "军演", "冲突", "袭击", "武器", "地缘", "制裁", "停火",
             " Pentagon", "军队", "空袭", "核"],
    "科技": ["芯片", "半导体", "人工智能", " AI ", "AI(", "英伟达", "苹果", "微软",
             "谷歌", "科技", "软件", "算法", "机器人", "电动车", "电池", "数据中心",
             "台积电", "特斯拉", "Nvidia", "Apple", "Microsoft", "Google", "OpenAI",
             "chatgpt", "大模型", "算力", "云计算", "互联网", "5G", "光刻"],
    "资源": ["黄金", "原油", "石油", "天然气", "铜", "铁矿", "煤炭", "大宗", "商品",
             "OPEC", "能源", "现货", "期货", "金价", "油价", "白银", "锂", "稀土",
             "gold", "oil", "crude"],
    "金融": ["美联储", "央行", "利率", "通胀", "CPI", "GDP", "股市", "股指", "债券",
             "汇率", "美元", "银行", "基金", "货币", "降息", "加息", "财报", "营收",
             "并购", "IPO", "评级", "交易", "市场", "投资", "资本", "股", "指数",
             "Fed", " ECB ", "earnings", "revenue"],
}
CATEGORY_PRIORITY = ["战争", "科技", "资源", "金融"]


def classify_news(title, summary=""):
    """按关键词命中数给新闻分类；无命中归"其他"。返回 CATEGORIES 之一。"""
    text = ("%s %s" % (title or "", summary or "")).lower()
    scores = {}
    for cat, kws in CATEGORY_KEYWORDS.items():
        hit = sum(1 for k in kws if k.lower() in text)
        if hit:
            scores[cat] = hit
    if not scores:
        return "其他"
    max_hit = max(scores.values())
    for cat in CATEGORY_PRIORITY:
        if scores.get(cat) == max_hit:
            return cat
    return "其他"


# ================= 建表 =================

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
    # macro/shared/matrix：表由各域模块建，此处不建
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

def ingest_news_akshare(limit=150):
    """用 akshare 抓最新 limit 条全球快讯，分类后入库。返回新增条数。"""
    try:
        df = ak.stock_news_global_em()
    except Exception as e:
        log.warning("akshare 新闻抓取失败: %s", e)
        return 0
    now = timeutil.now_local()
    rows = []
    for _, r in df.head(limit).iterrows():
        title = str(r.get("标题") or "").strip()
        if not title:
            continue
        summary = str(r.get("摘要") or "").strip()
        region = detect_region(title, summary)
        url = str(r.get("链接") or "").strip()
        published = timeutil.norm_local(r.get("发布时间")) or now
        rows.append((title, summary, url, _hash(url), _hash(title),
                     "东方财富-全球快讯", classify_news(title, summary),
                     region, published, now))
    conn = get_conn()
    try:
        before = conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        conn.executemany(
            "INSERT OR IGNORE INTO news "
            "(title,summary,url,url_hash,title_hash,source,category,region,"
            "published,created_at,hash_done) VALUES (?,?,?,?,?,?,?,?,?,?,1)", rows)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        log.info("新闻入库：抓 %d 条，新增 %d 条", len(rows), after - before)
        return after - before
    finally:
        conn.close()


def ingest_news_rss(limit_per_source=15):
    """全球新闻入库：海外 RSS（全球/中东/欧洲）+ 国内全球快讯，按内容自动打 region。

    复用 core_engine.fetch_global_news。region 不写死中美（US/CN/EU/JP/HK/ME/OT）。
    返回新增条数。
    """
    try:
        import body.core.data_engine.core_engine as ce
    except Exception as e:
        log.warning("无法导入 core_engine: %s", e)
        return 0
    try:
        items = ce.fetch_global_news(max_per_source=limit_per_source)
    except Exception as e:
        log.warning("全球新闻 RSS 抓取失败: %s", e)
        return 0
    now = timeutil.now_local()
    rows = []
    for i in items:
        title = str(i.get("title") or "").strip()
        if not title:
            continue
        region = str(i.get("region") or detect_region(title)).strip()
        url = str(i.get("url") or "").strip()
        published = timeutil.norm_local(i.get("published")) or now
        rows.append((title, "", url, _hash(url), _hash(title),
                     str(i.get("source") or "").strip(),
                     classify_news(title), region, published, now))
    conn = get_conn()
    try:
        before = conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        conn.executemany(
            "INSERT OR IGNORE INTO news "
            "(title,summary,url,url_hash,title_hash,source,category,region,"
            "published,created_at,hash_done) VALUES (?,?,?,?,?,?,?,?,?,?,1)", rows)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
        log.info("全球新闻 RSS 入库：抓 %d 条，新增 %d 条", len(rows), after - before)
        return after - before
    finally:
        conn.close()


def ingest_stocks(symbols=None):
    """用新浪 API 抓股票实时基础数据入库（核心池：美股 + A股）。返回入库条数。"""
    stocks = symbols or se.STOCKS
    codes = [s["sina"] for s in stocks]
    meta = {s["sina"]: s for s in stocks}
    try:
        quotes = se.fetch_realtime(codes)
    except Exception as e:
        log.warning("股票实时抓取失败: %s", e)
        return 0
    now = timeutil.now_local()
    rows = []
    for sina_code, q in quotes.items():
        if not q.get("price"):
            continue
        m = meta.get(sina_code, {})
        symbol = m.get("symbol") or sina_code.replace("gb_", "").upper()
        chg = q.get("change_pct")
        if chg is None:
            prev = q.get("prev_close") or 0
            chg = (float(q["price"]) - prev) / prev * 100 if prev else 0.0
        rows.append((symbol, q.get("name") or m.get("name") or symbol,
                     float(q["price"]), round(float(chg), 2),
                     float(q.get("prev_close") or 0),
                     m.get("market") or "美股", now))
    conn = get_conn()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO stocks "
            "(symbol,name,price,change_pct,prev_close,market,updated_at) "
            "VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        log.info("核心股票入库：%d 只", len(rows))
        return len(rows)
    finally:
        conn.close()


# 全球市场标的（写死，按用户方案补齐全球）：港股个股 + 全球指数（日股/欧股/中东等）。
# symbol: yfinance 代码（主）/ sina: 新浪回退代码 / market: 展示分区 / sina_kind:
#   idx=全球指数（新浪 b_/int_ 前缀，hq_str 第1字段为价）
#   hk=港股（新浪 hkXXXXX，hq_str 第7字段为价、第3为昨收、第9为涨跌幅）
GLOBAL_INSTRUMENTS_DB = [
    # ===== 港股个股（symbol 统一 hkXXXXX，与 stock_engine.stocks_defs 一致，避免重复显示）=====
    {"symbol": "hk00700", "sina": "hk00700", "market": "港股", "sina_kind": "hk", "name": "腾讯控股"},
    {"symbol": "hk09988", "sina": "hk09988", "market": "港股", "sina_kind": "hk", "name": "阿里巴巴-W"},
    {"symbol": "hk01810", "sina": "hk01810", "market": "港股", "sina_kind": "hk", "name": "小米集团"},
    {"symbol": "hk03690", "sina": "hk03690", "market": "港股", "sina_kind": "hk", "name": "美团"},
    {"symbol": "hk00005", "sina": "hk00005", "market": "港股", "sina_kind": "hk", "name": "汇丰控股"},
    {"symbol": "hk00939", "sina": "hk00939", "market": "港股", "sina_kind": "hk", "name": "建设银行"},
    {"symbol": "hk00388", "sina": "hk00388", "market": "港股", "sina_kind": "hk", "name": "香港交易所"},
    {"symbol": "hk02318", "sina": "hk02318", "market": "港股", "sina_kind": "hk", "name": "中国平安"},
    # ===== 全球指数：日股 / 欧股 / 中东-印度 / 美洲 =====
    {"symbol": "^N225", "sina": "int_nikkei", "market": "日股", "sina_kind": "idx", "name": "日经225"},
    {"symbol": "^HSI", "sina": "b_HSI", "market": "港股", "sina_kind": "idx", "name": "恒生指数"},
    {"symbol": "^FTSE", "sina": "b_FTSE", "market": "欧股", "sina_kind": "idx", "name": "英国富时100"},
    {"symbol": "^GDAXI", "sina": "b_DAX", "market": "欧股", "sina_kind": "idx", "name": "德国DAX"},
    {"symbol": "^FCHI", "sina": "b_CAC", "market": "欧股", "sina_kind": "idx", "name": "法国CAC40"},
    {"symbol": "^STOXX50E", "sina": "b_SX5E", "market": "欧股", "sina_kind": "idx", "name": "欧洲斯托克50"},
    {"symbol": "^BSESN", "sina": "b_SENSEX", "market": "亚太", "sina_kind": "idx", "name": "印度孟买30"},
    {"symbol": "^IBOV", "sina": "b_IBOV", "market": "美洲", "sina_kind": "idx", "name": "巴西BOVESPA"},
]


def _sina_global_quote(inst):
    """新浪回退取单个全球标的（指数或港股），返回 dict 或 None。"""
    try:
        r = creq.get(_SINA_URL + inst["sina"],
                     headers=se.HEADERS, impersonate="chrome", timeout=10)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if inst.get("sina_kind") == "hk":
            price, prev, chg = float(p[6]), float(p[2]), float(p[8])
            name = p[1] or inst["name"]
        else:  # idx: name,price,chgpt,chgpct
            price, chg = float(p[1]), float(p[3])
            prev, name = None, p[0] or inst["name"]
        return {"symbol": inst["symbol"], "name": name, "price": price,
                "change_pct": round(chg, 2), "prev_close": prev,
                "market": inst["market"]}
    except Exception as e:
        log.warning("全球标的 %s 新浪回退失败: %s", inst["name"], e)
        return None


def ingest_global_stocks():
    """全球股市入库：港股个股 + 全球指数（日股/欧股/亚太/美洲）。返回入库条数。

    优先 yfinance 批量拉取；被限流/无数据的标的逐个用新浪回退，保证实时数据可入库。
    """
    now = timeutil.now_local()
    rows, yf_hit = [], 0
    quotes = {}
    try:
        quotes = _yf_batch([i["symbol"] for i in GLOBAL_INSTRUMENTS_DB])
    except Exception as e:
        log.warning("全球股市 yfinance 批量拉取失败，改用新浪回退: %s", e)
        alerts.add_alert("tools_api",
                         "全球股市 yfinance 被限流/失败，已改用新浪回退：%s" % str(e)[:60],
                         "warn")
    for inst in GLOBAL_INSTRUMENTS_DB:
        q = quotes.get(inst["symbol"])
        if q and q.get("last"):
            price = float(q["last"])
            prev = float(q["prev"]) if q.get("prev") else None
            chg = round((price - prev) / prev * 100, 2) if prev else None
            rows.append((inst["symbol"], inst["name"], round(price, 3), chg,
                         round(prev, 3) if prev else None, inst["market"], now))
            yf_hit += 1
        else:  # yfinance 缺失（限流/无数据）→ 新浪回退
            r = _sina_global_quote(inst)
            if r and r.get("price"):
                rows.append((r["symbol"], r["name"], round(r["price"], 3),
                             r["change_pct"], r["prev_close"], r["market"], now))
    conn = get_conn()
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO stocks "
            "(symbol,name,price,change_pct,prev_close,market,updated_at) "
            "VALUES (?,?,?,?,?,?,?)", rows)
        conn.commit()
        log.info("全球股市入库：%d 只（yfinance %d / 新浪回退 %d）",
                 len(rows), yf_hit, len(rows) - yf_hit)
        return len(rows)
    finally:
        conn.close()


def ingest_funds():
    """抓基金基础数据入库：场内 ETF 实时 + 场外净值。返回入库条数。"""
    now = timeutil.now_local()
    rows = []
    etf_codes = [f["code"] for f in fe.ETFS]
    try:
        quotes = fe.fetch_etf_quotes(etf_codes)
        for code, q in quotes.items():
            if not q.get("price"):
                continue
            rows.append((code, q.get("name") or code, float(q["price"]),
                         round(float(q.get("change_pct") or 0), 2), "", now))
    except Exception as e:
        log.warning("ETF 实时抓取失败: %s", e)
    for f in fe.OFFSITE:
        try:
            nav = fe.fetch_fund_nav(f["code"])
            chg = nav.get("change_pct")
            rows.append((f["code"], f.get("name") or f["code"], float(nav["nav"]),
                         round(float(chg), 2) if chg is not None else None,
                         nav.get("nav_date", ""), now))
        except Exception as e:
            log.warning("基金 %s 净值抓取失败: %s", f["code"], e)
    conn = get_conn("policy")
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO funds "
            "(code,name,nav,change_pct,nav_date,updated_at) VALUES (?,?,?,?,?,?)",
            rows)
        conn.commit()
        log.info("基金入库：%d 只", len(rows))
        return len(rows)
    finally:
        conn.close()


def ingest_policies(hours=168, max_per_source=25):
    """复用 finance_macro.core_engine 抓宏观政策快讯入库。返回新增条数。

    hours 默认 168（近 7 天）：官方源多为按周发布（FOMC 纪要/利率决议/部委公告），
    24–48h 窗口内产出极少；7 天窗口才能拿到足够的官方政策历史条目。
    """
    try:
        import body.core.data_engine.core_engine as ce
    except Exception as e:
        log.warning("无法导入 body.core.data_engine.core_engine: %s", e)
        return 0
    try:
        items = ce.fetch_policy_events(hours=hours, max_per_source=max_per_source)
    except Exception as e:
        log.warning("政策抓取失败: %s", e)
        return 0
    now = timeutil.now_local()
    try:
        noise = ce.PAGE_NOISE_RE
    except AttributeError:
        noise = None
    rows = []
    for i in items:
        title = str(i.get("title") or "").strip()
        if not title or (noise and noise.search(title)):
            continue  # 备案号/版权等官网页脚噪音不入政策库
        rows.append((title, str(i.get("url") or "").strip(),
                     str(i.get("source") or "").strip(),
                     str(i.get("region") or "").strip(),
                     timeutil.norm_local(i.get("published")) or now, now))
    conn = get_conn("policy")
    try:
        before = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        conn.executemany(
            "INSERT OR IGNORE INTO policies (title,url,source,region,publish_time,created_at) "
            "VALUES (?,?,?,?,?,?)", rows)
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        log.info("政策入库：抓 %d 条，新增 %d 条", len(rows), after - before)
        return after - before
    finally:
        conn.close()


@activity.task("周期采集入库")
def ingest_all(news_limit=150):
    """全量抓取：新闻(akshare+全球RSS) + 股票(核心+全球) + 基金 + 政策 + 宏观(轻量)。
    宏观重接口（macro_data.ingest_macro_heavy，akshare 30-60s）自带 24h 节流，
    由 webapp 后台循环按需调用，不进每轮 ingest_all。"""
    try:
        from body.core.data_engine import macro_data
        macro = macro_data.ingest_macro_light()
    except Exception as e:
        macro = {"error": str(e)}
    return {
        "news_added": ingest_news_akshare(news_limit),
        "news_rss_added": ingest_news_rss(),
        "stocks_core": ingest_stocks(),
        "stocks_global": ingest_global_stocks(),
        "funds": ingest_funds(),
        "policies_added": ingest_policies(),
        "macro_light": macro,
    }


# ================= 工具函数（供 AI 调用，干净 JSON） =================

def _news_row_to_json(r):
    """新闻行→dict（实现迁 monitor/domains/news/tools.py，S2 新闻域）。"""
    from body.intel.news.tools import _news_row_to_json as _f
    return _f(r)


def get_latest_news(limit=20, category=None, region=None):
    """最新新闻（实现迁 monitor/domains/news/tools.py，S2 新闻域）。"""
    from body.intel.news.tools import get_latest_news as _f
    return _f(limit=limit, category=category, region=region)


def search_news(keyword, limit=10):
    """按关键词搜新闻（实现迁 monitor/domains/news/tools.py，S2 新闻域）。"""
    from body.intel.news.tools import search_news as _f
    return _f(keyword=keyword, limit=limit)


def _find_asset(symbol_or_name):
    """按代码或名称在 stocks/funds 表查标的。返回 {"type","key","detail"} 或 None。"""
    q = str(symbol_or_name or "").strip()
    if not q:
        return None
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM stocks WHERE symbol=? COLLATE NOCASE",
                           (q,)).fetchone()
        if row is None:
            # 港股旧代码兼容（0700.HK -> hk00700）
            m = re.match(r"^(\d{4})\.HK$", q, re.I)
            if m:
                row = conn.execute(
                    "SELECT * FROM stocks WHERE symbol=? COLLATE NOCASE",
                    ("hk0" + m.group(1),)).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM stocks WHERE name LIKE ? ORDER BY price DESC LIMIT 1",
                ("%" + q + "%",)).fetchone()
        if row is not None:
            return {"type": "stock", "key": row["symbol"], "detail": dict(row)}
        row = conn.execute("SELECT * FROM funds WHERE code=? COLLATE NOCASE",
                           (q,)).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM funds WHERE name LIKE ? LIMIT 1",
                ("%" + q + "%",)).fetchone()
        if row is not None:
            return {"type": "fund", "key": row["code"], "detail": dict(row)}
        return None
    finally:
        conn.close()


def _related_news(key, name, limit=5):
    """关联新闻（实现迁 monitor/domains/news/tools.py，S2 新闻域）。"""
    from body.intel.news.tools import _related_news as _f
    return _f(key, name, limit=limit)


def search_asset(symbol_or_name):
    """查股市/基金详情，并自动关联最近 5 条相关新闻。
    返回 {"found":bool,"type","asset":{...},"related_news":[...]}。"""
    hit = _find_asset(symbol_or_name)
    if hit is None:
        return {"found": False, "query": symbol_or_name, "type": None,
                "asset": None, "related_news": []}
    d = hit["detail"]
    asset = {
        "type": hit["type"],
        "code": hit["key"],
        "name": d.get("name"),
        "price_or_nav": d.get("price") if hit["type"] == "stock" else d.get("nav"),
        "change_pct": d.get("change_pct"),
        "prev_close": d.get("prev_close") if hit["type"] == "stock" else None,
        "nav_date": d.get("nav_date") if hit["type"] == "fund" else None,
        "updated_at": d.get("updated_at"),
    }
    related = _related_news(hit["key"], d.get("name"), limit=5)
    return {"found": True, "query": symbol_or_name, "type": hit["type"],
            "asset": asset, "related_news": related}


def get_policy_impact(keyword, limit=10):
    """按关键词查宏观政策快讯。limit 上限 50。
    返回 {"count":N,"keyword":..,"policies":[...]}。"""
    limit = max(1, min(int(limit or 10), 50))
    conn = get_conn("policy")
    try:
        if keyword and str(keyword).strip():
            kw = "%" + str(keyword).strip() + "%"
            rows = conn.execute(
                "SELECT * FROM policies WHERE title LIKE ? OR content LIKE ? "
                "ORDER BY publish_time DESC, id DESC LIMIT ?",
                (kw, kw, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM policies ORDER BY publish_time DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
        policies = [{
            "id": r["id"], "title": r["title"], "source": r["source"] or "",
            "region": r["region"] or "", "publish_time": r["publish_time"] or "",
            "content": r["content"] or "", "url": r["url"] or "",
        } for r in rows]
        return {"count": len(rows), "keyword": keyword, "policies": policies}
    finally:
        conn.close()


def _policy_row_to_dict(r):
    """把 policies 行转成干净 dict（不暴露内部字段）。"""
    return {
        "id": r["id"],
        "title": r["title"] or "",
        "source": r["source"] or "",
        "publish_time": r["publish_time"] or "",
        "region": r["region"] or "",
        "content": (r["content"] or "")[:200],
        "url": r["url"] or "",
    }


def get_latest_policies(region="all", limit=10):
    """get_latest_policies（实现迁 monitor/domains/policy/tools.py，功能域拆分）。"""
    from body.intel.policy.tools import get_latest_policies as _f
    return _f(region=region, limit=limit)



def search_policy(keyword, limit=10):
    """search_policy（实现迁 monitor/domains/policy/tools.py，功能域拆分）。"""
    from body.intel.policy.tools import search_policy as _f
    return _f(keyword=keyword, limit=limit)



# ================= 大宗商品 =================

# 新浪外盘期货代码 → 展示名（yfinance 被限流时回退用）；cat 为商品大类
# 商品实时缓存：页面/对照图频繁请求，冷启动慢因境内 yfinance 被墙限流逐个回退新浪。
# TTL 内直接返回上次结果，避免每次访问都串行拉 9 个商品（首访后即快）。
_COMMODITY_TTL = 180
_commodity_cache = {"ts": 0.0, "data": None}

_COMMODITY_SINA = {
    "crude_oil": {"symbol": "CL=F", "sina": "hf_CL", "name": "纽约原油", "cat": "能源"},
    "brent": {"symbol": "BZ=F", "sina": "hf_OIL", "name": "布伦特原油", "cat": "能源"},
    "natgas": {"symbol": "NG=F", "sina": "hf_NG", "name": "美国天然气", "cat": "能源"},
    "gold": {"symbol": "GC=F", "sina": "hf_GC", "name": "纽约黄金", "cat": "金属"},
    "gold_spot": {"symbol": "XAUUSD=X", "sina": "hf_XAU", "name": "伦敦金现", "cat": "金属"},
    "silver": {"symbol": "SI=F", "sina": "hf_SI", "name": "纽约白银", "cat": "金属"},
    "copper": {"symbol": "HG=F", "sina": "hf_HG", "name": "COMEX铜", "cat": "金属", "sina_factor": 0.01},
    "corn": {"symbol": "ZC=F", "sina": "hf_C", "name": "美国玉米", "cat": "农产品"},
    "wheat": {"symbol": "ZW=F", "sina": "hf_W", "name": "美国小麦", "cat": "农产品"},
    "soybean": {"symbol": "ZS=F", "sina": "hf_S", "name": "美国大豆", "cat": "农产品"},
    "soymeal": {"symbol": "ZM=F", "sina": "hf_SM", "name": "美国豆粕", "cat": "农产品"},
    "soyoil": {"symbol": "ZL=F", "sina": "hf_BO", "name": "美国豆油", "cat": "农产品"},
    "rapeseed": {"symbol": "RS=F", "sina": "hf_RS", "name": "加拿大油菜籽", "cat": "农产品"},
    "cotton": {"symbol": "CT=F", "sina": "hf_CT", "name": "美国棉花", "cat": "农产品"},
    "bitcoin": {"symbol": "BTC-USD", "sina": "hf_BTC", "name": "比特币期货", "cat": "另类"},
}


@activity.task("商品实时")
def _fetch_commodities_all():
    """拉取全部商品实时价并入库，返回 JSON 字符串（无缓存）。"""
    out = {}
    for key, meta in _COMMODITY_SINA.items():
        item = _fetch_one_commodity(meta)
        item["key"] = key
        item["cat"] = meta["cat"]
        out[key] = item
    _store_commodities(out)
    return json.dumps(out, ensure_ascii=False)


def _refresh_commodities():
    """后台刷新商品缓存：stale-while-revalidate 的刷新端，保持数据新鲜。"""
    try:
        _commodity_cache["data"] = _fetch_commodities_all()
        _commodity_cache["ts"] = time.time()
    except Exception as e:
        log.warning("商品后台刷新失败: %s", e)
    finally:
        _commodity_cache["refreshing"] = False


def get_commodities():
    """get_commodities（实现迁 monitor/domains/commodities/tools.py，功能域拆分）。"""
    from body.intel.commodities.tools import get_commodities as _f
    return _f()



def _store_commodities(items):
    """把当日商品收盘写入 commodities 表（累积历史，供近 N 日涨跌/联动对照）。

    返回入库条数（int，fail-closed：无有效价 → 0，不入库）。原调用方忽略返回值，
    语义不变；新增返回值供 CommoditiesModule.store_data 报告入库数。
    """
    today = datetime.date.today().isoformat()
    n = 0
    try:
        conn = get_conn("commodities")
        try:
            for key, it in items.items():
                if it.get("price") is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO commodities (code, date, close, name) VALUES (?,?,?,?)",
                        (key, today, it["price"], it.get("name", "")))
                    n += 1
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("商品入库失败: %s", e)
    return n


# 新浪外盘期货全量日 K（GlobalFuturesService）：品种前缀 → 代码映射。
# 比特币无新浪外盘历史（无对应），回退本地 commodities 表累积。
_SINA_GLOBAL_SYMBOL = {
    "crude_oil": "CL", "brent": "OIL", "natgas": "NG",
    "gold": "GC", "gold_spot": "XAU", "silver": "SI", "copper": "HG",
    "corn": "C", "wheat": "W",
}
_SINA_GLOBAL_HIST = {}  # code -> {"ts": float, "data": [(date, close)]}
_SINA_GLOBAL_HIST_TTL = 6 * 3600


def _sina_global_hist(code):
    """新浪外盘期货全量日 K，返回 [(date, close)]；无对应/失败返回 []。带 6h 缓存。"""
    sym = _SINA_GLOBAL_SYMBOL.get(code)
    if not sym:
        return []
    now = time.time()
    ent = _SINA_GLOBAL_HIST.get(code)
    if ent and now - ent["ts"] < _SINA_GLOBAL_HIST_TTL:
        return ent["data"]
    try:
        url = (str(apiconfig.get("sina", "futures_daily_url",
                "https://stock.finance.sina.com.cn/futures/api/jsonp.php/")) +
               "var%20_=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=" + sym)
        r = creq.get(url, timeout=15)
        t = r.text
        i = t.find("([")
        j = t.rfind("])")
        if i < 0 or j <= i:
            return []
        arr = json.loads(t[i + 1:j + 1])
        data = [(x["date"], float(x["close"])) for x in arr if x.get("close")]
        _SINA_GLOBAL_HIST[code] = {"ts": now, "data": data}
        return data
    except Exception as e:
        log.warning("新浪商品历史 %s 失败: %s", code, e)
        return []


def _commodity_realtime_price(code):
    """从 get_commodities 缓存取实时价，用于历史等比对齐（单位统一）。

    合理性校验（fail-closed）：最新价应落在当日 [low, high] 区间（带 0.5% 容差），
    且相对昨结算跳变 < 5%；异常价返回 None（不用于交易计算，不伪造）。
    修复：新浪外盘 hf_ 接口偶发返回自相矛盾价（如 GC=F 3689.768 < 当日低 3707），
    此前直接用于持仓 pnl → 误显示亏损；现拦截异常价（price_ok=False，不据此强平）。
    """
    try:
        d = json.loads(get_commodities())
        it = d.get(code) or {}
        p = it.get("price")
        if p is None:
            return None
        p = float(p)
        if p <= 0:
            return None
        hi, lo, prev = it.get("high"), it.get("low"), it.get("prev")
        if hi and lo:
            hi, lo = float(hi), float(lo)
            if hi > 0 and lo > 0:
                tol = 0.001 * p
                if not (lo - tol <= p <= hi + tol):
                    log.warning("商品 %s 价异常: %.3f 不在当日 [%.3f, %.3f]（昨结 %s）→ 拒用",
                                code, p, lo, hi, prev)
                    return None
        if prev:
            prev = float(prev)
            if prev > 0 and abs(p - prev) / prev > 0.05:
                log.warning("商品 %s 价异常: %.3f vs 昨结 %.3f（偏差 %.2f%%）→ 拒用",
                            code, p, prev, abs(p - prev) / prev * 100)
                return None
        return p
    except Exception:
        return None


def get_commodities_history(code, days=30):
    """get_commodities_history（实现迁 monitor/domains/commodities/tools.py，功能域拆分）。"""
    from body.intel.commodities.tools import get_commodities_history as _f
    return _f(code=code, days=days)


# yfinance 熔断状态（限流后退避）。原为 tools_api 模块级常量；
# 功能域拆分时被遗漏，此处恢复以保 _yf_available/_yf_note_failure 可用。
_YF_FAIL_UNTIL = 0.0
_YF_RETRY_AFTER = 600


def _yf_available():
    return time.time() >= _YF_FAIL_UNTIL


def _mark_yf_failed():
    global _YF_FAIL_UNTIL
    _YF_FAIL_UNTIL = time.time() + _YF_RETRY_AFTER


def _fetch_one_commodity(meta):
    """取单个商品：先 yfinance（限流失败期直连新浪），失败则回退新浪。返回 dict 或 {error}。"""
    sym, sina, name = meta["symbol"], meta["sina"], meta["name"]
    global _YF_FAIL_UNTIL
    if _yf_available():
        try:
            import yfinance as yf
            fi = yf.Ticker(sym).fast_info
            price = float(fi["last_price"])
            prev = float(fi["previous_close"])
            if price and prev:
                def _fi(k):
                    try:
                        return fi[k]
                    except Exception:
                        return None
                hi, lo = _fi("day_high"), _fi("day_low")
                _YF_FAIL_UNTIL = 0.0  # 成功：限流已过，恢复正常首选
                return {"symbol": sym, "name": name, "price": round(price, 3),
                        "prev": round(prev, 3),
                        "change": round(price - prev, 3),
                        "change_pct": round((price - prev) / prev * 100, 2),
                        "high": round(hi, 3) if hi else None,
                        "low": round(lo, 3) if lo else None,
                        "source": "yfinance"}
        except Exception as e:
            log.info("商品 %s yfinance 失败，回退新浪: %s", sym, type(e).__name__)
            _mark_yf_failed()
    return _fetch_commodity_sina(meta)


# T37①：同标的 TTL 内短路（本进程或 MCP 刚取的价直接复用，不重复打新浪）
_SINA_QUOTE_TTL = 60


def _sina_request(url, timeout=10):
    """新浪实时价请求封装：走统一 HTTP 层（net，自动 HTTP/HTTPS 双等级回退）。

    net.get 已处理 429 识别/退避/健康登记；429 时抛 net.HttpTooManyRequests，
    由上层既有 except 走最近缓存回退，不让「429 降级」静默到进不了健康看板。
    """
    try:
        return net.get(url, headers=se.HEADERS, timeout=timeout, source_key="sina_realtime")
    except net.HttpTooManyRequests as e:
        log.warning("新浪实时价限流(429): %s", url)
        raise


def _fetch_commodity_sina(meta):
    """新浪外盘期货回退：hq_str_hf_XX="最新,,买,卖,高,低,时间,昨结算,..."。
    sina_factor：单位换算（如 COMEX 铜新浪报美分/磅，展示需美元/磅 ÷100）。"""
    sina, sym, name = meta["sina"], meta["symbol"], meta["name"]
    factor = meta.get("sina_factor", 1.0)
    try:
        r = _sina_request(_SINA_URL + sina)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, prev = float(p[0]), float(p[7])
        hi = float(p[4]) if len(p) > 4 and p[4] else None
        lo = float(p[5]) if len(p) > 5 and p[5] else None
        t = p[6] if len(p) > 6 else ""
        return {"symbol": sym, "name": name,
                "price": round(price * factor, 3),
                "prev": round(prev * factor, 3),
                "change": round((price - prev) * factor, 3) if prev else None,
                "change_pct": round((price - prev) / prev * 100, 2) if prev else 0.0,
                "high": round(hi * factor, 3) if hi else None,
                "low": round(lo * factor, 3) if lo else None,
                "time": t, "source": "sina"}
    except Exception as e:
        log.warning("商品 %s 新浪回退也失败: %s", name, e)
        return {"symbol": sym, "name": name, "price": None,
                "change_pct": None, "error": "fetch_failed"}


# ================= 全球股市与汇率（全球宏观监控网络） =================

# 全球核心指数 + 港股核心标的（yfinance 代码 → 展示名；sina 为限流回退代码）
_GLOBAL_INSTRUMENTS = {
    "indices": [
        {"symbol": "^HSI", "name": "恒生指数", "sina": "b_HSI", "fmt": "idx"},
        {"symbol": "^N225", "name": "日经225", "sina": "int_nikkei", "fmt": "idx"},
        {"symbol": "^FTSE", "name": "英国富时100", "sina": "b_FTSE", "fmt": "idx"},
        {"symbol": "^GDAXI", "name": "德国DAX", "sina": "b_DAX", "fmt": "idx"},
        {"symbol": "^FCHI", "name": "法国CAC40", "sina": "b_CAC", "fmt": "idx"},
        {"symbol": "^DJI", "name": "道琼斯", "sina": "int_dji", "fmt": "idx"},
        {"symbol": "^GSPC", "name": "标普500", "sina": "b_SPX", "fmt": "idx"},
        {"symbol": "^NDX", "name": "纳斯达克100", "sina": "b_NDX", "fmt": "idx"},
    ],
    "hk_stocks": [
        {"symbol": "1810.HK", "name": "小米集团", "sina": "hk01810", "fmt": "hk"},
        {"symbol": "3690.HK", "name": "美团", "sina": "hk03690", "fmt": "hk"},
    ],
}

# 科技产业代表标的（美股巨头 + 半导体/AI ETF）：行情统一走 yfinance 批量拉取，
# 单标的失败仅置 null，不阻塞整体（与 get_global_markets 同风格）。
_TECH_INSTRUMENTS = {
    "tech_giants": [
        {"symbol": "NVDA", "name": "英伟达"},
        {"symbol": "MSFT", "name": "微软"},
        {"symbol": "AAPL", "name": "苹果"},
    ],
    "tech_etfs": [
        {"symbol": "SOXX", "name": "半导体ETF"},
        {"symbol": "BOTZ", "name": "AI创新ETF"},
    ],
}

# 科技产业动态关键词（get_tech_news 关键词抓取路径用）
_TECH_NEWS_KEYWORDS = ["AI", "ChatGPT", "Semiconductor", "Tech breakthrough",
                       "算力", "芯片", "半导体", "人工智能"]

# 核心汇率对（yfinance 代码 → 展示名 + 单对影响备注；sina 为回退代码）
_FX_IMPACT_NOTE = (
    "汇率变动对进出口及外资流向的影响：本币贬值利好出口、抬升进口成本；"
    "美元走强通常吸引外资流向美元资产、引发非美市场（A股/港股）外资流出，"
    "并以美元计价压制黄金。")
_FOREX_PAIRS = [
    {"symbol": "DX-Y.NYB", "name": "美元指数", "sina": "DINIW",
     "note": "美元指数走强代表美元对一篮子货币升值，通常压制非美资产与黄金。"},
    {"symbol": "USDCNY=X", "name": "美元兑人民币", "sina": "fx_susdcny",
     "note": "美元兑人民币上升（人民币贬值）利好中国出口、但可能加速外资流出A股。"},
    {"symbol": "USDCNH=X", "name": "美元兑离岸人民币", "sina": "fx_susdcnh",
     "note": "离岸人民币反映国际资金对人民币的定价；贬值加剧外资流出新兴市场。"},
    {"symbol": "JPY=X", "name": "美元兑日元", "sina": "fx_susdjpy",
     "note": "美元兑日元上升（日元贬值）可能引发竞争性贬值或避险情绪，资金流向美股或黄金。"},
    {"symbol": "EURUSD=X", "name": "欧元兑美元", "sina": "fx_seurusd",
     "note": "欧元兑美元下跌（欧元贬值）反映美元相对走强，压制非美风险资产。"},
    {"symbol": "EURJPY=X", "name": "欧元兑日元", "sina": "fx_seurjpy",
     "note": "欧元兑日元反映欧洲与日本两大发达市场的相对强弱与套息交易风险。"},
    {"symbol": "GBPUSD=X", "name": "英镑兑美元", "sina": "fx_sgbpusd",
     "note": "英镑兑美元反映英国经济与货币政策预期，英央行立场影响欧元区与英镑资产。"},
    {"symbol": "AUDUSD=X", "name": "澳元兑美元", "sina": "fx_saudusd",
     "note": "澳元作为商品货币，与大宗商品价格、中国需求高度相关，是风险偏好晴雨表。"},
    {"symbol": "CAD=X", "name": "美元兑加元", "sina": "fx_susdcad",
     "note": "加元为石油货币，美元兑加元走强反映油价疲弱或避险情绪，压制加元资产。"},
    {"symbol": "CHF=X", "name": "美元兑瑞郎", "sina": "fx_susdchf",
     "note": "瑞郎是传统避险货币；美元兑瑞郎走弱反映避险资金流入瑞郎。"},
]


def _sina_idx(sina, sym, name):
    """新浪全球指数回退：hq_str_XX="名称,最新,涨跌点,涨跌幅,..."。"""
    try:
        r = net.get(_SINA_URL + sina, headers=se.HEADERS, timeout=10,
                    source_key="sina_realtime")
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, chg = float(p[1]), float(p[3])
        return {"symbol": sym, "name": name, "price": round(price, 2),
                "change_pct": chg, "source": "sina"}
    except Exception as e:
        log.warning("全球指数 %s 新浪回退失败: %s", name, e)
        return {"symbol": sym, "name": name, "price": None,
                "change_pct": None, "source": "error"}


def _sina_hk(sina, sym, name):
    """新浪港股回退：hq_str_hkXXXXX="EN,中文名,昨收,开,高,低,最新,涨跌额,涨跌幅,..."。"""
    try:
        r = net.get(_SINA_URL + sina, headers=se.HEADERS, timeout=10,
                    source_key="sina_realtime")
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, prev, chg = float(p[6]), float(p[2]), float(p[8])
        return {"symbol": sym, "name": p[1] or name, "price": round(price, 3),
                "change_pct": chg, "source": "sina"}
    except Exception as e:
        log.warning("港股 %s 新浪回退失败: %s", name, e)
        return {"symbol": sym, "name": name, "price": None,
                "change_pct": None, "source": "error"}


def _sina_cn_quote(code):
    """新浪 A股/ETF 实时价回退：hq_str_shXXXXXX="名称,今开,昨收,最新,最高,最低,..."。

    供 trade_engine / monte_carlo 在 search_asset（本地库）查不到时取实时价，
    修「查得到价却买不到/拟算不了」（债基/货基/小盘 ETF 不在本地宇宙库）。
    T1 缓存：成功写入 cache 表；新浪失败时回退最近缓存价并标 stale=True（休市/限流仍可拟算）。
    code: sh/sz+6位 或裸 6 位（5/6 开头→sh，其余→sz）。返回 (price, prev, name, stale) 或 None。
    """
    c = str(code or "").strip().lower()
    if re.fullmatch(r"\d{6}", c):
        c = ("sh" if c[0] in ("5", "6") else "sz") + c
    if not re.fullmatch(r"(sh|sz)\d{6}", c):
        return None
    ckey = "px_cn_" + c
    fresh = _consensus_cache_get(ckey, ttl=_SINA_QUOTE_TTL)
    if fresh and fresh.get("price"):
        return (float(fresh["price"]), float(fresh.get("prev") or fresh["price"]),
                fresh.get("name") or c, False)
    try:
        r = _sina_request(_SINA_URL + c)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if not p or not p[0]:
            return None  # 无效代码新浪返回空名称
        price, prev = float(p[3]), float(p[2])
        if price <= 0:
            return None
        _consensus_cache_set(ckey, {"price": price, "prev": prev, "name": p[0]})
        return (price, prev, p[0], False)
    except Exception as e:
        log.warning("A股/ETF 实时价回退失败 %s: %s", code, e)
        cached = _consensus_cache_get(ckey, ttl=10 * 86400)  # 最近价长 TTL，仅作降级
        if cached and cached.get("price"):
            log.info("A股/ETF %s 使用缓存价（stale）: %s", code, cached.get("price"))
            return (float(cached["price"]), float(cached.get("prev") or cached["price"]),
                    cached.get("name") or c, True)
        return None


def _sina_us_quote(symbol):
    """新浪美股/ETF 实时价回退：hq_str_gb_XXX="名称,最新,涨跌幅%,时间,..."。

    供 trade_engine 在 search_asset（本地库）查不到价时取美股实时价，修 T19「MCP 进程
    取得到、直连取不到」的报价源不一致。与 _sina_cn_quote 同规则：成功写 cache 表，
    新浪失败时回退最近缓存价并标 stale=True。p[2]=涨跌幅%，prev=price/(1+chg/100)。
    返回 (price, prev, name, stale) 或 None。
    """
    sym = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", sym) or sym.startswith(("SH", "SZ")):
        return None
    ckey = "px_us_" + sym
    fresh = _consensus_cache_get(ckey, ttl=_SINA_QUOTE_TTL)
    if fresh and fresh.get("price"):
        return (float(fresh["price"]), float(fresh.get("prev") or fresh["price"]),
                fresh.get("name") or sym, False)
    try:
        # 新浪 gb_ 接口要求小写代码（gb_AAPL 返回空，gb_aapl 才有数据）
        r = _sina_request(_SINA_URL + "gb_" + sym.lower())
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if not p or not p[0]:
            return None
        price, chg = float(p[1]), float(p[2])
        if price <= 0:
            return None
        prev = price / (1 + chg / 100) if chg else price
        _consensus_cache_set(ckey, {"price": price, "prev": prev, "name": p[0]})
        return (price, prev, p[0], False)
    except Exception as e:
        log.warning("美股实时价回退失败 %s: %s", symbol, e)
        cached = _consensus_cache_get(ckey, ttl=10 * 86400)
        if cached and cached.get("price"):
            log.info("美股 %s 使用缓存价（stale）: %s", symbol, cached.get("price"))
            return (float(cached["price"]), float(cached.get("prev") or cached["price"]),
                    cached.get("name") or sym, True)
        return None


def _sina_hk_quote(symbol):
    """新浪港股实时价回退：hq_str_rt_hkXXXXX="EN,中文名,昨收,开,高,低,最新,涨跌额,涨跌幅,..."。

    供 trade_engine 在 search_asset 查不到价时取港股实时价（T19 报价源一致）。返回
    (price, prev, name, stale) 或 None。裸 5 位自动补 hk 前缀；00700.HK 去后缀。
    """
    h = str(symbol or "").strip().upper()
    if h.endswith(".HK"):
        h = h[:-3]
    if re.fullmatch(r"\d{5}", h):
        h = "hk" + h
    if not re.fullmatch(r"hk\d{5}", h):
        return None
    ckey = "px_hk_" + h
    fresh = _consensus_cache_get(ckey, ttl=_SINA_QUOTE_TTL)
    if fresh and fresh.get("price"):
        return (float(fresh["price"]), float(fresh.get("prev") or fresh["price"]),
                fresh.get("name") or h, False)
    try:
        r = _sina_request(_SINA_URL + "rt_" + h)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        if not p or not p[1]:
            return None
        price, prev = float(p[6]), float(p[2])
        if price <= 0:
            return None
        _consensus_cache_set(ckey, {"price": price, "prev": prev, "name": p[1] or p[0]})
        return (price, prev, p[1] or p[0], False)
    except Exception as e:
        log.warning("港股实时价回退失败 %s: %s", symbol, e)
        cached = _consensus_cache_get(ckey, ttl=10 * 86400)
        if cached and cached.get("price"):
            log.info("港股 %s 使用缓存价（stale）: %s", symbol, cached.get("price"))
            return (float(cached["price"]), float(cached.get("prev") or cached["price"]),
                    cached.get("name") or h, True)
        return None


def _sina_fx(sina, sym, name, note):
    """新浪外汇回退：hq_str_fx_X="时间,昨收,开,最新,最高,最低,..."。"""
    try:
        r = _sina_request(_SINA_URL + sina)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        rate, prev = float(p[3]), float(p[1])
        chg = round((rate - prev) / prev * 100, 2) if prev else None
        return {"symbol": sym, "name": name, "rate": round(rate, 4),
                "change_pct": chg, "impact_note": note, "source": "sina"}
    except Exception as e:
        log.warning("汇率 %s 新浪回退失败: %s", name, e)
        return {"symbol": sym, "name": name, "rate": None,
                "change_pct": None, "impact_note": note, "source": "error"}


def _yf_batch(symbols):
    """yfinance 批量取收盘价：返回 {symbol:{last,prev}}。仅取最近几个交易日。

    统一用一次 download 批量拉取（逐个 Ticker 会成倍放大被限流概率）。
    """
    import yfinance as yf
    import pandas as pd
    if isinstance(symbols, str):
        symbols = [symbols]
    df = yf.download(symbols, period="5d", interval="1d",
                     progress=False, threads=False, auto_adjust=False)
    out = {}
    if df is None or df.empty:
        return out
    def _pick(close_series, sym):
        s = close_series.dropna()
        if len(s) == 0:
            return
        last = float(s.iloc[-1])
        prev = float(s.iloc[-2]) if len(s) >= 2 else None
        out[sym] = {"last": last, "prev": prev}
    if isinstance(df.columns, pd.MultiIndex):
        for sym in symbols:
            try:
                _pick(df["Close"][sym], sym)
            except Exception:
                continue
    else:
        try:
            _pick(df["Close"], symbols[0])
        except Exception:
            pass
    return out


@activity.task("全球指数/美股")
def get_global_markets():
    """get_global_markets（实现迁 monitor/domains/stock/tools.py，功能域拆分）。"""
    from body.intel.stock.tools import get_global_markets as _f
    return _f()



# 流动性标的（原 tools_api 模块级常量，S3 行情域拆分时被遗漏，此处恢复）。
_LIQUIDITY_INSTRUMENTS = [
    ("DX-Y.NYB", "美元指数 DXY", False),
    ("^TNX", "美债10年期收益率", True),
    ("^TYX", "美债30年期收益率", True),
    ("^IRX", "美债3月期收益率", True),
    ("BTC-USD", "比特币 BTC", False),
    ("GC=F", "COMEX黄金期货", False),
]


# 流动性标的的新浪回退映射：仅 DXY 与 COMEX 黄金期货在新浪有对应代码。
# 美债收益率(^TNX/^TYX/^IRX)与比特币(BTC-USD)新浪无对应，回退时诚实标 degraded，不伪造数值。
_LIQ_SINA_FALLBACK = {
    "DX-Y.NYB": {"sina": "DINIW", "last_i": 1, "prev_i": 7, "name_i": 9, "div": 1},
    "GC=F":     {"sina": "hf_GC", "last_i": 0, "prev_i": 7, "name_i": 13, "div": 1},
    # 新浪外盘 hf_BTC（比特币期货）字段结构同 hf_GC：现价0 / 昨收7 / 名称13
    "BTC-USD":  {"sina": "hf_BTC", "last_i": 0, "prev_i": 7, "name_i": 13, "div": 1},
}


def _sina_liquidity(sym):
    """新浪回退取单个流动性标的，返回 {last,prev} 或 None。"""
    spec = _LIQ_SINA_FALLBACK.get(sym)
    if not spec:
        return None
    try:
        r = creq.get(_SINA_URL + spec["sina"],
                     headers=se.HEADERS, impersonate="chrome", timeout=8)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        last = float(p[spec["last_i"]])
        prev = float(p[spec["prev_i"]]) if p[spec["prev_i"]] else None
        return {"last": last, "prev": prev}
    except Exception as e:
        log.warning("流动性 %s 新浪回退失败: %s", sym, e)
        return None


# 美债收益率回退：读已入库的东财数据（macro_series US_YLD_*）。库值已是真实百分比，
# ×10 模拟 yfinance ^TNX/^TYX 的 CBOE×10 格式，is_yield 的 /10 自动还原。
_BOND_YIELD_SID = {"^TNX": "US_YLD_10Y", "^TYX": "US_YLD_30Y"}


def _bond_yield_fallback(sym):
    """从 macro_series 读美债收益率最新两条（仅 10Y/30Y 有东财对应；3M 无境内源）。"""
    sid = _BOND_YIELD_SID.get(sym)
    if not sid:
        return None
    try:
        conn = get_conn("macro")
        try:
            rows = conn.execute(
                "SELECT date, value FROM macro_series WHERE series_id=? "
                "ORDER BY date DESC LIMIT 2", (sid,)).fetchall()
        finally:
            conn.close()
        if not rows or rows[0][1] is None:
            return None
        last = rows[0][1]
        prev = rows[1][1] if len(rows) > 1 and rows[1][1] is not None else None
        return {"last": last * 10, "prev": prev * 10 if prev is not None else None}
    except Exception as e:
        log.warning("流动性 %s 美债回退失败: %s", sym, e)
        return None


@activity.task("全球流动性")
def _fetch_liquidity_all():
    """现打网络拉取全球流动性代理指标（无缓存），返回 JSON 字符串。

    风险偏好粗判：美元跌 + 比特币涨 → risk-on；美元涨 + 比特币跌 → risk-off。
    yfinance 限流时 DXY/黄金期货走新浪回退；美债收益率/比特币无新浪对应则标
    degraded（source="不可用"），不伪造数值。慢源（现打网络）。
    """
    from body.external.webui import source_health as sh
    syms = [s for s, _, _ in _LIQUIDITY_INSTRUMENTS]
    yf_ok = False
    try:
        quotes = _yf_batch(syms)
        yf_ok = bool(quotes)
    except Exception as e:
        log.warning("全球流动性 yfinance 批量拉取失败: %s", e)
        quotes = {}
    items = []
    degraded = []
    for sym, name, is_yield in _LIQUIDITY_INSTRUMENTS:
        q = quotes.get(sym) or {}
        src = "yfinance"
        last, prev = q.get("last"), q.get("prev")
        if last is None:  # yfinance 被墙（境内常态）→ 回退：新浪(DXY/黄金/BTC) 或 库内东财美债(10Y/30Y)
            fb = _sina_liquidity(sym)
            if fb:
                last, prev, src = fb["last"], fb["prev"], "sina"
            else:
                fb = _bond_yield_fallback(sym)
                if fb:
                    last, prev, src = fb["last"], fb["prev"], "eastmoney"
        if last is None:
            unit = "%" if is_yield else ""
            items.append({"symbol": sym, "name": name, "level": None,
                          "change_pct": None, "unit": unit,
                          "source": "不可用"})
            degraded.append(name)
            continue
        level = round(last / 10, 3) if is_yield else round(last, 2)
        chg = round((last - prev) / prev * 100, 2) if prev else None
        items.append({"symbol": sym, "name": name, "level": level,
                      "change_pct": chg, "unit": "%" if is_yield else "",
                      "source": src})
    d = {it["symbol"]: it for it in items}
    dxy_chg = (d.get("DX-Y.NYB") or {}).get("change_pct")
    btc_chg = (d.get("BTC-USD") or {}).get("change_pct")
    appetite = "neutral"
    if dxy_chg is not None and btc_chg is not None:
        if dxy_chg < 0 and btc_chg > 0:
            appetite = "risk-on"
        elif dxy_chg > 0 and btc_chg < 0:
            appetite = "risk-off"
    # 主源 Yahoo 被墙是境内常态：DXY 与 COMEX 黄金有回退真值即视为数据可用，不误报不可达。
    usable = (any(it["symbol"] == "DX-Y.NYB" and it["source"] != "不可用" for it in items)
              and any(it["symbol"] == "GC=F" and it["source"] != "不可用" for it in items))
    sh.record("yfinance-流动性", usable,
              "" if usable else "主源 Yahoo 被墙且回退失败，DXY/黄金数据缺失")
    return json.dumps({"items": items, "risk_appetite": appetite,
                       "degraded": degraded}, ensure_ascii=False)


# 流动性缓存（stale-while-revalidate）。
# 原为 tools_api 模块级常量；S3 行情域拆分后 domains/stock/tools.py 也持有同名单例。
# 本门面 get_global_liquidity/_refresh_liquidity 仍直接用模块级 _liq_cache，需在此恢复。
_LIQ_TTL = 180
_liq_cache = {"ts": 0.0, "data": None}


def _refresh_liquidity():
    """后台刷新流动性缓存：stale-while-revalidate 的刷新端。"""
    try:
        _liq_cache["data"] = _fetch_liquidity_all()
        _liq_cache["ts"] = time.time()
    except Exception as e:
        log.warning("流动性后台刷新失败: %s", e)
    finally:
        _liq_cache["refreshing"] = False


def get_global_liquidity():
    """全球流动性代理指标（stale-while-revalidate 缓存）。返回 JSON 字符串。

    TTL 内直接返回缓存；过期立即返回旧值并后台刷新（不阻塞页面）。
    境内 yfinance 被墙限流是慢因，同步重拉会让页面等十几秒。
    """
    now = time.time()
    cache = _liq_cache
    if cache["data"] is not None:
        if now - cache["ts"] < server_config.get("cache.liquidity_ttl_sec", _LIQ_TTL):
            return cache["data"]
        if not cache.get("refreshing"):
            cache["refreshing"] = True
            threading.Thread(target=_refresh_liquidity, daemon=True).start()
        return cache["data"]
    data = _fetch_liquidity_all()
    cache["data"] = data
    cache["ts"] = now
    return data


def get_event_tag_counts(hours=24, item_limit=30, top_per_category=3):
    """get_event_tag_counts（实现迁 monitor/domains/geo/tools.py，功能域拆分）。"""
    from body.intel.geo.tools import get_event_tag_counts as _f
    return _f(hours=hours, item_limit=item_limit, top_per_category=top_per_category)



def get_macro_indicators(region="all"):
    """分区域宏观指标：近期政策事件 + 7 日政策频次（+ 美国利率/美元代理）。

    注：本地无 CPI/PMI 等经济数据源，故不产出该类数据（避免编造）；
    以「政策事件密度」与「利率/美元代理」作为宏观松紧的可得代理。
    返回 JSON 字符串：{"regions":{区域码:{recent_policies[], policy_count_7d,
    rates_proxy(仅US)}}, "note": str}。
    """
    # 原 tools_api 模块级常量（S4 宏观域拆分时被遗漏，此处恢复）。
    _MACRO_REGIONS = ("CN", "US", "EU", "JP")
    region = str(region or "all").strip().upper()
    regions = _MACRO_REGIONS if region in ("ALL", "") else (region,)
    conn = get_conn("policy")
    out = {}
    try:
        for rg in regions:
            recent = conn.execute(
                "SELECT title, source, publish_time FROM policies "
                "WHERE region=? ORDER BY publish_time DESC, id DESC LIMIT 5",
                (rg,)).fetchall()
            c7 = conn.execute(
                "SELECT COUNT(*) FROM policies WHERE region=? "
                "AND publish_time >= datetime('now', 'localtime', '-7 days')",
                (rg,)).fetchone()[0]
            out[rg] = {"recent_policies": [dict(r) for r in recent],
                       "policy_count_7d": c7}
    except sqlite3.OperationalError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    finally:
        conn.close()
    if "US" in out:
        try:
            liq = json.loads(get_global_liquidity())
            out["US"]["rates_proxy"] = {
                it["symbol"]: {"name": it["name"], "level": it["level"],
                               "change_pct": it["change_pct"]}
                for it in liq.get("items", [])
                if it["symbol"] in ("DX-Y.NYB", "^TNX", "^IRX")}
        except Exception as e:
            out["US"]["rates_proxy"] = {"error": str(e)}
    return json.dumps({"regions": out,
                       "note": "本地无 CPI/PMI 源，宏观松紧以政策频次+利率/美元代理衡量"},
                      ensure_ascii=False)


def get_macro_snapshot():
    """宏观仪表盘快照：真实 CPI/PMI/PPI/利率/VIX/LPR 等结构化序列（来自 macro_data）。

    返回 JSON 字符串：{series:{series_id:{name,unit,points[{date,value}...]}},
    real_rate, calendar_next, updated_at}。供 MacroAgent/IndustryAgent/VolatilityAgent 用。
    """
    try:
        from body.core.data_engine import macro_data
        return json.dumps(macro_data.get_macro_snapshot(), ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


def get_volatility():
    """波动率/恐慌代理：CBOE VIX（真实序列，来自 macro_data）+ 事件热度。

    VIX 无真值或过旧时诚实返回 error 字段（不估算）。返回 JSON 字符串。
    """
    out = {"vix": None, "vix_change_pct": None, "source": "error",
           "note": ""}
    try:
        from body.core.data_engine import macro_data
        ser = macro_data.get_macro_series("VIX", days=30)
        pts = ser.get("points") or []
        if len(pts) >= 2:
            last = float(pts[-1][1])
            prev = float(pts[-2][1])
            out = {"vix": round(last, 2),
                   "vix_change_pct": round((last - prev) / prev * 100, 2)
                   if prev else None,
                   "source": "CBOE官方CSV",
                   "note": "近30日真实收盘，非估算"}
        elif pts:
            out = {"vix": round(float(pts[-1][1]), 2),
                   "source": "CBOE官方CSV", "note": "仅1点，无涨跌可比"}
    except Exception as e:
        out["note"] = str(e)
    return json.dumps(out, ensure_ascii=False)


def quant_vix_percentile(series, window=None):
    """VIX 历史分位（恐慌程度）：委托 quant_calc 纯函数计算，Agent 只提交序列。

    返回 JSON 字符串；样本不足/零方差时 status=blocked（不估算）。
    """
    from body.core.crawler import quant_calc
    return json.dumps(quant_calc.vix_percentile(series, window=window),
                      ensure_ascii=False)


_TS_SNAP_TTL = 3600  # 科技行情快照 1h 内可用（服务重启后 DB 加载兜底）


def _ts_load_snap(name):
    """读情报快照（snap_ 前缀，tools.db cache 表）。返回 {"value","ts"} 或 None。"""
    try:
        conn = get_conn("shared")
        try:
            row = conn.execute("SELECT value, ts FROM cache WHERE key=?",
                               ("snap_" + name,)).fetchone()
            if not row:
                return None
            return {"value": json.loads(row["value"]), "ts": float(row["ts"] or 0)}
        finally:
            conn.close()
    except Exception:
        return None


def _ts_save_snap(name, value):
    """写情报快照到 shared.db cache 表（尽力而为，绝不抛异常）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         ("snap_" + name, json.dumps(value, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


_TS_BG = set()
_TS_BG_LOCK = threading.Lock()


def _ts_bg_once(name, target):
    """后台线程安全启动，同名任务去重。"""
    with _TS_BG_LOCK:
        if name in _TS_BG:
            return
        _TS_BG.add(name)

    def _run():
        try:
            target()
        except Exception:
            pass
        finally:
            with _TS_BG_LOCK:
                _TS_BG.discard(name)

    threading.Thread(target=_run, daemon=True).start()


def _ts_force_refresh():
    """后台强制刷新：删快照后重抓（避开快照兜底分支，真正拉新）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("DELETE FROM cache WHERE key='snap_tech_sector'")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    get_tech_sector_data()


def get_tech_sector_data():
    """get_tech_sector_data（实现迁 monitor/domains/ai/tools.py，功能域拆分）。"""
    from body.intel.ai.tools import get_tech_sector_data as _f
    return _f()



def get_tech_news(limit=10):
    """get_tech_news（实现迁 monitor/domains/ai/tools.py，功能域拆分）。"""
    from body.intel.ai.tools import get_tech_news as _f
    return _f(limit=limit)



def get_forex_data():
    """核心汇率对实时行情（美元指数、USDCNY、JPY、EURUSD）。返回极简 JSON 字符串。

    每个汇率对强制携带 impact_note（汇率变动对进出口及外资流向的影响）。
    返回 {"pairs":[{symbol,name,rate,change_pct,impact_note}], "impact_note":...}。
    """
    symbols = [p["symbol"] for p in _FOREX_PAIRS]
    quotes = {}
    try:
        quotes = _yf_batch(symbols)
    except Exception as e:
        log.warning("汇率 yfinance 批量拉取失败: %s", e)
    pairs = []
    for p in _FOREX_PAIRS:
        q = quotes.get(p["symbol"]) or {}
        rate, prev = q.get("last"), q.get("prev")
        if rate and prev:
            chg = round((rate - prev) / prev * 100, 2)
            pairs.append({"symbol": p["symbol"], "name": p["name"],
                          "rate": round(rate, 4), "change_pct": chg,
                          "impact_note": p.get("note") or _FX_IMPACT_NOTE,
                          "source": "yfinance"})
        else:  # yfinance 缺失 → 新浪回退
            pairs.append(_sina_fx(p["sina"], p["symbol"], p["name"],
                                  p.get("note") or _FX_IMPACT_NOTE))
    return json.dumps({"pairs": pairs, "impact_note": _FX_IMPACT_NOTE},
                      ensure_ascii=False)


def get_forex_pair(code):
    """查单个汇率对（供 --search / ForexAgent 定向查询）。code 如 'USDCNY'/'JPY'/'EURUSD'/'DXY'。

    返回 {found:bool, pair:{...}}。code 模糊匹配 yfinance 代码或展示名。
    """
    data = json.loads(get_forex_data())
    c = str(code or "").strip().upper()
    aliases = {"DXY": "DX-Y.NYB", "USDCNY": "USDCNY=X", "USDJPY": "JPY=X",
               "JPY": "JPY=X", "EURUSD": "EURUSD=X", "USDCNH": "USDCNH=X",
               "EURJPY": "EURJPY=X", "GBPUSD": "GBPUSD=X", "AUDUSD": "AUDUSD=X",
               "USDCAD": "CAD=X", "USDCHF": "CHF=X", "CAD": "CAD=X",
               "CHF": "CHF=X", "CNY": "USDCNY=X", "CNH": "USDCNH=X"}
    target = aliases.get(c, c)
    for p in data["pairs"]:
        if p["symbol"].upper() == target or p["name"].upper() == c \
                or target.rstrip("=X").upper() in p["symbol"].upper():
            return json.dumps({"found": True, "pair": p}, ensure_ascii=False)
    return json.dumps({"found": False, "query": code}, ensure_ascii=False)


def get_fx_currencies():
    """get_fx_currencies（实现迁 monitor/domains/fx/tools.py，功能域拆分）。"""
    from body.intel.fx.tools import get_fx_currencies as _f
    return _f()



def get_fx_history(base="USD", quote="CNY", days=365):
    """get_fx_history（实现迁 monitor/domains/fx/tools.py，功能域拆分）。"""
    from body.intel.fx.tools import get_fx_history as _f
    return _f(base=base, quote=quote, days=days)



# ================= 精确计算桥接（quant_calc） =================
# Agent 经这些 quant_* 工具获得真值；数值一律由 quant_calc 纯函数算出，
# 本层只做 JSON 序列化与调用留痕，供报告层引用，杜绝 LLM 编造数字。

def _quant_bridge(name, fn, payload):
    """统一桥接：记录调用 -> 调 quant_calc -> 记录结果状态 -> 回 JSON。"""
    log.info("[quant] call %s args=%s", name, payload)
    try:
        res = fn(**payload)
    except TypeError as e:
        res = {"status": "blocked", "reason": "参数不匹配: %s" % e}
    log.info("[quant] result %s status=%s", name, res.get("status"))
    return json.dumps(res, ensure_ascii=False)


def quant_real_rate(nominal, cpi):
    """费雪实际利率 (1+nominal)/(1+cpi)-1。"""
    return _quant_bridge("quant_real_rate", qc.real_rate,
                         {"nominal": nominal, "cpi": cpi})


def get_gold_nasdaq_closes(days=90):
    """黄金(GC=F)/纳指ETF(QQQ) 30 日相关性输入（实现迁 monitor/domains/gold/tools.py，S3 黄金域）。"""
    from body.intel.gold.tools import get_gold_nasdaq_closes as _f
    return _f(days=days)


def quant_corr_30d(series_a, series_b):
    """两列序列（如黄金/纳指ETF）的 30 日 Pearson 相关系数。"""
    return _quant_bridge("quant_corr_30d", qc.rolling_corr_30d,
                         {"series_a": series_a, "series_b": series_b})


def quant_rsi(prices, period=14):
    """Wilder RSI。"""
    return _quant_bridge("quant_rsi", qc.rsi, {"prices": prices, "period": period})


def quant_macd(prices):
    """MACD(12,26,9)。"""
    return _quant_bridge("quant_macd", qc.macd, {"prices": prices})


def quant_npv(rate, cashflows):
    """净现值 sum(cf_t/(1+rate)^t)。"""
    return _quant_bridge("quant_npv", qc.npv,
                         {"rate": rate, "cashflows": cashflows})


def _asset_hist_closes(asset, days):
    """取标的日线收盘序列：yfinance 优先，限流/空时回退境内新浪源。

    asset 为行情代码（GC=F/QQQ/^GSPC/sh510300/NVDA）；yfinance 无数据时：
    - 商品按新浪外盘期货映射回退（GC=F -> gold -> hf_GC 日K）；
    - A股/指数/ETF（sh/sz）走新浪 CN_MarketDataService 日K；
    - 美股走新浪 US_MinKService 日K。
    """
    import re
    try:
        hist = json.loads(get_recent_history([asset], days=days))
    except Exception as e:
        log.warning("历史取数失败（%s）: %s", asset, e)
        hist = {}
    closes = (hist.get("histories") or {}).get(asset) or []
    if closes:
        return closes
    key = re.sub(r"=.*$", "", (asset or "").upper())
    # T61：XAUUSD=X 现货黄金 → 新浪现货黄金（XAU，gold_spot）日线回退。
    # yfinance 限流时 `_atr_price` 依赖的 quant_asset_volatility 曾因此 blocked（fail-open 无风控），
    # 现货黄金 ATR 用新浪 XAU 日线可算（境内直连，与 GC 期金日线波动近似）。
    if key in ("XAUUSD", "XAU"):
        key = "XAU"
    # 裸 6 位 A股/ETF 代码规范到 sh/sz 前缀（5/6 开→sh，其余→sz），
    # 否则 A股分支正则 (SH|SZ)\d{6} 不匹配、误入美股分支返回空（如 159915/511010）。
    if re.fullmatch(r"\d{6}", key):
        key = ("SH" if key[0] in ("5", "6") else "SZ") + key
    for code, sym in _SINA_GLOBAL_SYMBOL.items():
        if sym.upper() == key:
            return [c for _, c in _sina_global_hist(code)]
    # A股 / 指数 / 场内 ETF：新浪 CN_MarketDataService 日K（境内直连）
    if re.fullmatch(r"(SH|SZ)\d{6}", key):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_cn(key.lower(), datalen=min(max(days, 30), 400))
            cs = [float(c) for c in df["close"].tolist() if c is not None]
            if cs:
                return cs
        except Exception as e:
            log.warning("A股日K回退失败(%s): %s", asset, e)
    # 美股 / 美股 ETF：新浪 US_MinKService 日K
    if re.fullmatch(r"[A-Z0-9.\^\-]+", key) and not key.startswith(("SH", "SZ")):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_us(key)
            cs = [float(c) for c in df["close"].tolist() if c is not None]
            if cs:
                return cs
        except Exception as e:
            log.warning("美股日K回退失败(%s): %s", asset, e)
    return closes


def quant_asset_volatility(asset, window=120, vol_method="sample"):
    """标的自身日收益波动率（日 std，非年化）。数据不足 -> blocked。

    asset 为行情代码（如 GC=F / QQQ / ^GSPC），取近 window+30 个交易日收盘算日收益 std。
    黄金等商品在 yfinance 限流时回退新浪外盘期货日线，境内可算。
    vol_method: "sample"（默认，固定样本标准差）| "ewma"（EWMA λ≈0.94）。
    """
    from body.core.crawler import monte_carlo
    try:
        closes = _asset_hist_closes(asset, window + 30)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    res = monte_carlo.daily_volatility(closes, window=window, vol_method=vol_method)
    log.info("[quant] asset_volatility %s method=%s -> %s", asset, vol_method, res.get("status"))
    return json.dumps(res, ensure_ascii=False)


def quant_asset_returns(asset, window=250):
    """标的自身历史真实日收益数组（Bootstrap 重采样源）。数据不足 -> blocked。

    复用 _asset_hist_closes（yfinance→新浪多级回退），不新建抓取；
    收益池供 monte_carlo_price_paths(returns=...) 重采样（非正态尾部，非 AI 生成）。
    """
    import numpy as np
    try:
        closes = _asset_hist_closes(asset, window + 1)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    if len(closes) < 3:
        return json.dumps({"status": "blocked",
                           "reason": "历史样本不足（%d 个收盘）" % len(closes)},
                          ensure_ascii=False)
    a = np.asarray(closes, dtype=float)
    rets = np.diff(a) / a[:-1]
    rets = rets[np.isfinite(rets)]
    if rets.size < monte_carlo_min_returns():
        return json.dumps({"status": "blocked",
                           "reason": "日收益样本不足 %d < %d" % (rets.size, monte_carlo_min_returns())},
                          ensure_ascii=False)
    log.info("[quant] asset_returns %s -> n=%d", asset, rets.size)
    return json.dumps({"status": "ok",
                       "returns": [round(float(x), 6) for x in rets.tolist()],
                       "n": int(rets.size)}, ensure_ascii=False)


# ===================== 归因完整性（attribution completeness）typed 引擎 =====================
# 分工（Agents propose / typed code computes）：LLM 只定性推演方向，
# 归因三键（beta_alpha / event_timing / technical_volume）由本模块从原始真值计算，绝不估算。
# 任一分量数据不足 -> 该键 None（fail-open 标注），绝不伪造数值；全部缺失即归因不完整。

# 基准默认映射：外汇 -> 美元指数，其余（黄金/原油/股票）-> 标普 500（不新建抓取）。
_BETA_BENCH_DEFAULT = {"USDCNY=X": "DX-Y.NYB", "USDCNH=X": "DX-Y.NYB",
                       "EURUSD=X": "DX-Y.NYB", "JPY=X": "DX-Y.NYB"}


def _default_benchmark(asset):
    """归因 beta 的默认基准：外汇 -> DX-Y.NYB，其余 -> ^GSPC。"""
    return _BETA_BENCH_DEFAULT.get(str(asset or "").upper(), "^GSPC")


def _bench_closes(bench, days):
    """基准日线：指定基准取不到时回退 SPY（标普 500 ETF 代理，新浪美股日 K 可取）。

    ^GSPC 指数在新浪 US 日 K 无映射（yfinance 限流时取不到），SPY 与其相关性 ~0.99，
    作为标普 500 代理可算归因 beta（不伪造，明确标注基准代理）。"""
    c = _asset_hist_closes(bench, days)
    if c:
        return c, bench
    if str(bench).upper() != "SPY":
        c2 = _asset_hist_closes("SPY", days)
        if c2:
            return c2, "SPY"
    return c, bench


def _norm_rsi(res):
    """quant_rsi 的 value 可能是 Fraction（exact/denom 大整数），归一化为 0-100 float。"""
    if not isinstance(res, dict):
        return res
    v = res.get("value")
    if isinstance(v, dict) and v.get("exact") is not None:
        try:
            from fractions import Fraction
            num = v["exact"]
            den = v.get("denom")
            val = float(Fraction(num) if den is None else Fraction(num, den))
            return {"status": "ok", "value": round(val, 2)}
        except Exception:
            return res
    if isinstance(v, (int, float)):
        return {"status": "ok", "value": round(float(v), 2)}
    return res


def quant_beta_alpha(asset, benchmark=None):
    """标的 vs 基准日收益的最小二乘回归：beta/alpha/r2。样本 <30 -> blocked。

    复用 _asset_hist_closes（yfinance→新浪多级回退），不新建抓取；
    benchmark 缺省按 _default_benchmark 映射（外汇→美元指数，其余→标普 500）。
    """
    import numpy as np
    bench = benchmark or _default_benchmark(asset)
    try:
        ca = _asset_hist_closes(asset, 200)
        cb, bench_used = _bench_closes(bench, 200)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    if len(ca) < 31 or len(cb) < 31:
        return json.dumps({"status": "blocked",
                           "reason": "历史样本不足 asset=%d bench=%d" % (len(ca), len(cb))},
                          ensure_ascii=False)
    a = np.asarray(ca[-120:], dtype=float)
    b = np.asarray(cb[-120:], dtype=float)
    n = min(len(a), len(b))
    a, b = a[-n:], b[-n:]
    ra = np.diff(a) / a[:-1]
    rb = np.diff(b) / b[:-1]
    ra = ra[np.isfinite(ra)]
    rb = rb[np.isfinite(rb)]
    n = min(len(ra), len(rb))
    ra, rb = ra[-n:], rb[-n:]
    if n < 30:
        return json.dumps({"status": "blocked",
                           "reason": "日收益样本不足 %d < 30" % n}, ensure_ascii=False)
    vx = rb.var()
    if vx <= 0:
        return json.dumps({"status": "blocked", "reason": "基准波动为零（无回归意义）"},
                          ensure_ascii=False)
    beta = float(np.cov(ra, rb)[0, 1] / vx)
    alpha = float(ra.mean() - beta * rb.mean())
    r2 = float(np.corrcoef(ra, rb)[0, 1] ** 2)
    log.info("[quant] beta_alpha %s vs %s -> beta=%.3f n=%d", asset, bench_used, beta, n)
    return json.dumps({"status": "ok", "asset": asset, "benchmark": bench_used,
                       "beta": round(beta, 4), "alpha": round(alpha, 5),
                       "r2": round(r2, 4), "n": int(n)}, ensure_ascii=False)


def _event_timing_hits(cal, now_dt, window):
    """近 window 小时（或 24 小时内临近）的高影响事件过滤。

    返回 [(datetime, event)] 候选（主函数取最近一次）；无命中返回空列表。
    """
    hit = []
    for e in (cal.get("events") or []):
        ts = e.get("time")
        if not ts:
            continue
        try:
            t = datetime.datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        dh = (now_dt - t).total_seconds() / 3600.0
        # 近 window 小时内已发生，或 24 小时内临近（未发生）
        if -24 <= dh <= window:
            hit.append((t, e))
    return hit


def _event_timing_moves(asset, t):
    """事件日前后标的移动量（typed 真值，非 LLM）。

    返回 (pre_move, post_move, direction)；行情不可对齐时相应为 None（不伪造）。
    """
    dated = _asset_hist_dated(asset, days=60)
    pre_move = post_move = direction = None
    p0 = p1 = p2 = None
    if len(dated) >= 3:
        ds = t.strftime("%Y-%m-%d")
        idx_before = idx_after = None
        for i, (d, _c) in enumerate(dated):
            if str(d)[:10] < ds:
                idx_before = i
        for i, (d, _c) in enumerate(dated):
            if str(d)[:10] >= ds:
                idx_after = i
                break
        if idx_before is not None and idx_before >= 1:
            p0 = float(dated[idx_before - 1][1])
            p1 = float(dated[idx_before][1])
        if idx_after is not None:
            p2 = float(dated[idx_after][1])
        if p0 and p1 and p0 > 0 and p1 > 0:
            pre_move = round((p1 - p0) / p0, 5)
        if pre_move is not None and p2 and p1 and p1 > 0:
            post_move = round((p2 - p1) / p1, 5)
            direction = ("up" if post_move > 0 else ("down" if post_move < 0 else "flat"))
    return pre_move, post_move, direction


def quant_event_timing(asset, window=72):
    """近 window 小时重大事件（macro_events 高影响）时点 vs 标的行情前/后移动。

    无事件 -> {"status": "ok", "event": None}（非 blocked，表示无时点信号）；
    事件存在但行情日期无法对齐 -> event 含 event_time/title，pre_move/post_move=None
    （不伪造移动方向）。事件用 macro_data.get_macro_calendar（macro_events 落库），
    行情复用 _asset_hist_closes / get_recent_history，不新建抓取。
    """
    from body.core.data_engine import macro_data
    now_s = timeutil.now_local()
    try:
        now_dt = datetime.datetime.strptime(now_s, "%Y-%m-%d %H:%M:%S")
    except Exception:
        now_dt = datetime.datetime.now()
    ndays = max(2, window // 24 + 2)
    cal = macro_data.get_macro_calendar(days=ndays, impact="high", limit=50)
    hit = _event_timing_hits(cal, now_dt, window)
    if not hit:
        return json.dumps({"status": "ok", "event": None}, ensure_ascii=False)
    t, e = max(hit, key=lambda x: x[0])  # 最近一次事件
    pre_move, post_move, direction = _event_timing_moves(asset, t)
    _note = (None if (pre_move is not None and post_move is not None)
             else ("事件尚未发生或无次日行情，仅给事件前走势" if pre_move is not None
                   else "行情日期未对齐，移动量未估算"))
    log.info("[quant] event_timing %s window=%s -> event=%s pre=%s post=%s",
             asset, window, bool(e), pre_move, post_move)
    return json.dumps({"status": "ok", "event": {
        "time": t.strftime("%Y-%m-%d %H:%M:%S"),
        "title": e.get("title"), "currency": e.get("currency"),
        "impact": e.get("impact"), "pre_move": pre_move,
        "post_move": post_move, "direction": direction, "note": _note}},
        ensure_ascii=False)


def _asset_hist_dated(asset, days=60):
    """带日期的日线序列 [(date, close)]：yfinance → 新浪商品/A股/美股多级回退。

    返回空列表表示不可得（不伪造日期）；新浪源含 date（商品 GlobalFuturesDailyKLine、
    A股/美股 stock_engine 日 K），供事件时点对齐使用。"""
    import re
    try:
        h = json.loads(get_recent_history([asset], days=days))
        hs = (h.get("histories") or {}).get(asset) or []
        ds = (h.get("dates") or {}).get(asset) or []
        if hs and ds and len(hs) == len(ds):
            return [(str(d), float(c)) for d, c in zip(ds, hs)]
    except Exception:
        pass
    key = re.sub(r"=.*$", "", (asset or "").upper())
    if key in ("XAUUSD", "XAU"):
        key = "XAU"
    if re.fullmatch(r"\d{6}", key):
        key = ("SH" if key[0] in ("5", "6") else "SZ") + key
    for code, sym in _SINA_GLOBAL_SYMBOL.items():
        if sym.upper() == key:
            d = _sina_global_hist(code)
            if d:
                return d[-days:]
    if re.fullmatch(r"(SH|SZ)\d{6}", key):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_cn(key.lower(), datalen=min(max(days, 30), 400))
            rows = [(str(r["date"]), float(r["close"])) for _, r in df.iterrows()
                    if r.get("close") is not None]
            if rows:
                return rows[-days:]
        except Exception:
            pass
    if re.fullmatch(r"[A-Z0-9.\^\-]+", key) and not key.startswith(("SH", "SZ")):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_us(key)
            rows = [(str(r["date"]), float(r["close"])) for _, r in df.iterrows()
                    if r.get("close") is not None]
            if rows:
                return rows[-days:]
        except Exception:
            pass
    return []


def _asset_hist_volume_ratio(asset):
    """近 20 交易日均量比（近 5 日 / 前 15 日）。量取不到 -> None（不伪造）。"""
    try:
        import yfinance as yf
        h = yf.Ticker(asset).history(period="40d", interval="1d")
        if h is None or h.empty or "Volume" not in h:
            return None
        vols = [float(v) for v in h["Volume"].dropna().tolist() if v and v > 0]
        if len(vols) < 20:
            return None
        recent = sum(vols[-5:]) / 5
        prior = sum(vols[-20:-5]) / 15
        if prior <= 0:
            return None
        return round(recent / prior, 3)
    except Exception as e:
        log.info("[quant] volume_ratio %s 不可得: %s", asset, type(e).__name__)
        return None


def quant_technical_volume(asset):
    """技术面+量能快照：RSI(14) + MACD(12,26,9) + 近 20 日均量比。

    rsi/macd 复用 quant_rsi/quant_macd（收盘）；量缺失 -> vol_ratio=None（仍给 rsi/macd，
    不伪造量能）；收盘样本 <26 -> blocked。"""
    try:
        closes = _asset_hist_closes(asset, 100)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    if len(closes) < 26:
        return json.dumps({"status": "blocked",
                           "reason": "历史样本不足 %d < 26" % len(closes)},
                          ensure_ascii=False)
    rsi = _norm_rsi(json.loads(quant_rsi(closes, period=14)))
    macd = json.loads(quant_macd(closes))
    vol_ratio = _asset_hist_volume_ratio(asset)
    log.info("[quant] technical_volume %s -> rsi=%s", asset, (rsi or {}).get("status"))
    return json.dumps({"status": "ok", "asset": asset,
                       "rsi": rsi, "macd": macd, "vol_ratio": vol_ratio},
                      ensure_ascii=False)


def monte_carlo_min_returns():
    """历史收益样本门槛（与 monte_carlo.MIN_BOOTSTRAP_SAMPLES 同步）。"""
    from body.core.crawler import monte_carlo
    return int(getattr(monte_carlo, "MIN_BOOTSTRAP_SAMPLES", 60))


def quant_monte_carlo(current_price, volatility, days=7, simulations=10000,
                      event_shock=None, render_chart=0, returns=None,
                      vol_model="hist", jump=None):
    """蒙特卡洛概率推演（GBM 全向量化）：预测未来价格区间。

    event_shock: {"prob","drift_shift","vol_multiplier","decay_rate"}（LLM 假设）或 None；
    render_chart: 0=仅数值 JSON；1=生成价格路径区间图并返回路径；
    returns: 历史真实日收益（Bootstrap 重采样源，见 quant_asset_returns）；
    vol_model: "hist"（固定 std）| "garch"（GARCH(1,1) 动态波动率，失败回退 hist）；
    jump: {"lambda","jump_mean","jump_std"}（默认关，跳跃扩散尾部增强）。
    返回 {"worst_case_5pct","median_50pct","best_case_95pct","probability_up",
          "chart_path","baseline_pct","event_shock_applied"} 或
          {"status":"blocked","reason":...}。
    """
    from body.core.crawler import monte_carlo
    log.info("[quant] call monte_carlo s0=%s vol=%s days=%s n=%s shock=%s render=%s returns=%s vol_model=%s jump=%s",
             current_price, volatility, days, simulations, event_shock, render_chart,
             (None if returns is None else len(returns)), vol_model, jump)
    res = monte_carlo.monte_carlo_price_paths(
        current_price, volatility, days=days, simulations=simulations,
        event_shock=event_shock, render_chart=render_chart, returns=returns,
        vol_model=vol_model, jump=jump)
    log.info("[quant] result monte_carlo status=%s", res.get("status", "ok"))
    return json.dumps(res, ensure_ascii=False)


# ===================== 预期差（Expectation Gap）引擎 =====================
# 分工（用户确认，不混用）：宏观日历 = 绝对预期差（forecast vs actual，typed 判定）；
# 新闻文本 = 辅助判断市场情绪偏向（鹰/鸽 + FedWatch 加息概率）。任一真值缺失 → blocked，
# 绝不回退 LLM 填补（防幻觉铁律）。

# 事件类型 → 宏观日历匹配规则（country + title 关键词）+ gap 口径 + 新闻检索词
_CONSENSUS_EVENT_RULES = {
    "fomc": {"country": "美国", "kw": ["fomc利率决策"], "kind": "rate", "news_kw": "加息"},
    "rate": {"country": "美国", "kw": ["fomc利率决策"], "kind": "rate", "news_kw": "加息"},
    "fed": {"country": "美国", "kw": ["fomc利率决策"], "kind": "rate", "news_kw": "加息"},
    "cpi": {"country": "美国", "kw": ["cpi同比"], "exclude": ["核心"], "kind": "pct", "news_kw": "美国 CPI 通胀"},
    # 核心CPI：总体/核心分离判定（§十）；kw 用「核心cpi」同时覆盖「核心cpi同比」等变体
    "core cpi": {"country": "美国", "kw": ["核心cpi"], "exclude": ["环比"], "kind": "pct", "news_kw": "美国 CPI 通胀"},
    "nfp": {"country": "美国", "kw": ["非农"], "exclude": ["劳动力", "生产力", "成本"], "kind": "pct", "news_kw": "非农"},
    "nonfarm": {"country": "美国", "kw": ["非农"], "exclude": ["劳动力", "生产力", "成本"], "kind": "pct", "news_kw": "非农"},
    "ppi": {"country": "美国", "kw": ["ppi同比"], "kind": "pct", "news_kw": "美国 PPI 生产者价格"},
    "pmi": {"country": "美国", "kw": ["pmi"], "kind": "pct", "news_kw": "美国 PMI 制造业"},
    # PCE（§十 通胀分域）：与 CPI 同为重大通胀数据；无 forecast/actual 时 consensus blocked，
    # 但 event_type 仍为 pce → 通胀分域 → 核心 CPI 一票否决仍可生效
    "pce": {"country": "美国", "kw": ["pce同比"], "kind": "pct", "news_kw": "美国 PCE 通胀"},
}
_MEET_TOL = {"rate": 0.05, "pct": 0.10}   # 符合预期容差：利率 5bp / 百分比数据 0.1pp
_PCT_RE = re.compile(r"(概率|可能性|加息概率|降息概率)[^\d\-]{0,12}(\d{1,3}(?:\.\d+)?)\s*%")
_HAWK_WORDS = ("加息", "鹰派", "收紧", "偏鹰", "上调", "紧缩")
_DOVE_WORDS = ("降息", "鸽派", "宽松", "偏鸽", "下调", "放水")


def _wscn_macro_rows(days=16):
    """华尔街见闻全球宏观日历（境内可达）：近 days 天条目。

    接口单次只允许 7 天，按周切片；返回原始条目列表，失败返回 None（不猜测）。
    """
    import datetime as _dt
    tz = _dt.timezone(_dt.timedelta(hours=8))
    now = _dt.datetime.now(tz)
    first, last = now.date() - _dt.timedelta(days=days), now.date()
    rows, cursor = [], first

    def _ts(d, hour=0):
        return int(_dt.datetime(d.year, d.month, d.day, hour, tzinfo=tz).timestamp())

    while cursor <= last:
        stop = min(cursor + _dt.timedelta(days=6), last)
        try:
            r = creq.get(_WSCN_MACRO_URL, params={"start": _ts(cursor), "end": _ts(stop, 23)},
                          timeout=20)
            p = r.json()
        except Exception as e:
            log.warning("[consensus] 宏观日历请求失败 %s~%s: %s", cursor, stop, e)
            return None
        items = (p.get("data") or {}).get("items") if isinstance(p, dict) else None
        if not isinstance(items, list):
            log.warning("[consensus] 宏观日历返回异常: %s", str(p)[:160])
            return None
        rows.extend(it for it in items if isinstance(it, dict) and it.get("id") is not None)
        cursor = stop + _dt.timedelta(days=1)
    return rows


def _consensus_from_macro(rule, et):
    """宏观日历 → 绝对预期差（forecast vs actual，typed 判定，无真值即 blocked）。"""
    rows = _wscn_macro_rows()
    if rows is None:
        return {"status": "blocked", "reason": "宏观日历请求失败"}
    kws = [k.lower() for k in rule["kw"]]
    excls = [x.lower() for x in rule.get("exclude", [])]
    cands = [it for it in rows
             if str(it.get("country")) == rule["country"]
             and any(k in str(it.get("title") or "").lower() for k in kws)
             and not any(x in str(it.get("title") or "").lower() for x in excls)]
    if not cands:
        return {"status": "blocked",
                "reason": "宏观日历无「%s」预期条目（可能临时取消或未收录）" % et}

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    fks, acts, titles, unit, period = [], [], [], "", ""
    for it in cands:
        f, a = _num(it.get("forecast")), _num(it.get("actual"))
        if f is None and a is None:
            continue
        if f is not None:
            fks.append(f)
        if a is not None:
            acts.append(a)
        titles.append(str(it.get("title") or ""))
        unit = str(it.get("unit") or "")
        period = str(it.get("period") or "")
    if not fks or not acts:
        return {"status": "blocked",
                "reason": "宏观日历缺 forecast/actual 真值（%s）" % "、".join(titles[:2])}
    exp_mid = sum(fks) / len(fks)
    act_mid = sum(acts) / len(acts)
    tol = _MEET_TOL.get(rule["kind"], 0.10)
    diff = act_mid - exp_mid
    gap = "meet" if abs(diff) <= tol else ("over" if diff > 0 else "under")
    log.info("[consensus] %s 宏观日历 %s 预期=%s 实际=%s 差=%+.3f gap=%s", et,
             "、".join(titles[:2]), exp_mid, act_mid, diff, gap)
    return {"status": "ok", "expected_value": exp_mid, "actual_value": act_mid,
            "gap": diff, "consensus_gap": gap, "unit": unit, "period": period,
            "title": "、".join(titles[:2]), "source": "wscn_macro"}


def _consensus_from_news(rule, et, keyword):
    """新闻 → 市场情绪偏向（辅助）：鹰/鸽计数 + FedWatch 加息概率文本。

    无明确情绪也无明确概率 → blocked（防幻觉，不用 LLM 知识填补）。
    """
    kw = str(keyword or "").strip() or rule["news_kw"]
    r = search_news(kw, limit=8)
    if isinstance(r, str):
        r = json.loads(r)
    news = r.get("news") or []
    if not news:
        return {"status": "blocked", "reason": "新闻库无「%s」相关条目" % kw}
    hawks = doves = 0
    ev_news = None
    price_in = None
    for n in news:
        blob = "%s %s" % (n.get("title") or "", n.get("summary") or "")
        if any(w in blob for w in _HAWK_WORDS):
            hawks += 1
        if any(w in blob for w in _DOVE_WORDS):
            doves += 1
        m = _PCT_RE.search(blob)
        if m and price_in is None:
            price_in = float(m.group(2))
            ev_news = n
    bias = "neutral"
    if hawks > doves:
        bias = "hawkish"
    elif doves > hawks:
        bias = "dovish"
    if bias == "neutral" and price_in is None:
        return {"status": "blocked",
                "reason": "新闻未呈现明确市场情绪或加息概率（防幻觉，不 LLM 填补）"}
    if ev_news is None:
        ev_news = news[0]
    return {"status": "ok", "market_bias": bias, "price_in_pct": price_in,
            "bias_hawk": hawks, "bias_dove": doves,
            "bias_evidence": str(ev_news.get("title") or "")[:120],
            "source": "news"}


def get_market_consensus(event_type, keyword=""):
    """一致预期真值（分层，不混用）：宏观日历定绝对预期差，新闻定市场情绪偏向。

    event_type: fomc/rate/fed/cpi/core cpi/nfp/nonfarm/ppi/pmi；其余 blocked。
    任一真值缺失（宏观日历无 forecast/actual，或新闻无明确情绪/概率）→ blocked。
    """
    et = str(event_type or "").strip().lower()
    rule = _CONSENSUS_EVENT_RULES.get(et)
    if not rule:
        log.info("[consensus] %r 无共识规则", et)
        return json.dumps({"status": "blocked",
                           "reason": "事件类型 %r 无共识规则（fomc/rate/fed/cpi/core cpi/"
                                      "nfp/nonfarm/ppi/pmi）" % event_type}, ensure_ascii=False)
    try:
        macro = _consensus_from_macro(rule, et)
    except Exception as e:
        macro = {"status": "blocked", "reason": str(e)}
    if macro.get("status") != "ok":
        log.info("[consensus] %s blocked(macro): %s", et, macro.get("reason"))
        return json.dumps({"status": "blocked", "event_type": et,
                           "reason": "一致预期不可得（宏观日历）：%s" % macro.get("reason", "")},
                          ensure_ascii=False)
    try:
        news = _consensus_from_news(rule, et, keyword)
    except Exception as e:
        news = {"status": "blocked", "reason": str(e)}
    if news.get("status") != "ok":
        log.info("[consensus] %s blocked(news): %s", et, news.get("reason"))
        return json.dumps({"status": "blocked", "event_type": et,
                           "reason": "市场情绪不可得（新闻）：%s" % news.get("reason", "")},
                          ensure_ascii=False)
    out = {"status": "ok", "event_type": et, "source": "wscn_macro+news",
            "as_of": time.strftime("%Y-%m-%d"),
            **{k: v for k, v in macro.items() if k != "source"},
            **{k: v for k, v in news.items() if k != "source"}}
    log.info("[consensus] %s ok gap=%s bias=%s price_in=%s", et, out["consensus_gap"],
             out["market_bias"], out["price_in_pct"])
    return json.dumps(out, ensure_ascii=False)


# ===================== 核心 CPI 一票否决真值（§十，typed code，不估算） =====================
# 口径（用户确认 2026-12-10）：core_cpi_up = (日历核心CPI gap==over) OR (FRED 同比走高)。
# 两者皆无真值 → core_cpi_up=None（不启用否决，也不得回退“总体符合→反转”）。
_INFLATION_EVENTS = ("cpi", "core cpi", "pce")
_FOMC_EVENTS = ("fomc", "rate", "fed")


def event_domain(event_type):
    """事件类型 → 分域（inflation/fomc/other）：通胀硬数据 vs FOMC 利率决议不混用（§十.2）。"""
    et = str(event_type or "").strip().lower()
    if et in _INFLATION_EVENTS:
        return "inflation"
    if et in _FOMC_EVENTS:
        return "fomc"
    return "other"


def get_core_cpi_status():
    """核心 CPI 一票否决真值（§十）：core_cpi_up = 日历 gap==over 或 FRED 同比走高。

    fail-closed：两者真值均不可得 → core_cpi_up=None（不估算、不启用否决）。
    日历真值：_consensus_from_macro(core cpi) 的 forecast/actual gap（超预期=over）。
    FRED 真值：CPILFESL 自动同比序列 CORE_CPI_YOY_US（最近 ≥3 期走高=up）。
    """
    core_gap = None
    gap_src = None
    try:
        cal = _consensus_from_macro(_CONSENSUS_EVENT_RULES["core cpi"], "core cpi")
        if isinstance(cal, dict) and cal.get("status") == "ok":
            core_gap = cal.get("consensus_gap")
            gap_src = {"expected": cal.get("expected_value"), "actual": cal.get("actual_value"),
                       "title": cal.get("title"), "source": "宏观日历"}
    except Exception as e:
        log.info("[consensus] core_cpi 日历 gap 取数失败: %s", e)
    yoy_trend = None
    yoy_latest = None
    yoy_series = []
    try:
        from body.core.data_engine import macro_data
        ser = macro_data.get_series_full("CORE_CPI_YOY_US", max_points=40)
        pts = [(d, float(v)) for d, v in (ser.get("points") or []) if v is not None]
        if len(pts) >= 4:
            yoy_latest = pts[-1][1]
            yoy_series = [v for _, v in pts[-4:]]
            if yoy_latest > pts[-4][1]:
                yoy_trend = "up"
            elif yoy_latest < pts[-4][1]:
                yoy_trend = "down"
            else:
                yoy_trend = "flat"
        elif pts:
            yoy_latest = pts[-1][1]
    except Exception as e:
        log.info("[consensus] core_cpi FRED 同比取数失败: %s", e)
    over = (core_gap == "over")
    rising = (yoy_trend == "up")
    if over or rising:
        core_cpi_up = True
    elif core_gap is None and yoy_trend is None:
        core_cpi_up = None  # 两者真值均缺 → fail-closed
    else:
        core_cpi_up = False
    anchors = []
    if core_gap is not None:
        anchors.append("日历核心CPI gap=%s" % core_gap)
    if yoy_trend is not None:
        anchors.append("FRED 同比趋势=%s(最新%.3f%%)" % (yoy_trend, yoy_latest or 0.0))
    out = {"status": "ok", "core_cpi_up": core_cpi_up, "core_gap": core_gap,
           "yoy_trend": yoy_trend, "yoy_latest": yoy_latest,
           "yoy_series": yoy_series, "calendar": gap_src,
           "anchors": "；".join(anchors) if anchors else "核心CPI 真值不可得",
           "as_of": time.strftime("%Y-%m-%d")}
    log.info("[consensus] core_cpi up=%s gap=%s yoy_trend=%s", core_cpi_up, core_gap, yoy_trend)
    return json.dumps(out, ensure_ascii=False)


def quant_core_cpi_veto(core_cpi_status):
    """核心 CPI 黏性 → 一票否决修正冲击（§十.4 typed 映射，越界 blocked）。

    仅 core_cpi_up=True 生效：drift_shift 负向（偏空）∈[-0.05,-0.02]、
    vol_multiplier∈[1.5,2.0]、reversal_warn 强制 False（压制“利空出尽”）。
    强度：超预期+走高 -0.05/2.0 > 单信号 -0.04/1.8 > 仅趋势走高 -0.025/1.5。
    """
    if not isinstance(core_cpi_status, dict) or core_cpi_status.get("core_cpi_up") is not True:
        return json.dumps({"status": "blocked",
                           "reason": "core_cpi_up 非 True，一票否决不适用"}, ensure_ascii=False)
    gap = core_cpi_status.get("core_gap")
    trend = core_cpi_status.get("yoy_trend")
    over = (gap == "over")
    rising = (trend == "up")
    if over and rising:
        drift, volm = -0.05, 2.0
    elif over or rising:
        drift, volm = -0.04, 1.8
    else:
        drift, volm = -0.025, 1.5  # core_cpi_up 由非 over/非 up 组合成 True 的兑底（理论上少见）
    if not (_MAX_DRIFT >= abs(drift) >= 0.02) or not (2.0 >= volm >= 1.5):
        log.info("[quant] core_cpi_veto blocked 越界 drift=%s vol=%s", drift, volm)
        return json.dumps({"status": "blocked", "reason": "否决映射越界 drift=%s vol=%s" % (drift, volm)},
                          ensure_ascii=False)
    why = []
    if over:
        why.append("核心CPI超预期")
    if rising:
        why.append("同比走高")
    reason = "一票否决：%s → 核心CPI 黏性偏空，压制利空出尽反转" % "＋".join(why)
    log.info("[quant] core_cpi_veto drift=%.3f vol=%.2f reversal=False", drift, volm)
    return json.dumps({"status": "ok", "core_cpi_up": True, "drift_shift": drift,
                       "vol_multiplier": volm, "reversal_warn": False,
                       "reversal_reason": reason}, ensure_ascii=False)


# 预期差 → 修正冲击参数（typed code 映射；LLM 只给等级，数值硬编码，不得自撰）
_EXPECTATION_GAP_MAP = {
    ("over", "down"): (-0.020, 1.50),
    ("over", "up"): (+0.020, 1.50),
    ("over", "flat"): (-0.010, 1.30),
    ("meet", "down"): (+0.010, 1.15),
    ("meet", "up"): (-0.010, 1.15),
    ("meet", "flat"): (0.0, 1.00),
    ("under", "down"): (+0.020, 1.50),
    ("under", "up"): (-0.020, 1.50),
    ("under", "flat"): (0.0, 1.00),
}
_MAX_DRIFT = 0.05


def _pre_trend_from_history(hist, threshold_pct=3.0, same_dir_ratio=0.80):
    """事件前单边趋势（真值判定，非 LLM）：近 N 日累计涨跌 |Δ|≥threshold_pct% 且
    ≥same_dir_ratio 交易日同向 → up/down，否则 flat；样本不足返回 None。"""
    pts = [float(c) for _, c in hist if c]
    if len(pts) < 3:
        return None
    rets = [b - a for a, b in zip(pts, pts[1:])]
    cum = (pts[-1] / pts[0] - 1.0) * 100
    if abs(cum) < threshold_pct:
        return "flat"
    tot = len(rets)
    if tot == 0:
        return "flat"
    pos = sum(1 for r in rets if r > 0)
    neg = sum(1 for r in rets if r < 0)
    if cum > 0 and pos / tot >= same_dir_ratio:
        return "up"
    if cum < 0 and neg / tot >= same_dir_ratio:
        return "down"
    return "flat"


def _resolve_expectation_trend(pre_trend, history, asset, history_days,
                               threshold_pct, same_dir_ratio):
    """事件前趋势解析（真值判定，非 LLM）：pre_trend 缺失时由历史判定。

    返回 (trend, trend_src)；trend ∈ up/down/flat，trend_src ∈ llm/history。
    """
    trend_src = "llm"
    if pre_trend is None:
        hist = history if history is not None else get_commodities_history(asset, days=history_days)
        pre_trend = _pre_trend_from_history(hist, threshold_pct, same_dir_ratio)
        trend_src = "history"
    trend = str(pre_trend or "").strip().lower()
    return trend, trend_src


def _expectation_gap_reversal(gap, trend):
    """预期差 → 反转警告与归因文案（typed 映射，非 LLM）。返回 (reversal, reason)。"""
    reversal, reason = _expectation_gap_reversal(gap, trend)
    return reversal, reason


def _expectation_gap_employment(drift, employment_divergence):
    """就业分歧（softening_early）→ 黄金偏多正向倾斜（仅就业事件传入）。

    倾斜后仍夹在 [-_MAX_DRIFT, _MAX_DRIFT]，不改既有映射。返回 (drift, emp_note)。
    """
    emp_note = ""
    if employment_divergence == "softening_early":
        drift = min(drift + 0.010, _MAX_DRIFT)
        emp_note = "就业软化早期信号（持续申请上行）→ 宽松前置，黄金偏多倾斜 +0.010"
    elif employment_divergence in ("tightening", "mixed"):
        emp_note = "就业分歧=%s，不额外倾斜" % employment_divergence
    return drift, emp_note


def quant_expectation_gap(consensus_gap, pre_trend=None, asset="gold",
                          history=None, history_days=7,
                          threshold_pct=3.0, same_dir_ratio=0.80,
                          employment_divergence=None):
    """预期差 → 修正后的 event_shock 冲击参数（typed code 映射，LLM 不产数值）。

    consensus_gap: over/meet/under（来自 get_market_consensus 真值）；
    pre_trend: up/down/flat（缺省由 get_commodities_history 真值判定）；
    history: 预取历史 [(date, close)]（避免重复抓取，测试注入）；
    employment_divergence: 就业分歧特征（get_employment_divergence 真值），
        softening_early（持续申请上行）=宽松前置信号 → 黄金偏多正向倾斜（仅就业事件传入）。
    返回 {drift_shift, vol_multiplier, reversal_warn, reversal_reason} 或 blocked。
    """
    gap = str(consensus_gap or "").strip().lower()
    if gap not in ("over", "meet", "under"):
        log.info("[quant] expectation_gap blocked gap=%r", consensus_gap)
        return json.dumps({"status": "blocked",
                           "reason": "consensus_gap %r 非法（over/meet/under）" % consensus_gap},
                          ensure_ascii=False)
    trend, trend_src = _resolve_expectation_trend(pre_trend, history, asset, history_days,
                                                  threshold_pct, same_dir_ratio)
    if trend not in ("up", "down", "flat"):
        log.info("[quant] expectation_gap blocked trend=%r", pre_trend)
        return json.dumps({"status": "blocked",
                           "reason": "pre_trend %r 非法（up/down/flat，须真值判定）" % pre_trend},
                          ensure_ascii=False)
    pair = _EXPECTATION_GAP_MAP.get((gap, trend))
    if pair is None:
        log.info("[quant] expectation_gap blocked 映射缺失 %s", (gap, trend))
        return json.dumps({"status": "blocked",
                           "reason": "映射表缺 (gap,trend)=(%s,%s)" % (gap, trend)},
                          ensure_ascii=False)
    drift, volm = pair
    if abs(drift) > _MAX_DRIFT or volm <= 0:
        log.info("[quant] expectation_gap blocked 映射越界 drift=%s vol=%s", drift, volm)
        return json.dumps({"status": "blocked",
                           "reason": "映射越界 drift=%s vol=%s" % (drift, volm)}, ensure_ascii=False)
    trend_cn = "单边下跌" if trend == "down" else ("单边上涨" if trend == "up" else "无单边趋势")
    if gap == "meet" and trend != "flat":
        reversal = True
        reason = ("利空出尽：符合预期 + 事件前%s → 空头回补" % trend_cn) if trend == "down" \
            else ("利多出尽：符合预期 + 事件前%s → 多头平仓" % trend_cn)
    else:
        reversal = False
        reason = "超预期 + 事件前%s → 趋势放大" % trend_cn if gap == "over" \
            else ("不及预期 + 事件前%s → 证伪修正" % trend_cn)
    drift, emp_note = _expectation_gap_employment(drift, employment_divergence)
    log.info("[quant] expectation_gap gap=%s trend=%s(%s) emp=%s -> drift=%+.4f vol=%.2f reversal=%s",
             gap, trend, trend_src, employment_divergence, drift, volm, reversal)
    return json.dumps({"status": "ok", "consensus_gap": gap, "pre_trend": trend,
                       "pre_trend_source": trend_src, "drift_shift": drift,
                       "vol_multiplier": volm, "reversal_warn": reversal,
                       "reversal_reason": reason,
                       "employment_divergence": employment_divergence,
                       "employment_note": emp_note}, ensure_ascii=False)


def get_employment_divergence(country="us"):
    """就业分歧解读（CCSA vs ICSA，typed code 非 LLM）：软化早期/收紧/混合 + 方向文案。

    方向判断以持续申请(CCSA)为准；softening_early = 软化早期信号。数据不足 fail-closed。
    """
    from body.core.data_engine import macro_data
    log.info("[quant] call get_employment_divergence country=%s", country)
    res = macro_data.get_employment_divergence(country=country)
    log.info("[quant] result employment_divergence divergence=%s ccsa=%s icsa=%s insuff=%s",
             res.get("divergence"), res.get("ccsa_direction"),
             res.get("icsa_direction"), res.get("data_insufficient"))
    return json.dumps(res, ensure_ascii=False)


# ===================== CME FedWatch 加息概率（FOMC 专用真值，§九） =====================
# 数据链路（实测）：cmegroup-tools.quikstrike.net
#   /User/QuikStrikeTools.aspx（取会话 insid/qsid）→ /User/QuikStrikeView.aspx（概率表 HTML）。
# 风控（FEDWATCH_STRESS_TEST.md）：必带 Referer/Origin（缺失 100% 被拒）；有效 QPS≤5；
#   单会话复用（不并发打 Tools.aspx）；失败退避 2s/4s/8s + error_page/5xx 重新初始化会话。
_CME_VIEWITEM = "IntegratedFedWatchTool"
_CME_UID = "lwolf"
_CME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_CME_HEADERS = {"User-Agent": _CME_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": str(apiconfig.get("cme", "fedwatch_home_url", "https://www.cmegroup.cn/fed-watch/")),
                "Origin": str(apiconfig.get("cme", "cme_home_url", "https://www.cmegroup.cn"))}
_CME_BACKOFFS = (2.0, 4.0, 8.0)
_FEDWATCH_CACHE_KEY = "cme_fedwatch_consensus"
_FEDWATCH_CACHE_TTL = 3 * 3600.0   # 3h（用户确认；远大于 QuikStrike 60s 刷新，出站频率≈1/3h）


def _cme_get(path, referer=None, timeout=30):
    """CME QuikStrike 请求：必带 Referer/Origin（缺失 100% 被拒）；检测 error_page。"""
    h = dict(_CME_HEADERS)
    if referer:
        h["Referer"] = referer
    r = creq.get(_CME_BASE + path, impersonate="chrome131", timeout=timeout,
                 verify=False, headers=h)
    r.raise_for_status()
    text = r.text
    if "ErrorPage.aspx" in text or "Access to QuikStrike has been denied" in text:
        raise RuntimeError("error_page（QuikStrike 拒绝访问，会话参数无效或缺请求头）")
    return text


def _cme_get_session():
    """步骤1：取会话缓存参数 insid/qsid（不并发调用，最易被拒端点）。"""
    text = _cme_get("/User/QuikStrikeTools.aspx?viewitemid=%s&userId=%s" % (_CME_VIEWITEM, _CME_UID))
    m = re.search(r"insid=(\d+)&qsid=([0-9a-f-]+)", text)
    if not m:
        raise RuntimeError("未取到 insid/qsid（会话初始化失败）")
    return m.group(1), m.group(2)


def _cme_parse(html):
    """步骤3：从 QuikStrike HTML 解析 FedWatch 概率（剥离自 test/fedwatch_api.py）。"""
    out = {}
    m = re.search(r"Target Rate Probabilities for ([^\"]+) Fed Meeting", html)
    out["meeting_date"] = m.group(1) if m else None
    m = re.search(r"Current target rate is ([\d\-]+)", html)
    out["current_target"] = m.group(1) if m else None
    m = re.search(r"Data as of ([^<]+?)<", html)
    out["data_as_of"] = m.group(1).strip() if m else None
    # 汇总：EASE / NO CHANGE / HIKE
    m = re.search(r'<td class="number">([\d.]+)\s*%</td>\s*<td class="number">([\d.]+)\s*%</td>\s*<td class="number">([\d.]+)\s*%</td>', html)
    if m:
        out["summary"] = {"ease": float(m.group(1)), "no_change": float(m.group(2)),
                          "hike": float(m.group(3))}
    # 合同信息：ZQ? 合约 + 到期日 + mid price
    m = re.search(r'<td class="center">(ZQ[A-Z]\d+)</td>\s*<td class="center">([^<]+)</td>\s*<td class="number">([\d.]+)</td>', html)
    if m:
        out["contract"] = {"symbol": m.group(1), "expires": m.group(2).strip(),
                           "mid_price": float(m.group(3))}
    # 概率明细表：区间 -> NOW / 1DAY / 1WEEK / 1MONTH
    rows = []
    for m in re.finditer(
            r'<td class="center">([\d]+-[\d]+)(?:\s*\(([^)]+)\))?\s*</td>\s*'
            r'<td class="number highlight">([\d.]+)%</td>\s*<td class="number">([\d.]+)%</td>\s*'
            r'<td class="number">([\d.]+)%</td>\s*<td class="number">([\d.]+)%</td>', html):
        rows.append({
            "range": m.group(1) + (" (Current)" if m.group(2) else ""),
            "is_current": bool(m.group(2)), "now_pct": float(m.group(3)), "day1_pct": float(m.group(4)),
            "week1_pct": float(m.group(5)), "month1_pct": float(m.group(6)),
        })
    out["probabilities"] = rows
    return out


def _cme_to_result(d):
    """提取下次会议日期、加息25bp概率、维持利率概率（对齐 fedwatch_api.to_result）。"""
    cur = d["current_target"] or ""
    cur_num = cur.split("-")[0].strip() if cur else ""
    hike = hold = None
    for r in d["probabilities"]:
        if r["is_current"]:
            hold = r["now_pct"]
        else:
            lo = r["range"].split("-")[0].strip()
            try:
                if int(lo) == int(cur_num) + 25:
                    hike = r["now_pct"]
            except ValueError:
                pass
    return {"next_meeting_date": d["meeting_date"], "hike_25bp_pct": hike,
            "hold_pct": hold, "current_target": cur, "data_as_of": d["data_as_of"],
            "contract": d.get("contract"), "summary": d.get("summary")}


def _fetch_cme_fedwatch_raw():
    """完整流程：会话 → 视图页 → 解析 → 三项真值。异常向上抛，由上层降级。"""
    insid, qsid = _cme_get_session()
    html = _cme_get("/User/QuikStrikeView.aspx?viewitemid=%s&userId=%s&insid=%s&qsid=%s"
                    % (_CME_VIEWITEM, _CME_UID, insid, qsid),
                    referer=_CME_BASE + "/User/QuikStrikeTools.aspx?viewitemid=%s&userId=%s"
                    % (_CME_VIEWITEM, _CME_UID))
    return _cme_to_result(_cme_parse(html))


def _consensus_cache_get(key, ttl):
    """SQLite 缓存读（未过期返回 dict，否则 None）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            row = conn.execute("SELECT value, ts FROM cache WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
        if row and row["ts"] is not None and (time.time() - float(row["ts"])) < ttl:
            d = json.loads(row["value"])
            d["_cache_ts"] = float(row["ts"])
            return d
    except Exception as e:
        log.warning("[consensus] 缓存读失败: %s", e)
    return None


def _consensus_cache_set(key, value):
    """SQLite 缓存写（INSERT OR REPLACE）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         (key, json.dumps(value, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("[consensus] 缓存写失败: %s", e)


def _fedwatch_fetch_raw():
    """CME FedWatch 原始抓取（带退避重试，异常不抛向上层）。

    返回 (raw, err)：raw 为成功字典或 None，err 为最后一次失败信息。
    """
    raw = None
    err = ""
    for i, wait in enumerate(_CME_BACKOFFS):
        try:
            raw = _fetch_cme_fedwatch_raw()
            break
        except Exception as e:
            err = str(e)
            log.warning("[consensus] fedwatch 抓取失败(%d/3): %s", i + 1, e)
            if i < len(_CME_BACKOFFS) - 1:
                time.sleep(wait)
    return raw, err


def _fedwatch_degrade():
    """降级源：华尔街见闻宏观日历（expected+actual 同口径判 gap）+ ForexFactory 预期值。

    返回 (mac, ff_forecast)；任一源失败降级为 {} / None（不抛出，交由上层判空）。
    """
    mac = {}
    try:
        mac = _consensus_from_macro(_CONSENSUS_EVENT_RULES["fomc"], "fomc")
    except Exception as e:
        log.warning("[consensus] 降级源华尔街见闻失败: %s", e)
    ff_forecast = None
    try:
        from body.core.data_engine import macro_data
        cal = macro_data.get_macro_calendar(days=7, impact="high")
        for ev in cal.get("events") or []:
            if "Federal Funds Rate" in str(ev.get("title") or ""):
                m2 = re.search(r"([\d.]+)\s*%", str(ev.get("forecast") or ""))
                if m2:
                    ff_forecast = float(m2.group(1))
                break
    except Exception as e:
        log.warning("[consensus] 降级源 ForexFactory 失败: %s", e)
    return mac, ff_forecast


def get_cme_fedwatch_consensus():
    """CME FedWatch 加息概率真值（FOMC 专用）+ SQLite 缓存（3h）+ 多级降级（Fail-safe）。

    成功 → 返回对齐 get_market_consensus 的结构（price_in_pct=hike_25bp_pct）；
    403/429/超时/error_page → 降级：华尔街见闻宏观日历（expected+actual 判 gap，同口径）
    + ForexFactory 预期值（备份）；仍失败 → blocked（fail-closed，绝不 LLM 填补）。
    """
    hit = _consensus_cache_get(_FEDWATCH_CACHE_KEY, _FEDWATCH_CACHE_TTL)
    if hit:
        log.info("[consensus] fedwatch cache hit age=%.0fs source=%s",
                 time.time() - hit.get("_cache_ts", time.time()), hit.get("source"))
        return json.dumps(hit, ensure_ascii=False)
    raw, err = _fedwatch_fetch_raw()
    if raw and raw.get("hike_25bp_pct") is not None:
        out = {"status": "ok", "event_type": "fomc", "source": "fedwatch",
               "expected_value": "加息 25bp", "price_in_pct": raw["hike_25bp_pct"],
               "hike_25bp_pct": raw["hike_25bp_pct"], "hold_pct": raw["hold_pct"],
               "next_meeting_date": raw["next_meeting_date"],
               "current_target": raw["current_target"], "data_as_of": raw.get("data_as_of"),
               "summary": raw.get("summary"),
               "as_of": time.strftime("%Y-%m-%d")}
        _consensus_cache_set(_FEDWATCH_CACHE_KEY, out)
        log.info("[consensus] fedwatch miss→fresh 加息25bp=%.1f%% hold=%.1f%%",
                 raw["hike_25bp_pct"], raw["hold_pct"] or -1)
        return json.dumps(out, ensure_ascii=False)
    # 降级：华尔街见闻宏观日历（expected+actual 同口径判 gap）+ ForexFactory 预期值（备份）
    log.warning("[consensus] fedwatch 抓取失败，降级宏观日历: %s", err or "无数据")
    mac, ff_forecast = _fedwatch_degrade()
    if mac.get("status") == "ok":
        out = {"status": "ok", "event_type": "fomc", "source": "wscn_macro",
               "expected_value": mac["expected_value"], "actual_value": mac["actual_value"],
               "consensus_gap": mac["consensus_gap"], "ff_forecast": ff_forecast,
               "fallback": "fedwatch_unavailable", "as_of": time.strftime("%Y-%m-%d")}
        log.info("[consensus] fedwatch 降级 ok gap=%s expected=%s actual=%s",
                 mac["consensus_gap"], mac["expected_value"], mac["actual_value"])
        return json.dumps(out, ensure_ascii=False)
    if ff_forecast is not None:
        out = {"status": "ok", "event_type": "fomc", "source": "forexfactory",
               "expected_value": ff_forecast, "consensus_gap": None,
               "fallback": "fedwatch_unavailable", "as_of": time.strftime("%Y-%m-%d")}
        log.info("[consensus] fedwatch 降级 ok（仅预期值）ff_forecast=%s", ff_forecast)
        return json.dumps(out, ensure_ascii=False)
    return json.dumps({"status": "blocked", "event_type": "fomc",
                       "reason": "CME FedWatch 与降级源（宏观日历/ForexFactory）均不可得：%s" % err},
                      ensure_ascii=False)


def get_recent_history(tickers, days=30):
    """取若干标的近 days 个交易日收盘序列（yfinance），供技术指标/相关性计算。

    返回 {"histories": {ticker: [close,...]}, "dates": {ticker: [date,...]},
    "source": "yfinance"|"error"}；histories 保持纯收盘列表（旧调用兼容），
    dates 供调用方做交易日对齐（不同市场休市日不同，长度不齐时按日期取交集）。
    失败优雅降级，不抛出。
    """
    tickers = tickers if isinstance(tickers, (list, tuple)) else [tickers]
    out, dates, ok = {}, {}, False
    try:
        import yfinance as yf
        for t in tickers:
            h = yf.Ticker(t).history(period="%dd" % days, interval="1d")
            closes, ds = [], []
            if h is not None and not h.empty and "Close" in h:
                sub = h["Close"].dropna()
                closes = [round(float(v), 4) for v in sub.tolist()]
                ds = [str(i)[:10] for i in sub.index]
            if closes:
                ok = True
            out[t] = closes
            dates[t] = ds
        return json.dumps({"histories": out, "dates": dates,
                           "source": "yfinance" if ok else "error"},
                          ensure_ascii=False)
    except Exception as e:
        log.warning("get_recent_history 失败: %s", e)
        return json.dumps({"histories": out, "dates": dates, "source": "error",
                           "error": str(e)}, ensure_ascii=False)


# ================= CLI（手动重建底座用） =================

# 宏观周期研究室支持的经济体 → (GDP 水平序列, 中文名)。
# 到当前：us/eu/jp（FRED 统计局直供）、cn（东方财富）、de/uk（akshare 金十）。
# 到当前（经 OECD SDMX 季度实际 GDP）：fr/kr/ca/it/es/nl/se/mx/id/au；in/br 非 OECD 或无季度源，当前相位 fail-closed。
CYCLE_ECON_SOURCES = {
    "us": ("US_GDP_REAL", "美国"), "eu": ("EU_GDP_REAL", "欧元区"), "jp": ("JP_GDP_REAL", "日本"),
    "cn": ("CN_GDP_REAL", "中国"), "de": ("DE_GDP_REAL", "德国"), "uk": ("UK_GDP_REAL", "英国"),
    "fr": ("FR_GDP_REAL", "法国"), "kr": ("KR_GDP_REAL", "韩国"), "ca": ("CA_GDP_REAL", "加拿大"),
    "in": ("IN_GDP_REAL", "印度"), "it": ("IT_GDP_REAL", "意大利"), "es": ("ES_GDP_REAL", "西班牙"),
    "nl": ("NL_GDP_REAL", "荷兰"), "se": ("SE_GDP_REAL", "瑞典"), "br": ("BR_GDP_REAL", "巴西"),
    "mx": ("MX_GDP_REAL", "墨西哥"), "id": ("ID_GDP_REAL", "印尼"), "au": ("AU_GDP_REAL", "澳大利亚"),
}
# 默认出曲线对比图的经济体（核心 9 国，均到当前；WebUI 周期页可多选其余到当前的经济体）
CYCLE_ECON_CURRENT = ["us", "eu", "jp", "cn", "de", "uk", "fr", "kr", "ca"]


def quant_cycle_phase(economies=None):
    """多周期共振相位（宏观周期研究室）：康波/基钦/朱格拉/库兹涅茨 + 达利欧债务周期 + 普林格阶段。

    从真实序列（macro_series：FRED/东方财富/akshare）取数，委托 cycle_calc.compute_snapshot 纯函数计算；
    历史节点（2000 互联网泡沫/2008 次贷/2020 疫情等）时间戳为硬编码事实库，节点状态按真实序列算。
    数据不足一律 fail-closed（blocked），绝不估算。返回 JSON 字符串。
    economies: 默认全部经济体；无当前季度源的（in/br）当前相位 fail-closed。
    """
    from body.core.data_engine import macro_data
    from body.core.crawler import cycle_calc
    econ_src = CYCLE_ECON_SOURCES
    if economies is None:
        economies = list(CYCLE_ECON_SOURCES)
    econ = {}
    for eid in economies:
        sid, zh = econ_src.get(eid, (None, None))
        if not sid:
            continue
        r = macro_data.get_series_full(sid)
        pts = r.get("points") or []
        if pts:
            econ[eid] = {"name": zh, "dates": [p[0] for p in pts],
                         "values": [p[1] for p in pts], "freq": "quarterly"}
    if not econ:
        return json.dumps({"status": "blocked", "reason": "无可用经济体序列"},
                          ensure_ascii=False)

    def _ser(sid):
        r = macro_data.get_series_full(sid)
        pts = r.get("points") or []
        return {"dates": [p[0] for p in pts], "values": [p[1] for p in pts]} if pts else None

    aux = {"gdp_real": _ser("US_GDP_REAL"), "bus_loans": _ser("US_BUS_LOANS"),
           "ffr": _ser("US_FFR"),
           "cpi_by_econ": {"us": _ser("CPI_YOY_US"), "eu": _ser("CPI_YOY_EZ"),
                           "cn": _ser("CN_CPI_YOY"), "de": _ser("DE_CPI_YOY"),
                           "uk": _ser("GB_CPI_YOY"), "fr": _ser("FR_CPI_YOY")}}
    res = cycle_calc.compute_snapshot(econ, aux=aux)
    # T68 大宗商品因子旁路（金银比/铜油比/商品广度）：商品日K 窗口不足以做长周期滤波，
    # 故不喂 cycle_phase，作为独立短周期因子附带返回；fail-closed 不估算。
    try:
        from body.core.crawler import commodity_factors as _cf
        res["commodity"] = _cf.snapshot()
    except Exception:
        res["commodity"] = {"status": "blocked", "reason": "商品因子计算失败"}
    return json.dumps(res, ensure_ascii=False)


def get_cycle_curves(series_id="US_GDP_REAL", economies=None):
    """多周期绘图数据：取真实 GDP 序列 → 季度重采样 → 同比折年率 + 各周期滤波曲线。

    委托 cycle_calc 纯函数（零 I/O）；无数据返回 blocked。供 WebUI 周期页与 MCP 用。
    """
    from body.core.crawler import cycle_calc
    from body.core.data_engine import macro_data
    econ_map = CYCLE_ECON_SOURCES
    if economies is None:
        economies = [series_id] if series_id != "US_GDP_REAL" else list(CYCLE_ECON_CURRENT)
    out = {}
    for eid in economies:
        sid = econ_map.get(eid, (series_id, series_id))[0]
        pts = macro_data.get_series_full(sid).get("points") or []
        if not pts:
            out[eid] = {"status": "blocked", "reason": "无序列 %s" % sid}
            continue
        qd, qv = cycle_calc.resample_quarterly([p[0] for p in pts], [p[1] for p in pts])
        out[eid] = cycle_calc.cycle_curves(qv, qd)
        if out[eid].get("status") == "ok":
            out[eid]["name"] = econ_map.get(eid, (sid, sid))[1]
    return json.dumps(out, ensure_ascii=False)


# ---------------- 模拟交易只读桥接（供子 Agent 白名单）----------------
# 铁律：这里只暴露“只读”账户/持仓汇总，供子 Agent 提供背景信息；
# 绝不暴露 open/close/trade 写接口（写权限仅归确定性编排/finance-macro MCP 的 trade 工具）。


def get_account_summary():
    """当前活跃模拟账户概览（只读）：现金/净值/总盈亏/胜率/模式/止损线。

    子 Agent 用于只读总结持仓背景，不含任何交易动作。无活跃账户 → found=False。
    """
    try:
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account()
        if not acc:
            return {"found": False, "note": "无活跃模拟账户"}
        s = te.account_summary(acc["id"])
        if s.get("status") != "ok":
            return {"found": False, "note": s.get("reason", "unavailable")}
        return {"found": True, "account_id": s["account_id"], "mode": s["mode"],
                "initial_capital": s["initial_capital"], "cash": s["cash"],
                "equity": s["equity"], "total_pnl": s["total_pnl"],
                "pnl_pct": s["pnl_pct"], "win_rate": s["win_rate"],
                "closed_count": s["closed_count"], "open_positions": s["open_positions"],
                "stop_loss_line": s["stop_loss_line"], "profit_target": s["profit_target"],
                "note": "模拟盘，仅供验证预测胜率，不构成投资建议"}
    except Exception as e:
        return {"found": False, "note": f"account_summary_unavailable:{e}"}


def get_position_detail():
    """当前活跃模拟账户逐笔持仓（只读）：标的/方向/数量/开仓价/现价/浮盈亏/仓位占比。"""
    try:
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account()
        if not acc:
            return {"found": False, "note": "无活跃模拟账户"}
        d = te.position_detail(acc["id"])
        if d.get("status") != "ok":
            return {"found": False, "note": d.get("reason", "unavailable")}
        return {"found": True, "account_id": d["account_id"], "equity": d["equity"],
                "price_ok": d["price_ok"], "positions": d["positions"],
                "note": "模拟盘，仅供验证预测胜率"}
    except Exception as e:
        return {"found": False, "note": f"position_detail_unavailable:{e}"}


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="数据底座抓取入库")
    p.add_argument("--all", action="store_true", help="全量抓取新闻+股票+基金+政策")
    p.add_argument("--news", action="store_true")
    p.add_argument("--news-rss", action="store_true", help="全球新闻 RSS 入库")
    p.add_argument("--stocks", action="store_true")
    p.add_argument("--global-stocks", action="store_true", help="全球股市(港股/日股/欧股)入库")
    p.add_argument("--funds", action="store_true")
    p.add_argument("--policies", action="store_true")
    a = p.parse_args()
    if a.all:
        print(json.dumps(ingest_all(), ensure_ascii=False, indent=2))
    else:
        if a.news:
            ingest_news_akshare()
        if a.news_rss:
            ingest_news_rss()
        if a.stocks:
            ingest_stocks()
        if a.global_stocks:
            ingest_global_stocks()
        if a.funds:
            ingest_funds()
        if a.policies:
            ingest_policies()
        if not (a.news or a.news_rss or a.stocks or a.global_stocks
                or a.funds or a.policies):
            p.print_help()
