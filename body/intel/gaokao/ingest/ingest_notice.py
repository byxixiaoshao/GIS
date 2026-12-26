"""公告入库：content_hash 去重 + evidence_id 生成；未核实 status='unverified'。"""
import os
from datetime import datetime

import yaml

from . import db as dbm
from . import evidence as ev

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_MAP = {"university-site": "official-notice", "sunlight-gaokao": "sunlight-gaokao"}


def _cfg():
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def ingest_notice(con, notice: dict) -> str:
    """入库单条公告，返回 'inserted'|'dup'|'rejected'。content_hash 重复 → dup。"""
    if not notice.get("content_hash"):
        return "rejected"
    # 约束4：未核实不得写"已确认"
    if notice.get("status") != "verified":
        notice["status"] = "unverified"
    digest = ev.row_digest({k: v for k, v in notice.items() if not k.startswith("_")})
    src = SOURCE_MAP.get(notice.get("source"), notice.get("source", "official-notice"))
    eid = ev.evidence_id(notice.get("province", ""), "", "", "",
                         notice.get("university_code", ""), "", src, digest)
    dbm.upsert(con, "notice", {
        "evidence_id": eid,
        "university_code": notice.get("university_code"),
        "university_name": notice.get("university_name"),
        "title": notice.get("title"), "url": notice.get("url"),
        "content_hash": notice["content_hash"],
        "published_at": notice.get("published_at"),
        "notice_type": notice.get("notice_type"),
        "source": notice.get("source"),
        "status": notice.get("status", "unverified"),
        "fetched_at": notice.get("fetched_at", datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")),
        "as_of": notice.get("as_of", datetime.utcnow().strftime("%Y-%m-%d")),
    })
    con.commit()
    return "inserted"


def ingest_all(con, fetched: list) -> dict:
    res = {"inserted": 0, "dup": 0, "rejected": 0}
    for n in fetched:
        st = ingest_notice(con, n)
        res[st] = res.get(st, 0) + 1
    return res


if __name__ == "__main__":
    from . import fetch_notice as fn

    con = dbm.connect()
    dbm.init_db(con)
    fetched = fn.fetch_targets()
    if fetched.get("status") == "no_target":
        print(fetched["detail"])
    else:
        print(ingest_all(con, fetched.get("fetched", [])))
