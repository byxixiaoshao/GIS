"""新闻域（S2 试点）· 工具函数。

从 monitor/tools_api.py 迁入 get_latest_news / search_news / _related_news /
_news_row_to_json（新闻库查询工具，内聚域）。
get_conn/CATEGORIES 暂委托 tools_api（DB连接与分类常量，S1 共享层下沉时迁 _shared/db）。

对外：get_latest_news(limit, category, region) / search_news(keyword, limit) /
      _related_news(key, name, limit) / _news_row_to_json(r)
"""
import json

from body.core.data_engine import tools_api as ta  # 暂委托 get_conn/CATEGORIES（跨域共享，后续迁 _shared/db）

get_conn = ta.get_conn
CATEGORIES = ta.CATEGORIES


def _news_row_to_json(r):
    """news 行 → JSON dict（region 缺省 OT，source/published/url 空串）。"""
    return {
        "id": r["id"],
        "title": r["title"],
        "summary": r["summary"] or "",
        "category": r["category"],
        "region": r["region"] if "region" in r.keys() else "OT",
        "source": r["source"] or "",
        "published": r["published"] or "",
        "url": r["url"] or "",
    }


def get_latest_news(limit=20, category=None, region=None):
    """最新新闻。limit 上限 50；category 可选（金融/科技/战争/资源/其他）；
    region 可选地域码（CN/US/EU/JP/HK/OT）。
    返回 {"count":N, "category":..., "region":..., "news":[...]}。"""
    limit = max(1, min(int(limit or 20), 50))
    region = str(region or "").strip().upper() or None
    conn = get_conn()
    try:
        clauses, params = [], []
        if category and category in CATEGORIES:
            clauses.append("category=?")
            params.append(category)
        if region:
            clauses.append("region=?")
            params.append(region)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            "SELECT * FROM news " + where +
            " ORDER BY published DESC, id DESC LIMIT ?",
            params + [limit]).fetchall()
        return {"count": len(rows), "category": category, "region": region,
                "news": [_news_row_to_json(r) for r in rows]}
    finally:
        conn.close()


def search_news(keyword, limit=10):
    """按关键词搜新闻标题/摘要。limit 上限 50。返回 {"count":N,"keyword":..,"news":[...]}。"""
    limit = max(1, min(int(limit or 10), 50))
    kw = "%" + str(keyword or "").strip() + "%"
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM news WHERE title LIKE ? OR summary LIKE ? "
            "ORDER BY published DESC, id DESC LIMIT ?", (kw, kw, limit)).fetchall()
        return {"count": len(rows), "keyword": keyword,
                "news": [_news_row_to_json(r) for r in rows]}
    finally:
        conn.close()


def _related_news(key, name, limit=5):
    """按标的代码/名称关联最近 limit 条新闻（标题/摘要模糊匹配）。"""
    tokens = [t for t in {str(key), str(name or "")} if t and len(t) >= 2]
    if not tokens:
        return []
    conn = get_conn()
    try:
        clauses = []
        params = []
        for t in tokens:
            clauses.append("(title LIKE ? OR summary LIKE ?)")
            params += ["%" + t + "%", "%" + t + "%"]
        sql = ("SELECT * FROM news WHERE " + " OR ".join(clauses) +
               " ORDER BY published DESC, id DESC LIMIT ?")
        rows = conn.execute(sql, params + [int(limit)]).fetchall()
        return [_news_row_to_json(r) for r in rows]
    finally:
        conn.close()
