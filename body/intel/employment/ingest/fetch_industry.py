"""重点行业标注：从已入库政策/趋势按行业关键词分类补全 industry。

3~5 个重点行业（用户要求）：人工智能/新能源/高端装备/数字经济/半导体。
不做估算，仅按标题/摘要关键词确定性归类；空 industry 的产业政策按关键词补全。
"""
from .ingest_common import upsert_source_health, now_iso

SOURCE = "industry-classify"

# 重点行业 → 关键词
INDUSTRY_KEYWORDS = {
    "人工智能": ("人工智能", "AI", "智能", "大模型", "机器人"),
    "新能源": ("新能源", "光伏", "储能", "风电", "锂电池", "氢能"),
    "高端装备": ("高端装备", "装备制造", "机床", "工业母机", "工程机械"),
    "数字经济": ("数字经济", "数据要素", "算力", "大数据", "东数西算"),
    "半导体": ("半导体", "集成电路", "芯片", "晶圆"),
}

# 反向：行业关键词 → 行业名（供 policy_events.industry 补全）
REV = {}
for ind, kws in INDUSTRY_KEYWORDS.items():
    for k in kws:
        REV[k] = ind


def _match(text):
    for k, ind in REV.items():
        if k in (text or ""):
            return ind
    return None


def fetch(conn):
    """扫描 policy_events（title/summary/policy_type）与 industry_trends，补全重点行业 industry。"""
    updated = 0
    # policy_events：industry 空 且 标题/政策类型含重点行业关键词 → 补全
    rows = conn.execute(
        "SELECT id, title, summary, policy_type, industry FROM policy_events").fetchall()
    for r in rows:
        if r["industry"]:
            continue
        ind = _match(r["title"]) or _match(r["summary"]) or _match(r["policy_type"])
        if ind:
            conn.execute("UPDATE policy_events SET industry=? WHERE id=?", (ind, r["id"]))
            updated += 1
    # industry_trends：industry 空 但 summary/industry 含关键词 → 补全
    rows = conn.execute(
        "SELECT id, industry, summary FROM industry_trends").fetchall()
    for r in rows:
        if r["industry"]:
            continue
        ind = _match(r["summary"])
        if ind:
            conn.execute("UPDATE industry_trends SET industry=? WHERE id=?", (ind, r["id"]))
            updated += 1
    conn.commit()
    upsert_source_health(conn, SOURCE, "ok", "重点行业补全 %d 条" % updated)
    return updated
