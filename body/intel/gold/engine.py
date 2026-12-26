"""黄金域（S3）· 引擎（gold_minute 自建分时采集）。

从 monitor/market_data.py 迁入 _gold_minute_conn / gold_minute_sample / gold_minute_series；
从 monitor/webapp/main.py 迁入 gold_minute_loop（参数化 stop_event，供 webapp 调度）。

gold_minute.db 自建分时序列（新浪 hf_XAU 现货价，每 GOLD_MINUTE_SEC 秒一次；东财分钟源被墙
时供金价走势页分时视图回退）。采集辅助（_sina_gold_spot/GOLD_MINUTE_SAMPLE_SEC/GOLD_MINUTE_DB/
DATA_DIR）暂委托 market_data（随共享层下沉迁 _shared）。

对外：gold_minute_sample(force) / gold_minute_series(klt, limit) / gold_minute_loop(stop_event)
"""
import datetime
import logging
import os
import sqlite3

from body.core.crawler import market_data as md

log = logging.getLogger("domains.gold.engine")

# 依赖（暂委托 market_data；随共享层下沉迁 _shared）
DATA_DIR = md.DATA_DIR
GOLD_MINUTE_DB = md.GOLD_MINUTE_DB
GOLD_MINUTE_SAMPLE_SEC = md.GOLD_MINUTE_SAMPLE_SEC
_sina_gold_spot = md._sina_gold_spot


def _gold_minute_conn():
    """自建分时库连接（建表）。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(GOLD_MINUTE_DB)
    conn.execute("CREATE TABLE IF NOT EXISTS gold_minute"
                 "(ts TEXT PRIMARY KEY, price REAL)")
    conn.commit()
    return conn


def gold_minute_sample(force=False):
    """采集一次新浪 hf_XAU 现货价并落库。节流：同分钟内不重复打新浪（除非 force）。

    返回 (ts, price) 或 None（新浪取不到 / 本分钟内已采过）。"""
    now = datetime.datetime.now()
    cur_min = now.strftime("%Y-%m-%d %H:%M")
    if not force:
        conn = _gold_minute_conn()
        try:
            row = conn.execute("SELECT ts FROM gold_minute ORDER BY ts DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        if row and row[0] == cur_min and (now - datetime.datetime.strptime(
                row[0], "%Y-%m-%d %H:%M")).total_seconds() < GOLD_MINUTE_SAMPLE_SEC:
            return None
    spot = _sina_gold_spot()
    if not spot:
        return None
    conn = _gold_minute_conn()
    try:
        conn.execute("INSERT OR REPLACE INTO gold_minute(ts, price) VALUES(?,?)",
                     (cur_min, spot))
        conn.commit()
    finally:
        conn.close()
    return (cur_min, spot)


def gold_minute_series(klt=1, limit=1500):
    """读本地自建分时序列，按 klt 重采样。返回 [[dt, price], ...] 升序。

    klt=1 仅返回当日（对齐 UI「当日分时」）；5/60 为 5 分钟/小时桶末价。无数据返回 []。
    """
    conn = _gold_minute_conn()
    try:
        rows = conn.execute("SELECT ts, price FROM gold_minute ORDER BY ts").fetchall()
    finally:
        conn.close()
    if not rows:
        return []
    if klt == 1:
        today = datetime.date.today().isoformat()
        return [[ts, p] for ts, p in rows if ts.startswith(today)][-limit:]
    buckets = {}
    for ts, price in rows:
        try:
            dt = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        buckets[dt.replace(minute=(dt.minute // klt) * klt)] = price
    pts = [[b.strftime("%Y-%m-%d %H:%M"), v] for b, v in sorted(buckets.items())]
    return pts[-limit:]


def gold_minute_loop(stop_event, interval_sec=None):
    """黄金自建分时采集守护：每 interval 秒采一次新浪 hf_XAU 现货落库。

    stop_event: 线程停止事件（由 webapp 传入，控制进程退出）。interval_sec<=0 关闭。
    """
    interval = int(interval_sec if interval_sec is not None
                   else os.environ.get("GOLD_MINUTE_SEC", "60"))
    if interval <= 0:
        log.info("黄金分钟采集已关闭（GOLD_MINUTE_SEC<=0）")
        return
    log.info("黄金分钟采集线程就绪，间隔 %ds", interval)
    while not stop_event.is_set():
        if stop_event.wait(timeout=interval):
            break
        try:
            s = gold_minute_sample()
            if s:
                log.info("黄金分钟采样 %s %.2f", s[0], s[1])
        except Exception as e:
            log.error("黄金分钟采集失败: %s", e)
    log.info("黄金分钟采集线程退出")


# ---------- 统一情报模块骨架：清洗/适配/存库（供 GoldModule 复用，不改现有 fetch_gold） ----------

def _adapt_gold_item(item):
    """单条现货/ETF 条目字段归一适配（gold 特有）。

    从 fetch_gold 输出条目抽出归一逻辑，供 GoldModule._adapt / _clean_gold 复用；
    返回新 dict（不改调用方原条目）；price 无法解析 → price=None（fail-closed 不伪造）。
    """
    it = dict(item or {})
    for k in ("symbol", "code", "source", "note", "name"):
        if isinstance(it.get(k), str):
            it[k] = it[k].strip()
    p = it.get("price")
    if p is not None:
        try:
            it["price"] = float(p)
        except (TypeError, ValueError):
            it["price"] = None
    return it


def _clean_gold(raw):
    """批量清洗：对 fetch_gold 输出 {spot, etf} 各条做 _adapt_gold_item 归一。

    保留结构 {spot, etf}（None 保留，与 fetch_gold 一致）；spot/etf 为 None 或
    price=None 仍保留，由调用方按 fail-closed 处理（不伪造任何数值）。
    """
    raw = raw or {}
    cleaned = {}
    for key in ("spot", "etf"):
        item = raw.get(key)
        cleaned[key] = _adapt_gold_item(item) if item else item
    return cleaned


def store_gold_snapshot(cleaned):
    """落库现货快照到 gold_minute 表（复用现有 schema，不新增表/列）。

    取 cleaned['spot']['price']，INSERT OR REPLACE 进 gold_minute(ts, price)（分钟键）；
    无现货价 → 0（fail-closed，不入库）。返回入库数（0/1）。
    """
    spot = (cleaned or {}).get("spot") or {}
    price = spot.get("price")
    if price is None:
        return 0
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    conn = _gold_minute_conn()
    try:
        conn.execute("INSERT OR REPLACE INTO gold_minute(ts, price) VALUES(?,?)",
                     (ts, float(price)))
        conn.commit()
    finally:
        conn.close()
    return 1
