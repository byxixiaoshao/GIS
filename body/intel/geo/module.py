#!/usr/bin/env python3
"""geo 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

GeoModule 收拢 monitor/domains/geo 的地缘采集/清洗/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接 collect._load_geo_rows / calculate_geopolitical_risk）
  ② clean_data      清洗（事件标签/地域/主题归一，逐条 _adapt + 委托 collect._compute_geo_stats）
  ③ store_data      存库（geo 无独立落库：数据落在 news 表，由 news 域落库 → 明确说明，不伪造）
  ④ output_data     输出（O端 给：get_event_tag_counts / calculate_geopolitical_risk）
  ⑤ request         请求（统一委托 core_engine.creq.get；geo 无 _http_get，沿用既有请求层）
  _adapt            特殊适配（geo 特有：事件标签/地域/主题归一，委托 collect 现有归一函数）
  get_geopolitical_risk  地缘风险指数（0-100，fail-closed）
  get_event_tag_counts   近 N 小时事件标签/地域/主题统计（fail-closed）

向后兼容：不改变现有 calculate_geopolitical_risk/get_event_tag_counts/_load_geo_rows/
_compute_geo_stats 的语义与签名（GeoModule 只收拢引用，不复制实现）；
fail-closed：库不可读/数据不足 → blocked（不伪造）。

对外：GeoModule（fetch_data/clean_data/store_data/output_data/request/_adapt/
      get_geopolitical_risk/get_event_tag_counts）
"""
from . import collect as _collect
from . import tools as _tools
import body.core.data_engine.core_engine as _ce


class GeoModule:
    """地缘情报模块统一骨架（5 类方法 + 特殊适配 + 地缘风险/事件统计）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, hours=24, db_path=None, detail_limit=8):
        """从 news.db 读取时间窗内入库新闻行（对接 collect._load_geo_rows）。

        委托 collect._load_geo_rows（按发布时间 timestamp，倒序）；
        db_path 缺省用 NEWS_DB。库不可读 → {status:blocked, reason}
        （fail-closed 不伪造）；成功返回 {status, rows, hours, total, as_of}。
        收拢不重复：直接委托 collect._load_geo_rows（现有逻辑不变）。
        """
        db_path = db_path or getattr(_collect, "NEWS_DB", None)
        rows, err = _collect._load_geo_rows(db_path, hours)
        if rows is None:
            return {"status": "blocked",
                    "reason": err or "news_db_read_failed"}
        return {"status": "ok", "rows": rows, "hours": int(hours),
                "total": len(rows), "as_of": _now()}

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, rows, detail_limit=8):
        """脏数据/格式/去重/归一（事件标签/地域/主题）。

        逐条做 _adapt 字段归一 + 委托 collect._compute_geo_stats 统计
        （簇权重/源加权/详情/命中数，现有逻辑不变）。返回
        {items:[归一条目], stats:{hits,detail,clusters,per_source}}。
        空输入 → {items:[], stats:{hits:0,detail:[],clusters:{},per_source:{}}}
        （fail-closed，不伪造）。
        """
        rows = rows or []
        items = [self._adapt(r) for r in rows]
        hits, detail, clusters, per_source = _collect._compute_geo_stats(
            rows, detail_limit)
        return {"items": items,
                "stats": {"hits": hits, "detail": detail,
                          "clusters": clusters, "per_source": per_source}}

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned):
        """落库（geo 无独立落库，明确说明）。

        geo 域只读统计：地缘新闻数据落在 news 表（news.db），由 news 域
        store_articles 落库；geo 本身不写库。返回
        {stored:0, status:"no_store", reason:"..."}（不伪造入库数，fail-closed）。
        """
        return {"stored": 0, "status": "no_store",
                "reason": ("geo 域无独立落库：地缘数据落在 news 表（news.db），"
                           "由 news 域 store_articles 落库；geo 只读统计不写库。")}

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        kind='risk'       → get_geopolitical_risk（0-100 风险指数）；
        kind='event_tags' → get_event_tag_counts（事件标签/地域/主题计数，JSON 字符串）；
        默认（无 kind）   → get_event_tag_counts（事件雷达最常用，现有行为不变）。
        hours/db_path/detail_limit/item_limit/top_per_category 可透传。
        """
        kind = query.get("kind")
        if kind == "risk":
            return self.get_geopolitical_risk(
                hours=query.get("hours", 24),
                db_path=query.get("db_path"),
                detail_limit=query.get("detail_limit", 8))
        return self.get_event_tag_counts(
            hours=query.get("hours", 24),
            item_limit=query.get("item_limit", 30),
            top_per_category=query.get("top_per_category", 3))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托 core_engine.creq.get（geo 无 _http_get；沿用既有请求层 curl_cffi，
        保持限流/重试行为不变；用户确认不新建 _http_get）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（geo 特有） ----------
    def _adapt(self, item):
        """单条新闻/事件条目特殊适配（geo 特有：事件标签/地域/主题归一）。

        委托 collect 现有归一函数：字段去空格（title/source/timestamp/published/
        url/category/region）、sanitize_news 清理标题、_geo_weight/_geo_cluster_key
        标注命中权重与去重簇键。返回新 dict（不改调用方原条目）。
        """
        it = dict(item) if hasattr(item, "keys") else dict(item or {})
        for k in ("title", "source", "timestamp", "published",
                  "url", "category", "region"):
            if isinstance(it.get(k), str):
                it[k] = it[k].strip()
        title = it.get("title") or ""
        if title:
            it["title_clean"] = _collect.sanitize_news(title)
        it["geo_weight"] = _collect._geo_weight(title.lower())
        it["cluster_key"] = _collect._geo_cluster_key(title)
        return it

    # ---------- 地缘风险指数（0-100，fail-closed） ----------
    def get_geopolitical_risk(self, hours=24, db_path=None, detail_limit=8):
        """地缘风险指数（0-100）。

        委托 collect.calculate_geopolitical_risk（现有逻辑不变）；
        库不可读/空窗口 → score=0 + error/window_empty（fail-closed 不伪造）。
        """
        return _collect.calculate_geopolitical_risk(
            hours=hours, db_path=db_path, detail_limit=detail_limit)

    # ---------- 事件标签/地域/主题统计（fail-closed） ----------
    def get_event_tag_counts(self, hours=24, item_limit=30, top_per_category=3):
        """近 N 小时事件标签/地域/主题统计（事件雷达）。

        委托 tools.get_event_tag_counts（现有逻辑不变，返回 JSON 字符串）；
        库不可读 → tools 内部容错（本地快源，fail-closed 不伪造）。
        """
        return _tools.get_event_tag_counts(
            hours=hours, item_limit=item_limit,
            top_per_category=top_per_category)


def _now():
    """当前本地时间戳（YYYY-MM-DD HH:MM:SS），供 as_of。"""
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
