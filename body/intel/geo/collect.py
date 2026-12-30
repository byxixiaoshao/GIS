"""geo域 · 采集。

从 finance_macro/core_engine.py 迁入 calculate_geopolitical_risk。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def _load_geo_rows(db_path, hours):
    """读取时间窗内入库新闻行（按发布时间 timestamp，倒序）。

    返回 (rows, error)；rows 为 None 表示读取失败（error 含原因），否则 error 为 None。
    """
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            # 时间窗用发布时间 timestamp；created_at 是入库时刻，批量导入会失效
            rows = conn.execute(
                "SELECT title, timestamp, source FROM news "
                "WHERE timestamp >= datetime('now', 'localtime', ?) "
                "ORDER BY timestamp DESC",
                ("-%d hours" % int(hours),)).fetchall()
        finally:
            conn.close()
        return rows, None
    except Exception as e:
        return None, "news_db_read_failed: %s" % type(e).__name__


def _compute_geo_stats(rows, detail_limit):
    """统计命中事件：簇权重（同事件多源报道取最大）、源加权贡献、详情、命中数。

    返回 (hits, detail, clusters, per_source)。
    """
    clusters = {}       # 簇键 -> 权重（同事件多源报道取最大）
    per_source = {}     # 源 -> 加权贡献
    detail = []
    hits = 0
    for r in rows:
        t = (r["title"] or "").lower()
        w = _geo_weight(t)
        if w <= 0:
            continue
        hits += 1
        key = _geo_cluster_key(r["title"])
        if w > clusters.get(key, 0.0):
            clusters[key] = w
        src = str(r["source"] or "未知")
        per_source[src] = per_source.get(src, 0.0) + w
        if len(detail) < detail_limit:
            detail.append({
                "title": sanitize_news(r["title"] or ""),
                "time": (r["timestamp"] or "")[:19],
                "source": src,
            })
    return hits, detail, clusters, per_source


def calculate_geopolitical_risk(hours=24, db_path=None, detail_limit=8):
    """统计过去 N 小时（按**发布时间**）入库新闻中命中地缘风险关键词的事件，
    映射为 0-100 风险指数（率值化双分量）。

    分量：命中率（新闻量无关）+ log 事件数（去重加权，单源封顶 40%），
    score = 100 × (0.5×min(1, rate/2%) + 0.5×min(1, log(1+W)/log(1+100)))。
    返回 {score, hits, hours, hits_detail, total, rate, events, weight,
          score_parts, source_breakdown, window_empty}；库不可读/空窗口时 score=0
    并附 error/window_empty（不抛出，不影响上游报告生成）。
    """
    import math
    db_path = db_path or NEWS_DB
    if not os.path.exists(db_path):
        return {"score": 0, "hits": 0, "hours": hours, "hits_detail": [],
                "window_empty": True, "error": "news_db_missing"}
    rows, db_err = _load_geo_rows(db_path, hours)
    if rows is None:
        return {"score": 0, "hits": 0, "hours": hours, "hits_detail": [],
                "window_empty": True,
                "error": db_err}

    total = len(rows)
    hits, detail, clusters, per_source = _compute_geo_stats(rows, detail_limit)
    s_raw = sum(clusters.values())
    # 单源封顶：任一源贡献不超过加权强度 40%，防单一源（如新浪 7x24）刷量主导
    cap = s_raw * GEO_SOURCE_CAP
    weight = sum(min(v, cap) for v in per_source.values())
    rate = hits / total if total else 0.0
    rate_score = min(1.0, rate / GEO_RATE_REF)
    event_score = min(1.0, math.log(1 + weight) / math.log(1 + GEO_EVENT_REF))
    score = round(100 * (GEO_W_RATE * rate_score + GEO_W_EVENT * event_score))
    # window_empty：窗口内无任何入库新闻时为 True——score=0 是「没数据」而非「风险低」
    return {"score": score, "hits": hits, "hours": int(hours),
            "window_empty": not total, "hits_detail": detail,
            "total": total, "rate": round(rate, 4), "events": len(clusters),
            "weight": round(weight, 2),
            "score_parts": {"rate": round(rate_score, 3),
                             "event": round(event_score, 3)},
            "source_breakdown": dict(sorted(per_source.items(),
                                             key=lambda kv: -kv[1])[:5])}
