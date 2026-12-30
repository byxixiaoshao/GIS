import logging
import re
import time
from body.external.webui import activity
import akshare as ak
from curl_cffi import requests as creq
from body.external.webui import alerts
from body.utils import timeutil
from body.core.data_engine import fund_engine as fe
from body.core.data_engine import stock_engine as se
from .db import get_conn, _hash, _SINA_URL, log
from .markets import _yf_batch
from .text import classify_news, detect_region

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
    conn = get_conn("main")  # funds 表在 main 域（tools.db），非 policy（policy.db 仅 policies）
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
