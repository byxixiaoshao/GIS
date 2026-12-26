"""通用入库：evidence 登记 + 业务表去重写入 + 口径校验（fail-closed）。

原则：缺失标 degraded（data_quality），不估算；行指纹去重（重复→跳过）；
      统计口径混用风险 → 业务表带 statistic_scope/unit，入库不合并口径。
"""
import datetime
import re

from . import db as dbm
from .evidence import make_evidence_id, row_digest

# 各业务表公共字段（入库时从 row 提取）
COMMON_COLS = ["source", "source_url", "publish_date", "as_of", "region",
               "industry", "occupation", "major", "status", "data_quality"]


def now_iso():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def valid_date(s):
    """'YYYY-MM-DD' 或 'YYYY年M月D日' 等 → 'YYYY-MM-DD'；非法→None（degraded）。"""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m:
        y, mo, d = m.group(1), m.group(2), m.group(3)
        return "%s-%02d-%02d" % (y, int(mo), int(d))
    m = re.match(r"(\d{4})[-/年.](\d{1,2})", s)
    if m:
        return "%s-%02d" % (m.group(1), int(m.group(2)))
    return None


def ingest(conn, table, rows, source, extra_evidence=None):
    """批量入库：rows 为 dict 列表（含业务字段 + source_url/publish_date 等）。

    返回 (inserted, skipped_dup, degraded)。行已含 evidence_id 则复用；
    否则按 source|table|row_digest 确定性生成。重复（evidence_id 已存在）→ 跳过。
    """
    inserted = skipped = degraded = 0
    for r in rows:
        r = dict(r)
        r.setdefault("source", source)
        r.setdefault("source_url", "")
        r.setdefault("publish_date", "")
        r.setdefault("as_of", now_iso())
        r.setdefault("region", "")
        r.setdefault("industry", "")
        r.setdefault("occupation", "")
        r.setdefault("major", "")
        # 口径校验：缺 publish_date → degraded（但 as_of 总在）
        r.setdefault("data_quality", "ok")
        if not r.get("publish_date"):
            r["data_quality"] = "degraded"
        if r.get("data_quality") == "degraded":
            degraded += 1
        r.setdefault("status", "ok")

        # 提取业务列（排除公共管理字段）
        cols = [c for c in conn.execute("PRAGMA table_info(%s)" % table).fetchall()]
        col_names = [c["name"] for c in cols]
        digest = row_digest({k: r.get(k) for k in r
                             if k in col_names and k not in ("id", "evidence_id", "fetched_at", "as_of")})
        eid = r.get("evidence_id") or make_evidence_id(source, table, digest)
        r["evidence_id"] = eid
        r["fetched_at"] = now_iso()

        # 去重
        dup = conn.execute("SELECT 1 FROM %s WHERE evidence_id=?" % table, (eid,)).fetchone()
        if dup:
            skipped += 1
            continue

        # 只写业务表实际列
        data = {k: v for k, v in r.items() if k in col_names and v is not None}
        placeholders = ",".join("?" for _ in data)
        conn.execute("INSERT INTO %s (%s) VALUES (%s)" % (table, ",".join(data.keys()), placeholders),
                     list(data.values()))
        # evidence 登记
        ev = {"evidence_id": eid, "source": source, "source_url": r.get("source_url", ""),
              "dataset": (extra_evidence or {}).get("dataset"),
              "table_name": table, "row_digest": digest,
              "publish_date": r.get("publish_date") or "",
              "as_of": r.get("as_of") or now_iso(), "fetched_at": now_iso()}
        conn.execute(
            "INSERT OR IGNORE INTO evidence (evidence_id, source, source_url, dataset, "
            "table_name, row_digest, publish_date, as_of, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (ev["evidence_id"], ev["source"], ev["source_url"], ev["dataset"],
             ev["table_name"], ev["row_digest"], ev["publish_date"], ev["as_of"], ev["fetched_at"]))
        inserted += 1
    conn.commit()
    return {"inserted": inserted, "skipped_dup": skipped, "degraded": degraded}


def upsert_source_health(conn, source, status, reason="", updated=None):
    """数据源健康登记（source_health 表不存在则跳过）。"""
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS source_health ("
            "source TEXT PRIMARY KEY, status TEXT, reason TEXT, updated_at TEXT)")
        conn.execute(
            "INSERT INTO source_health (source, status, reason, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(source) DO UPDATE SET status=excluded.status,"
            "reason=excluded.reason, updated_at=excluded.updated_at",
            (source, status, reason, updated or now_iso()))
        conn.commit()
    except Exception:
        pass
