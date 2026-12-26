"""打底入库：data/base/<year>/<table>.csv -> db（INSERT OR IGNORE 幂等）。

按表头名映射（四表列序不同），生成 evidence_id/row_digest，位次缺失→data_quality='degraded'。
"""
import csv
import os
from datetime import datetime

import yaml

from . import db as dbm
from . import evidence as ev

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = "gaokao-compass"


def _cfg():
    """读 config.yml（惰性）。"""
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _int(v):
    """安全转 int（去逗号，空/'-'/None/NaN → None），失败返 None。"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "None", "nan", "N/A", "null"):
        return None
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return None


def _txt(v):
    """去空白，空 → None。"""
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


def _row_digest(row):
    """行 digest（各字段 _txt 后 hash）。"""
    return ev.row_digest({k: _txt(v) for k, v in row.items()})


def _as_of():
    """当前 UTC 日期 %Y-%m-%d。"""
    return datetime.utcnow().strftime("%Y-%m-%d")


def _make_evidence(con, eid, digest, table, as_of, url=""):
    """写 evidence 行（dataset/table/row_digest/as_of/fetched_at）。"""
    dbm.upsert(con, "evidence", {
        "evidence_id": eid, "source": SOURCE, "source_url": url,
        "dataset": "GaokaoCompass-11M", "table_name": table,
        "row_digest": digest, "as_of": as_of,
        "fetched_at": _as_of(),
    })


def _common(row, con, table, as_of):
    """构造通用字段 + evidence_id。返回 (province,year,category,batch,uni_code,major_code,eid)。"""
    province = _txt(row.get("province")) or cfg_zh
    year = _int(row.get("year"))
    category = _txt(row.get("category"))
    batch = _txt(row.get("batch"))
    uni_code = _txt(row.get("university_code"))
    major_code = _txt(row.get("major_code"))
    digest = _row_digest(row)
    eid = ev.evidence_id(province, year, category, batch, uni_code, major_code, SOURCE, digest)
    _make_evidence(con, eid, digest, table, as_of)
    return province, year, category, batch, uni_code, major_code, eid


def _university_id(con, name):
    """upsert university（按 university_name）并返回 id；空名返回 None。"""
    name = _txt(name)
    if not name:
        return None
    dbm.upsert(con, "university", {"university_name": name})
    r = con.execute("SELECT id FROM university WHERE university_name=?", (name,)).fetchone()
    return r[0] if r else None


def _major_id(con, name):
    """upsert major（按 major_name）并返回 major_id；空名返回 None。"""
    name = _txt(name)
    if not name:
        return None
    dbm.upsert(con, "major", {"major_name": name})
    r = con.execute("SELECT major_id FROM major WHERE major_name=?", (name,)).fetchone()
    return r[0] if r else None


def _ingest_score(row, con, as_of):
    """单行 score_norm 入库（缺位次 → data_quality=degraded）。"""
    province, year, category, batch, uni, _mc, eid = _common(row, con, "score_norm", as_of)
    rank = _int(row.get("min_rank"))
    dbm.upsert(con, "score_norm", {
        "evidence_id": eid, "province": province, "year": year,
        "category": category, "batch": batch,
        "university_code": _txt(row.get("university_code")),
        "university_id": _university_id(con, row.get("university_name")),
        "major_group": _txt(row.get("major_group")),
        "subject_req": _txt(row.get("subject_req")),
        "score_value": _int(row.get("min_score")),
        "rank_value": rank,
        "control_score": _int(row.get("control_score")),
        "score_diff": _int(row.get("score_diff")),
        "admit_count": _int(row.get("admit_count")),
        "source": SOURCE, "as_of": as_of,
        "data_quality": "ok" if rank is not None else "degraded",
        "verified": 0,
    })


def _ingest_major(row, con, as_of):
    """单行 major_score_norm 入库（缺位次 → data_quality=degraded）。"""
    province, year, category, batch, uni, mc, eid = _common(row, con, "major_score_norm", as_of)
    rank = _int(row.get("min_rank"))
    dbm.upsert(con, "major_score_norm", {
        "evidence_id": eid, "province": province, "year": year,
        "category": category, "batch": batch,
        "university_code": _txt(row.get("university_code")),
        "university_id": _university_id(con, row.get("university_name")),
        "major_group": _txt(row.get("major_group")),
        "major_code": mc, "major_id": _major_id(con, row.get("major_name")),
        "major_note": _txt(row.get("major_note")),
        "subject_req": _txt(row.get("subject_req")),
        "min_score": _int(row.get("min_score")),
        "min_rank": rank,
        "max_score": _int(row.get("max_score")),
        "avg_score": _int(row.get("avg_score")),
        "admit_count": _int(row.get("admit_count")),
        "school_province": _txt(row.get("school_province")),
        "source": SOURCE, "as_of": as_of,
        "data_quality": "ok" if rank is not None else "degraded",
        "verified": 0,
    })


def _ingest_plan(row, con, as_of):
    """单行 plan_norm 入库（缺计划数 → data_quality=degraded）。"""
    province, year, category, batch, uni, mc, eid = _common(row, con, "plan_norm", as_of)
    plan_count = _int(row.get("plan_count"))
    dbm.upsert(con, "plan_norm", {
        "evidence_id": eid, "province": province, "year": year,
        "category": category, "batch": batch,
        "university_code": _txt(row.get("university_code")),
        "university_id": _university_id(con, row.get("university_name")),
        "major_code": mc, "major_id": _major_id(con, row.get("major_name")),
        "plan_count": plan_count,
        "school_province": _txt(row.get("school_province")),
        "source": SOURCE, "as_of": as_of,
        "data_quality": "ok" if plan_count is not None else "degraded",
        "verified": 0,
    })


def _ingest_range(row, con, as_of):
    """单行 score_range（一分一段）入库。"""
    province = _txt(row.get("province")) or cfg_zh
    year = _int(row.get("year"))
    category = _txt(row.get("category"))
    score = _int(row.get("score"))
    digest = _row_digest(row)
    eid = ev.evidence_id(province, year, category, "", "", "", SOURCE, digest)
    _make_evidence(con, eid, digest, "score_range", as_of)
    dbm.upsert(con, "score_range", {
        "evidence_id": eid, "province": province, "year": year,
        "category": category, "batch": _txt(row.get("batch")),
        "control_score": _int(row.get("control_score")),
        "score": score, "score_range": _txt(row.get("score_range")),
        "segment_count": _int(row.get("segment_count")),
        "cumulative_count": _int(row.get("cumulative_count")),
        "rank_range": _txt(row.get("rank_range")),
        "source": SOURCE, "as_of": as_of,
    })


CFG = _cfg()
cfg_zh = CFG["province_zh"]
HANDLERS = {
    "score": _ingest_score,
    "major_score": _ingest_major,
    "plan": _ingest_plan,
    "score_range": _ingest_range,
}


def ingest_file(table: str, path: str, con) -> dict:
    """入库单个 CSV，返回 {read, ok, reject, reasons}。"""
    handler = HANDLERS[table]
    as_of = _as_of()
    n_read = n_ok = n_rej = 0
    reasons = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            n_read += 1
            try:
                handler(row, con, as_of)
                n_ok += 1
            except Exception as e:  # noqa: BLE001
                n_rej += 1
                reasons[str(e)[:80]] = reasons.get(str(e)[:80], 0) + 1
    con.commit()
    return {"read": n_read, "ok": n_ok, "reject": n_rej, "reasons": reasons}


def ingest_all(con, province: str = None) -> dict:
    """入库 data/base/ 下已下载文件（按省子目录）。"""
    summary = {}
    base = os.path.join(BASE, "data", "base")
    provs = [province] if province else sorted(
        d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d)))
    for prov in provs:
        pbase = os.path.join(base, prov)
        if not os.path.isdir(pbase):
            continue
        for year_dir in sorted(os.listdir(pbase)):
            ydir = os.path.join(pbase, year_dir)
            if not os.path.isdir(ydir):
                continue
            for table in HANDLERS:
                p = os.path.join(ydir, f"{table}.csv")
                if os.path.exists(p):
                    summary[f"{prov}/{year_dir}/{table}"] = ingest_file(table, p, con)
    return summary


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    s = ingest_all(con)
    for k, v in s.items():
        print(k, v["read"], "ok", v["ok"], "rej", v["reject"])
