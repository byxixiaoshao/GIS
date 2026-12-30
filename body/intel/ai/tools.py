"""ai域 · 工具。

从 monitor/tools_api.py 迁入 get_tech_sector_data, get_tech_news。
tools_api 辅助暂委托（S1 下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
from body.core.data_engine import tools_api as ta
import json, logging
log = logging.getLogger("domains.ai")
globals().update({k: v for k, v in vars(ta).items() if not k.startswith("__")})

def get_tech_sector_data():
    """科技产业行情：科技巨头（NVDA/MSFT/AAPL）+ 半导体/AI ETF（SOXX/BOTZ）。

    复用 _yf_batch 批量拉取，返回结构与 get_global_markets 一致（分区结构化 dict）。
    单标的失败仅置 null 并记录，不抛异常、不阻塞整体。
    返回 {"tech_giants":[...], "tech_etfs":[...]}，每项
    {symbol,name,price,change_pct,source}。
    """
    all_syms = [i["symbol"] for items in _TECH_INSTRUMENTS.values() for i in items]
    # 重启兜底：先读 DB 快照（1h 内可用），后台增量刷新，避免预热窗口空缓存
    snap = _ts_load_snap("tech_sector")
    if snap and snap["value"] and (time.time() - snap["ts"]) < _TS_SNAP_TTL:
        _ts_bg_once("tech_sector", _ts_force_refresh)
        return snap["value"]
    try:
        quotes = _yf_batch(all_syms)
    except Exception as e:
        log.warning("科技行情 yfinance 批量拉取失败: %s", e)
        quotes = {}
    out = {}
    for sec, items in _TECH_INSTRUMENTS.items():
        lst = []
        for it in items:
            q = quotes.get(it["symbol"]) or {}
            price, prev, src = q.get("last"), q.get("prev"), "yfinance"
            if not (price and prev):
                # yfinance 限流/缺失：回退新浪美股（gb_ 接口，个股与 ETF 同通道）
                try:
                    r = _sina_us_quote(it["symbol"])
                except Exception:
                    r = None
                if r:
                    price, prev, src = r[0], r[1], "sina"
            if price and prev:
                chg = round((price - prev) / prev * 100, 2)
                lst.append({"symbol": it["symbol"], "name": it["name"],
                            "price": round(price, 2), "change_pct": chg,
                            "source": src})
            else:
                # 双源皆失败：降级为 null（不抛、不阻塞），保留占位保证结构稳定
                log.warning("科技标的 %s 行情缺失（yfinance 与新浪均失败）", it["symbol"])
                lst.append({"symbol": it["symbol"], "name": it["name"],
                            "price": None, "change_pct": None, "source": "error"})
        out[sec] = lst
    _ts_save_snap("tech_sector", out)  # 落库快照（重启后 DB 加载兜底）
    return out



def get_tech_news(limit=10):
    """科技产业动态：Hacker News（Algolia API）按关键词抓取入库，返回库内最新科技新闻。

    入库风格与 ingest_news_akshare 一致（同 news 表列）；去重用 url + title。
    网络失败不阻塞：抓取失败时仍返回库内已有科技新闻。返回 get_latest_news 的结构。
    """
    limit = max(1, min(int(limit or 10), 50))
    now = timeutil.now_local()
    query = " OR ".join(["AI", "semiconductor", "chip", "tech breakthrough"])
    try:
        r = creq.get(str(apiconfig.get("news", "algolia_url", "https://hn.algolia.com/api/v1/search")),
                     params={"query": query, "tags": "story",
                             "hitsPerPage": min(50, limit * 3)},
                     timeout=10, impersonate="chrome")
        hits = r.json().get("hits", []) if r.status_code == 200 else []
    except Exception as e:
        log.warning("Hacker News 抓取失败: %s", e)
        hits = []
    rows = []
    for h in hits:
        title = str(h.get("title") or "").strip()
        if not title:
            continue
        url = str(h.get("url") or "").strip()
        summary = str(h.get("story_text") or h.get("summary") or "").strip()[:500]
        published = timeutil.norm_local(h.get("created_at")) or now
        rows.append((title, summary, url, _hash(url), _hash(title),
                     "Hacker News", classify_news(title, summary),
                     detect_region(title, summary), published, now))
    if rows:
        conn = get_conn()
        try:
            # 应用层去重：跳过库内已存在的 url / title
            cand_urls = [r0[2] for r0 in rows if r0[2]]
            cand_titles = [r0[0] for r0 in rows]
            ex_urls, ex_titles = set(), set()
            if cand_urls:
                q = "SELECT url FROM news WHERE url IN (%s)" % ",".join("?" * len(cand_urls))
                ex_urls = {x[0] for x in conn.execute(q, cand_urls).fetchall()}
            if cand_titles:
                q = "SELECT title FROM news WHERE title IN (%s)" % ",".join("?" * len(cand_titles))
                ex_titles = {x[0] for x in conn.execute(q, cand_titles).fetchall()}
            new_rows = [r0 for r0 in rows
                        if (not r0[2] or r0[2] not in ex_urls)
                        and r0[0] not in ex_titles]
            before = conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
            conn.executemany(
                "INSERT OR IGNORE INTO news "
                "(title,summary,url,url_hash,title_hash,source,category,region,"
                "published,created_at,hash_done) VALUES (?,?,?,?,?,?,?,?,?,?,1)", new_rows)
            conn.commit()
            added = conn.execute("SELECT COUNT(*) FROM news").fetchone()[0] - before
            log.info("科技新闻入库：抓 %d 条，新增 %d 条", len(rows), added)
        finally:
            conn.close()
    return get_latest_news(limit=limit, category="科技")



