"""geo域 · 工具。

从 monitor/tools_api.py 迁入 get_event_tag_counts。
tools_api 辅助暂委托（S1 下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ta)) 动态注入 get_conn/_news_row_to_json 等，ruff 静态分析不可见
from body.core.data_engine import tools_api as ta
import json, logging
log = logging.getLogger("domains.geo")
globals().update({k: v for k, v in vars(ta).items() if not k.startswith("__")})

def get_event_tag_counts(hours=24, item_limit=30, top_per_category=3):
    """近 N 小时入库新闻按分类（事件标签）计数，用于事件雷达。

    只读本地 news 表（published 存为 'YYYY-MM-DD HH:MM:SS'，可与 SQLite datetime 比较）。
    返回 JSON 字符串：{"window_hours":N, "total":n,
    "tag_counts":{分类:条数}, "by_region":{地域:条数},
    "items":[窗口内最新明细], "top_titles":{分类:[最新标题]}}（T29）。
    本地快源。
    """
    hours = max(1, min(int(hours or 24), 168))
    item_limit = max(0, min(int(item_limit or 0), 100))
    top_per_category = max(0, min(int(top_per_category or 0), 10))
    off = "-%d hours" % int(hours)
    conn = get_conn()
    try:
        # published/created_at 已统一为本地 naive 时刻，与 datetime('now') 的 UTC
        # 相比会差时区偏移，必须先转 localtime 再划窗口
        rows = conn.execute(
            "SELECT category, region, COUNT(*) AS c FROM news "
            "WHERE published >= datetime('now', 'localtime', ?) "
            "GROUP BY category, region",
            (off,)).fetchall()
        # T29：同一窗口取最新明细，一次查询同时派生 items 与每类 Top 标题
        recents = conn.execute(
            "SELECT id, title, summary, url, source, category, region, published "
            "FROM news WHERE published >= datetime('now', 'localtime', ?) "
            "ORDER BY published DESC, id DESC LIMIT 300", (off,)).fetchall()
    finally:
        conn.close()
    tag_counts, by_region, total = {}, {}, 0
    for r in rows:
        c, rg, n = r["category"], r["region"], r["c"]
        tag_counts[c] = tag_counts.get(c, 0) + n
        by_region[rg] = by_region.get(rg, 0) + n
        total += n
    items, top_titles = [], {}
    for r in recents:
        c = r["category"]
        if top_per_category and len(top_titles.get(c, [])) < top_per_category:
            top_titles.setdefault(c, []).append(r["title"])
        if item_limit and len(items) < item_limit:
            items.append(_news_row_to_json(r))
    return json.dumps({"window_hours": hours, "total": total,
                       "tag_counts": tag_counts, "by_region": by_region,
                       "items": items, "top_titles": top_titles},
                      ensure_ascii=False)


_MACRO_REGIONS = ("CN", "US", "EU", "JP")



