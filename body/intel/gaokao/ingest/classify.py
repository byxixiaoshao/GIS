"""高校分类：985/211/民办（院校性质）来自 GaokaoCompass 数据集字段（is_985/is_211/school_nature）。

不靠 LLM 猜。双一流/院校类型/隶属需教育部官方名单（第二步补充，MVP 留空不伪造）。
来源：直接聚合 data/base/<year>/{school-admission,major-admission}.csv（避免依赖 score 表列）。
"""
import csv
import os
from datetime import datetime

import yaml

from . import db as dbm
from . import evidence as ev

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = "gaokao-compass"
TAG_SOURCE = "gaokao-compass"


def _cfg():
    """读 config.yml（惰性）。"""
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _int(v):
    """安全转 int（含 float 字符串），失败返 0。"""
    try:
        return int(float(str(v).strip()))
    except (ValueError, TypeError):
        return 0


def _txt(v):
    """去空白，空 → None。"""
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


def _aggregate() -> dict:
    """读多省 CSV，按校名聚合分类字段（任一 year 为真即真）。"""
    cfg = _cfg()
    base = os.path.join(BASE, "data", "base")
    agg = {}
    for prov in sorted(os.listdir(base)):
        pbase = os.path.join(base, prov)
        if not os.path.isdir(pbase):
            continue
        for ydir in sorted(os.listdir(pbase)):
            for fname in ("score.csv", "major_score.csv"):
                p = os.path.join(pbase, ydir, fname)
                if not os.path.exists(p):
                    continue
                with open(p, encoding="utf-8-sig", newline="") as f:
                    for row in csv.DictReader(f):
                        code = _txt(row.get("university_code"))
                        name = _txt(row.get("university_name"))
                        if not name:
                            continue
                        key = name  # 校名去重（同一校不同年/代码只聚一条）
                        a = agg.setdefault(key, {
                            "code": code, "name": name,
                            "province": None, "nature": None,
                            "is_985": 0, "is_211": 0,
                        })
                        a["province"] = a["province"] or _txt(row.get("school_province"))
                        a["nature"] = a["nature"] or _txt(row.get("school_nature"))
                        a["is_985"] = max(a["is_985"], 1 if _int(row.get("is_985")) == 1 else 0)
                        a["is_211"] = max(a["is_211"], 1 if _int(row.get("is_211")) == 1 else 0)
    return agg


def classify(con) -> dict:
    """读聚合分类字段写回 university（code/name/province/nature/985/211 + 证据）；返回统计。"""
    agg = _aggregate()
    as_of = datetime.utcnow().strftime("%Y-%m-%d")
    n = 0
    for a in agg.values():
        digest = ev.row_digest(a)
        eid = ev.evidence_id("", "", "", "", a["code"], "", SOURCE, digest)
        dbm.upsert(con, "university", {
            "evidence_id": eid,
            "university_code": a["code"],
            "university_name": a["name"],
            "province": a["province"],
            "nature": a["nature"],
            "is_985": a["is_985"],
            "is_211": a["is_211"],
            "is_double_first_class": None,   # 第二步：教育部官方名单补
            "school_type": None,             # 第二步：教育部名单补
            "affiliation": None,             # 第二步：教育部名单补
            "level_official": None,          # 官方层次（本科/专科）
            "tag_source": TAG_SOURCE,
            "tag_as_of": as_of,
            "verified": 0,
        }, update_cols=["province", "nature", "is_985", "is_211"])
        n += 1
    con.commit()
    return {"universities": n}


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    print(classify(con))
