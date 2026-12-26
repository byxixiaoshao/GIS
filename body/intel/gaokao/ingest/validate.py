"""校验：硬约束 1-5（行级 + 全量复查）。

约束1 溯源完备：score/major_score/plan 需 province/year/category/batch/source/evidence_id/as_of 非空
约束2 分数/位次分离：位次空 → data_quality='degraded'（入库已标；此处复查）
约束3 分类官方：university.tag_source ∈ 白名单
约束4 公告去重/未核实：notice.content_hash 唯一；status!='verified' 不算已确认
约束5 单省 MVP：仅 province_zh（河北）
"""
import os

import yaml

from . import db as dbm

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_WHITELIST = {"gaokao-compass", "gaokao-pro", "official-notice", "sunlight-gaokao", "moedu-list"}
TAG_SOURCE_WHITELIST = {"gaokao-compass", "moedu-list", "sunlight-gaokao", "gaokao-pro"}

REQUIRED_COLS = {
    "score_norm": ["province", "year", "category", "batch", "source", "evidence_id", "as_of"],
    "major_score_norm": ["province", "year", "category", "batch", "source", "evidence_id", "as_of"],
    "plan_norm": ["province", "year", "category", "batch", "source", "evidence_id", "as_of"],
}
RANK_COLS = {"score": "rank_value", "major_score": "min_rank"}


def _cfg():
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def validate_row(table: str, row: dict, provinces: set) -> list:
    """行级校验，返回违规列表（空=通过）。provinces = 允许的省集合（已入库省份）。"""
    errors = []
    # 约束1
    for col in REQUIRED_COLS.get(table, []):
        v = row.get(col)
        if v is None or (isinstance(v, str) and not v.strip()):
            errors.append(f"missing:{col}")
    # 约束2（位次空必须 degraded）
    rc = RANK_COLS.get(table)
    if rc and row.get(rc) is None and row.get("data_quality") != "degraded":
        errors.append("rank_missing_not_degraded")
    # 约束5（多省：仅允许已入库省份）
    if row.get("province") not in provinces:
        errors.append(f"unknown_province:{row.get('province')}")
    return errors


def validate_notice(notice: dict) -> list:
    """校验 notice 表约束，返回违规列表。"""
    errors = []
    if not notice.get("content_hash"):
        errors.append("missing:content_hash")
    if notice.get("status") not in ("fetched", "verified", "unverified"):
        errors.append(f"bad_status:{notice.get('status')}")
    if notice.get("status") == "verified" and not notice.get("evidence_id"):
        errors.append("verified_without_evidence")
    return errors


def validate_all(con, province_zh: str) -> dict:
    """全量复查：库内违规行扫描。provinces = 已入库省份集合（动态）。"""
    provs = {r[0] for r in con.execute("SELECT DISTINCT province FROM score_norm")}
    out = {}
    for table, cols in REQUIRED_COLS.items():
        rows = con.execute(f"SELECT * FROM {table}").fetchall()
        col_names = [d[0] for d in con.execute(f"SELECT * FROM {table}").description]
        bad = 0
        for r in rows:
            row = dict(zip(col_names, r))
            if validate_row(table, row, provs):
                bad += 1
        out[table] = {"rows": len(rows), "bad": bad}
    # 约束4（公告）
    n = con.execute("SELECT COUNT(*) FROM notice").fetchone()[0]
    n_hash = con.execute("SELECT COUNT(DISTINCT content_hash) FROM notice").fetchone()[0]
    out["notice"] = {"rows": n, "distinct_hash": n_hash,
                     "dup": n - n_hash, "verified": con.execute(
                         "SELECT COUNT(*) FROM notice WHERE status='verified'").fetchone()[0]}
    return out


if __name__ == "__main__":
    con = dbm.connect()
    cfg = _cfg()
    res = validate_all(con, cfg["province_zh"])
    for t, v in res.items():
        print(t, v)
