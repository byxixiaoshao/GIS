import json
import re
import time
from .db import get_conn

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
