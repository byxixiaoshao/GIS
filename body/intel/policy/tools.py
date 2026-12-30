"""policy域 · 工具。

从 monitor/tools_api.py 迁入 get_latest_policies, search_policy。
tools_api 辅助暂委托（S1 下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
from body.core.data_engine import tools_api as ta
import json, logging
log = logging.getLogger("domains.policy")
globals().update({k: v for k, v in vars(ta).items() if not k.startswith("__")})

def get_latest_policies(region="all", limit=10):
    """按时间倒序取最新政策。region 可选地域码 'CN'/'US'/'EU'/'JP'/'HK'/'all'。

    兼容旧数据（'domestic'/'cn' 归 CN；'overseas'/'intl' 历史上为美联储/白宫，归 US）。
    limit 上限 50。返回 JSON 字符串：{"count":N,"region":..,"policies":[...]}。"""
    limit = max(1, min(int(limit or 10), 50))
    region = str(region or "all").strip()
    # 地域码 → SQL IN 集合（兼容历史粗粒度 region 值）
    region_sets = {
        "CN": ("CN", "domestic", "cn"),
        "US": ("US", "overseas", "intl"),
        "EU": ("EU", "eu"),
        "JP": ("JP", "jp"),
        "HK": ("HK", "hk"),
    }
    conn = get_conn("policy")
    try:
        rkey = region.upper()
        if rkey == "DOMESTIC":
            rkey = "CN"
        elif rkey in ("OVERSEAS", "INTL"):
            rkey = "US"
        if rkey in region_sets:
            placeholders = ",".join("?" for _ in region_sets[rkey])
            rows = conn.execute(
                "SELECT * FROM policies WHERE region IN (%s) "
                "ORDER BY publish_time DESC, id DESC LIMIT ?"
                % placeholders, list(region_sets[rkey]) + [limit]).fetchall()
        else:  # all
            rows = conn.execute(
                "SELECT * FROM policies "
                "ORDER BY publish_time DESC, id DESC LIMIT ?", (limit,)).fetchall()
        result = {
            "count": len(rows), "region": region,
            "policies": [_policy_row_to_dict(r) for r in rows],
        }
        return json.dumps(result, ensure_ascii=False)
    finally:
        conn.close()



def search_policy(keyword, limit=10):
    """按关键词在 title/content 模糊匹配政策。limit 上限 50。
    返回 JSON 字符串：{"count":N,"keyword":..,"policies":[...]}。"""
    limit = max(1, min(int(limit or 10), 50))
    kw_clean = str(keyword or "").strip()
    conn = get_conn("policy")
    try:
        if kw_clean:
            kw = "%" + kw_clean + "%"
            rows = conn.execute(
                "SELECT * FROM policies WHERE title LIKE ? OR content LIKE ? "
                "ORDER BY publish_time DESC, id DESC LIMIT ?",
                (kw, kw, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM policies ORDER BY publish_time DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
        result = {
            "count": len(rows), "keyword": kw_clean,
            "policies": [_policy_row_to_dict(r) for r in rows],
        }
        return json.dumps(result, ensure_ascii=False)
    finally:
        conn.close()



