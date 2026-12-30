"""全市场宇宙引擎：把 A股全市场 + 场内 ETF 全量 快照入库，扩充 /stocks、/funds 覆盖面。

设计要点
- 数据源绕开东方财富 push2（易限流）：A股用 ak.stock_zh_a_spot_sina（新浪，一次全量，代码已带 sh/sz/bj 前缀），
  ETF 用 ak.fund_etf_category_sina（新浪，一次全量且自带最新价/涨跌幅）。
- 只做「快照报价」入库（价格/涨跌/昨收/成交量），**不逐只拉 K 线**——全市场算 RSI/MACD/均线需 5583 次单只请求，不可行。
  自选清单（stock_engine.STOCKS / fund_engine）仍由各自 run_cycle 计算 K 线与技术指标。
- 用 SQLite UPSERT：新增行指标列为 NULL（在「全部/A股」列表出现、按价格涨跌排序、分页），
  已存在的自选行**只刷新报价列、保留技术指标列**（ma5/ma20/rsi/macd/... 不被清空）。
- 供 webapp 启动后台线程调用：ingest_all_universe()（首次全量）+ 可选周期 refresh_universe_quotes()（仅报价增量）。
"""
import hashlib
import logging
import os
import sqlite3

import akshare as ak
from body.utils import apiconfig
from curl_cffi import requests as creq
from body.utils import net

from body.utils import timeutil
from body.core.data_engine import fund_engine as fe
from body.intel.news.engine import DB_PATH, get_conn
from body.core.data_engine import stock_engine as se

log = logging.getLogger("universe")

STOCK_DB = se.DB_PATH
FUND_DB = fe.DB_PATH
TOOLS_DB = os.path.join(os.path.dirname(STOCK_DB), "tools.db")
NEWS_DB = DB_PATH
UNIVERSE_SOURCE = "ak.stock_zh_a_spot_sina / ak.fund_etf_category_sina"


def _chunk(seq, n=400):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---------------- A股全市场 ----------------

def ingest_stock_universe_cn(db_path=STOCK_DB):
    """全市场 A股 快照入库 stock_latest。返回入库条数。指标列对已存在行保持不变。"""
    df = ak.stock_zh_a_spot_sina()  # 代码/名称/最新价/涨跌额/涨跌幅/昨收/成交量...
    now = timeutil.now_local()
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        sym = str(d.get("代码") or "").strip()
        price = d.get("最新价")
        if not sym or price is None or price != price:  # 停牌/空价跳过
            continue
        prev = d.get("昨收") or 0.0
        chg = d.get("涨跌额")
        chg_pct = d.get("涨跌幅")
        # bars/updated_at 各归其位：bars 为 NULL（无日K），updated_at 为抓取时间
        rows.append((sym, d.get("名称") or sym, "A股", float(price), float(prev or 0),
                     float(chg) if chg == chg else None,
                     float(chg_pct) if chg_pct == chg_pct else None, None, now))
    conn = se.get_conn(db_path)  # WAL + busy_timeout 30s，避免与守护写锁竞争
    try:
        total = 0
        for part in _chunk(rows):
            conn.executemany(
                "INSERT INTO stock_latest "
                "(symbol,name,market,price,prev_close,change,change_pct,bars,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol) DO UPDATE SET "
                "name=excluded.name, market=excluded.market, price=excluded.price, "
                "prev_close=excluded.prev_close, change=excluded.change, "
                "change_pct=excluded.change_pct, updated_at=excluded.updated_at",
                part)
            total += len(part)
        conn.commit()
        log.info("[universe] A股全市场入库 %d 只", total)
        return total
    finally:
        conn.close()


# ---------------- 场内 ETF 全量 ----------------

def ingest_fund_universe_etf(db_path=FUND_DB):
    """全量场内 ETF 快照入库 fund_data（新浪自带最新价/涨跌幅）。返回入库条数。"""
    df = ak.fund_etf_category_sina(symbol="ETF基金")  # 代码/名称/最新价/涨跌幅/昨收...
    now = timeutil.now_local()
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        code = str(d.get("代码") or "").strip()
        price = d.get("最新价")
        if not code or price is None or price != price:
            continue
        chg_pct = d.get("涨跌幅")
        rows.append((code, d.get("名称") or code, "etf", float(price),
                     float(chg_pct) if chg_pct == chg_pct else None,
                     d.get("成交量"), d.get("成交额"), now))
    conn = fe.get_conn(db_path)  # WAL + busy_timeout 30s，避免与守护写锁竞争
    try:
        total = 0
        for part in _chunk(rows):
            conn.executemany(
                "INSERT INTO fund_data "
                "(code,name,type,price,change_pct,volume,amount,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET "
                "name=excluded.name, type=excluded.type, price=excluded.price, "
                "change_pct=excluded.change_pct, volume=excluded.volume, "
                "amount=excluded.amount, updated_at=excluded.updated_at",
                part)
            total += len(part)
        conn.commit()
        log.info("[universe] 场内 ETF 全量入库 %d 只", total)
        return total
    finally:
        conn.close()


def repair_misaligned_columns(db_path=STOCK_DB):
    """一次性修复历史错位：旧版 ingest/sync 把抓取时间写进 bars、updated_at 写成 0。

    把 bars 里的时间串搬到 updated_at（'T' → 空格统一口径），bars 置 NULL。
    幂等：条件只命中仍未修复的行。
    """
    conn = se.get_conn(db_path)  # WAL + busy_timeout 30s，避免与守护写锁竞争
    try:
        cur = conn.execute(
            "UPDATE stock_latest SET updated_at=REPLACE(bars,'T',' '), bars=NULL "
            "WHERE updated_at='0' AND bars LIKE '____-__-__T%:%'")
        conn.commit()
        if cur.rowcount:
            log.info("[universe] 修复错位行 %d 条（bars→updated_at）", cur.rowcount)
        return cur.rowcount
    finally:
        conn.close()


def ingest_us_universe(db_path=STOCK_DB, max_rows=2000):
    """美股全市场快照（ak.stock_us_spot_em，~1万行）。重接口：仅显式调用或
    环境变量 MONITOR_US_UNIVERSE=1 时执行。按成交额取前 max_rows 行入库，
    market='美股'，代码保留东财原始前缀（如 105.NVDA）保证唯一性。"""
    df = ak.stock_us_spot_em()
    now = timeutil.now_local()
    df = df.sort_values("成交额", ascending=False).head(max_rows)
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        sym = str(d.get("代码") or "").strip()
        price = d.get("最新价")
        if not sym or price is None or price != price:
            continue
        prev = d.get("昨收") or 0.0
        chg_pct = d.get("涨跌幅")
        rows.append((sym, d.get("名称") or sym, "美股", float(price),
                     float(prev or 0), None,
                     float(chg_pct) if chg_pct == chg_pct else None,
                     None, now))
    conn = se.get_conn(db_path)  # WAL + busy_timeout 30s，避免与守护写锁竞争
    try:
        total = 0
        for part in _chunk(rows):
            conn.executemany(
                "INSERT INTO stock_latest "
                "(symbol,name,market,price,prev_close,change,change_pct,bars,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol) DO UPDATE SET "
                "name=excluded.name, market=excluded.market, price=excluded.price, "
                "prev_close=excluded.prev_close, change=excluded.change, "
                "change_pct=excluded.change_pct, updated_at=excluded.updated_at",
                part)
            total += len(part)
        conn.commit()
        log.info("[universe] 美股全市场入库 %d 只（成交额前 %d）", total, max_rows)
        return total
    finally:
        conn.close()


def ingest_all_universe():
    """全市场首次全量：A股 + ETF（+ 美股，需 MONITOR_US_UNIVERSE=1）。返回统计。"""
    try:
        repair_misaligned_columns()
    except Exception as e:
        log.warning("[universe] 错位行修复失败（跳过）: %s", e)
    out = {}
    for name, fn in (("stocks_cn", ingest_stock_universe_cn),
                     ("funds_etf", ingest_fund_universe_etf)):
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = 0
            log.error("[universe] %s 失败: %s", name, e)
    if os.environ.get("MONITOR_US_UNIVERSE", "").strip() == "1":
        try:
            out["stocks_us"] = ingest_us_universe()
        except Exception as e:
            out["stocks_us"] = 0
            log.error("[universe] 美股全量失败: %s", e)
    out["source"] = UNIVERSE_SOURCE
    return out


def refresh_quotes_sina_batch(db_path=STOCK_DB, batch=500):
    """增量刷新 A股报价：从 stock_latest 读代码，新浪批量接口取报价 upsert。

    替代 akshare 全量爬 70 页（ak.stock_zh_a_spot_sina，13.7s）——新浪实时
    批量接口 hq.sinajs.cn/list= 一次可取 500 只（0.25s），全市场约 3s 完成。
    只刷报价列（price/prev_close/change/change_pct/name），保留指标列。
    返回 {"updated": 刷新数, "total": 扫描数}。
    """
    conn = se.get_conn(db_path)  # 带 busy_timeout，避免与守护写锁竞争
    try:
        syms = [r[0] for r in conn.execute(
            "SELECT symbol FROM stock_latest WHERE market='A股' ORDER BY symbol").fetchall()]
    finally:
        conn.close()
    now = timeutil.now_local()
    updated = total = 0
    for part in _chunk(syms, batch):
        try:
            quotes = se.fetch_realtime(part)
        except Exception as e:
            log.warning("[universe] 新浪批量刷新 %d 只失败: %s", len(part), e)
            continue
        if not quotes:
            continue
        conn = se.get_conn(db_path)  # 带 busy_timeout，避免与守护写锁竞争
        try:
            rows = []
            for sym, q in quotes.items():
                rows.append((q.get("name"), q.get("price"), q.get("prev_close"),
                             (q.get("price") - q.get("prev_close"))
                             if q.get("price") is not None and q.get("prev_close") else None,
                             q.get("change_pct"), now, sym))
            conn.executemany(
                "UPDATE stock_latest SET name=?, price=?, prev_close=?, "
                "change=?, change_pct=?, updated_at=? WHERE symbol=?", rows)
            conn.commit()
        finally:
            conn.close()
        updated += len(quotes)
        total += len(part)
    log.info("[universe] 新浪批量增量刷新 A股报价：%d 只（%d 批）", updated, total)
    return {"updated": updated, "total": total}


def refresh_etf_sina_batch(db_path=FUND_DB, batch=500):
    """增量刷新 ETF 报价：从 fund_data 读 ETF 代码，新浪批量接口取报价 upsert。

    替代 akshare 全量（ak.fund_etf_category_sina）——新浪批量 500 只/请求，
    全市场约 1-2s 完成。只刷报价列（price/change_pct/volume/amount），保留其他。
    返回 {"updated": 刷新数, "total": 扫描数}。
    """
    conn = fe.get_conn(db_path)
    try:
        codes = [r[0] for r in conn.execute(
            "SELECT code FROM fund_data WHERE type='etf' ORDER BY code").fetchall()]
    finally:
        conn.close()
    now = timeutil.now_local()
    updated = total = 0
    for part in _chunk(codes, batch):
        try:
            quotes = fe.fetch_etf_quotes(part)
        except Exception as e:
            log.warning("[universe] 新浪批量 ETF 刷新 %d 只失败: %s", len(part), e)
            continue
        if not quotes:
            continue
        conn = fe.get_conn(db_path)
        try:
            rows = []
            for code, q in quotes.items():
                rows.append((q.get("name"), q.get("price"), q.get("change_pct"),
                             q.get("volume"), q.get("amount"), now, code))
            conn.executemany(
                "UPDATE fund_data SET name=?, price=?, change_pct=?, "
                "volume=?, amount=?, updated_at=? WHERE code=?", rows)
            conn.commit()
        finally:
            conn.close()
        updated += len(quotes)
        total += len(part)
    log.info("[universe] 新浪批量增量刷新 ETF 报价：%d 只", updated)
    return {"updated": updated, "total": total}


def refresh_universe_quotes():
    """周期增量：仅刷新报价（A股 + ETF 快照）。自选清单技术指标由各自 run_cycle 维护。

    增量刷新用新浪批量接口（refresh_quotes_sina_batch / refresh_etf_sina_batch），
    不再每轮 akshare 全量爬取（13.7s/轮）；已入库代码从库读取，只刷报价列。
    """
    return {
        "stocks": refresh_quotes_sina_batch(),
        "etfs": refresh_etf_sina_batch(),
    }


# ---------------- 全球数据落运行时库 ----------------

# tools.db 全球标的的 market 标签直接作为 stock_latest.market（港/日/欧/美/美洲/亚太），
# webapp /stocks 的 market 分区筛选与 market_breadth 据此自动分组。

def sync_global_stocks(db_path=STOCK_DB, tools_db=TOOLS_DB):
    """把 tools.db.stocks（港/日/欧/美/美洲/亚太）upsert 进 stock.db.stock_latest。

    只刷报价列，保留指标列（与 A股宇宙同一约定）。symbol 形如 0700.HK / 7203.T，
    与 sh600519 前缀体系不冲突。返回入库条数。
    """
    if not os.path.exists(tools_db):
        log.warning("[global-sync] tools.db 不存在，跳过全球标的同步")
        return 0
    src = sqlite3.connect(tools_db)
    try:
        rows = src.execute(
            "SELECT symbol,name,market,price,change_pct,prev_close,updated_at "
            "FROM stocks WHERE price IS NOT NULL").fetchall()
    finally:
        src.close()
    if not rows:
        return 0
    now = timeutil.now_local()
    payload = []
    for sym, name, market, price, chg_pct, prev_close, _upd in rows:
        sym = (sym or "").strip()
        if not sym or price is None:
            continue
        prev = float(prev_close) if prev_close is not None else 0.0
        chg = (float(price) - prev) if prev else None
        payload.append((sym, name or sym, market or "全球", float(price), prev,
                        chg, float(chg_pct) if chg_pct is not None else None,
                        None, now))
    conn = se.get_conn(db_path)  # WAL + busy_timeout 30s，避免与守护写锁竞争
    try:
        total = 0
        for part in _chunk(payload):
            conn.executemany(
                "INSERT INTO stock_latest "
                "(symbol,name,market,price,prev_close,change,change_pct,bars,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(symbol) DO UPDATE SET "
                "name=excluded.name, market=excluded.market, price=excluded.price, "
                "prev_close=excluded.prev_close, change=excluded.change, "
                "change_pct=excluded.change_pct, updated_at=excluded.updated_at",
                part)
            total += len(part)
        conn.commit()
        log.info("[global-sync] 全球标的入库 stock_latest %d 只", total)
        return total
    finally:
        conn.close()


def sync_global_news(db_path=NEWS_DB, tools_db=TOOLS_DB):
    """把 tools.db.news（含 RT/JPost/CNBC World/Xinhua/NPR 等全球源）写入 news.db.news。

    复用 news_engine 的 url_hash/title_hash 去重约定（INSERT OR IGNORE），
    region 不入 news.db（news.db 无该列），但 macro-geo/event_tag 扫 news.db 时
    依据标题关键词自动补 region。返回新插入条数。
    """
    if not os.path.exists(tools_db):
        log.warning("[global-sync] tools.db 不存在，跳过全球新闻同步")
        return 0
    src = sqlite3.connect(tools_db)
    try:
        rows = src.execute(
            "SELECT title,url,source,published FROM news "
            "WHERE title IS NOT NULL AND title != ''").fetchall()
    finally:
        src.close()
    if not rows:
        return 0
    conn = get_conn()
    try:
        inserted = 0
        now = timeutil.now_local()
        for title, url, source, published in rows:
            title = (title or "").strip()
            url = (url or "").strip()
            if not title:
                continue
            url_hash = hashlib.md5(url.encode()).hexdigest() if url else None
            title_hash = hashlib.md5(title.encode()).hexdigest()
            try:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO news "
                    "(title,url,source,timestamp,tone_score,url_hash,title_hash,"
                    "created_at,kw_hit) VALUES (?,?,?,?,?,?,?,?,?)",
                    (title, url, source or "",
                     timeutil.norm_local(published) or now, None,
                     url_hash, title_hash, now, 0))
                inserted += cur.rowcount
            except Exception as e:
                log.debug("[global-sync] 新闻插入跳过: %s", e)
        conn.commit()
        log.info("[global-sync] 全球新闻入库 news.db %d 条", inserted)
        return inserted
    finally:
        conn.close()


def sync_global_to_runtime():
    """全球数据落 webapp 可见的运行时库：标的进 stock.db，新闻进 news.db。返回统计。"""
    out = {"stocks": 0, "news": 0}
    for key, fn in (("stocks", sync_global_stocks), ("news", sync_global_news)):
        try:
            out[key] = fn()
        except Exception as e:
            log.error("[global-sync] %s 失败: %s", key, e)
    return out


# ---------------- 全球标的日K + 技术指标 ----------------

# 仅港股个股与港/美指数有可达日K源（腾讯 ifzq）；欧/日/印/巴西指数日K不可达，
# 这些标的保持「有报价无指标」，诚实不伪造。symbol 用 stock_latest 的 yfinance 写法。
_TENCENT_KLINE = {
    "^HSI": "hkHSI", "^HSTECH": "hkHSTECH",
    "^DJI": "usDJI", "^IXIC": "usIXIC", "^GSPC": "usINX",
}


def _sh_record(source, ok, reason=""):
    """登记一次抓取结果到 source_health（尽力而为，绝不抛异常）。"""
    try:
        from body.external.webui import source_health
        source_health.record(source, ok, reason)
    except Exception:
        pass


def _tencent_symbol(symbol):
    """把 stock_latest 的 symbol 映射到腾讯日K代码；不可达返回 None。"""
    if symbol in _TENCENT_KLINE:
        return _TENCENT_KLINE[symbol]
    if symbol.endswith(".HK"):  # 0700.HK -> hk00700
        return "hk" + symbol.split(".")[0].zfill(5)
    return None


def fetch_daily_global(symbol):
    """腾讯日K取全球标的 OHLCV（旧→新 list[dict]）。不可达源返回 []。

    腾讯 qfqday/day 行格式：[date, open, close, high, low, volume]。
    """
    tc = _tencent_symbol(symbol)
    if not tc:
        return []
    url = str(apiconfig.get("tencent", "hk_kline_url",
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,%d,qfq")) % (tc, 80)
    try:
        try:
            r = net.get(url, headers=se.HEADERS, timeout=10, source_key="tencent_kline")
        except net.HttpTooManyRequests:
            log.warning("[global-ind] %s 腾讯日K限流(429)", symbol)
            return []
        data = r.json().get("data", {}).get(tc, {})
        rows = data.get("qfqday") or data.get("day") or []
        out = []
        for row in rows:
            if len(row) < 5:
                continue
            out.append({"date": row[0], "open": float(row[1]), "close": float(row[2]),
                        "high": float(row[3]), "low": float(row[4]),
                        "volume": float(row[5]) if len(row) > 5 else 0.0})
        _sh_record("tencent_kline", True, "")
        return out
    except Exception as e:
        _sh_record("tencent_kline", False, "HTTP 请求失败: %s" % type(e).__name__)
        log.warning("[global-ind] %s 日K取数失败: %s", symbol, e)
        return []


def compute_global_indicators(db_path=STOCK_DB, only_markets=("港股", "日股", "欧股", "美洲", "亚太")):
    """为有可达日K源的全球标的落日K + 计算技术指标并写回 stock_latest。

    港股个股 + 港/美指数：腾讯日K → 入库 stock_daily（供 /detail 走势图）→
    calc_indicators → 更新 stock_latest 指标列。
    欧/日/印/巴西指数无日K源，跳过（保持报价、指标为空）。
    返回 {updated:n, skipped:n}。
    """
    import pandas as pd
    conn = se.get_conn(db_path)  # WAL + busy_timeout 30s，避免与守护写锁竞争
    try:
        q = "SELECT symbol FROM stock_latest WHERE market IN (%s)" % \
            ",".join("?" * len(only_markets))
        syms = [r[0] for r in conn.execute(q, only_markets).fetchall()]
        updated = skipped = 0
        for sym in syms:
            bars = fetch_daily_global(sym)
            if len(bars) < 2:
                skipped += 1
                continue
            # 落日K到 stock_daily，使 /detail 走势图 get_history 有数据
            df = pd.DataFrame(bars)
            se.upsert_bars(conn, sym, df)
            closes = [b["close"] for b in bars]
            ind = se.calc_indicators(closes)
            conn.execute(
                "UPDATE stock_latest SET ma5=?,ma20=?,rsi=?,macd=?,macd_signal=?,"
                "macd_hist=?,ma_state=?,macd_state=?,signal=?,bars=?,updated_at=? "
                "WHERE symbol=?",
                (ind["ma5"], ind["ma20"], ind["rsi"], ind["macd"],
                 ind["macd_signal"], ind["macd_hist"], ind["ma_state"],
                 ind["macd_state"], ind["signal"], ind["bars"],
                 timeutil.now_local(), sym))
            conn.commit()  # 每标的一次短事务，释放写锁（不跨网络调用长持锁）
            updated += 1
        log.info("[global-ind] 全球标的指标更新 %d，跳过(无日K源) %d", updated, skipped)
        return {"updated": updated, "skipped": skipped}
    finally:
        conn.close()


def counts(db_path_stock=STOCK_DB, db_path_fund=FUND_DB):
    """当前 stock_latest / fund_data 行数（观测宇宙规模）。"""
    try:
        c = sqlite3.connect(db_path_stock)
        ns = c.execute("SELECT COUNT(*) FROM stock_latest").fetchone()[0]
        c.close()
    except Exception:
        ns = -1
    try:
        c = sqlite3.connect(db_path_fund)
        nf = c.execute("SELECT COUNT(*) FROM fund_data").fetchone()[0]
        c.close()
    except Exception:
        nf = -1
    return {"stocks": ns, "funds": nf}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    import json
    print(json.dumps(ingest_all_universe(), ensure_ascii=False, indent=2))
    print("counts:", counts())
