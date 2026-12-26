"""报考代码构建：区分两套代码（硬约束1/3）。

- 5 位 = 教育部国标码（跨省稳定），仅当 code ∈ 官方国标码表 且 校名一致 才认定为国标码（不靠位数猜）
- ≤4 位 = 省招生代码/院校代号（province+year，不可跨省/跨年复用）→ school_code 表
- 无法映射（有省代码无国标码）→ code_map.status='unmapped'（禁止猜测）
- 5 位但不在国标码表 / 校名不一致 → 'ambiguous'（不写入 national_code）
"""
import os
from datetime import datetime

import yaml

from . import db as dbm
from . import evidence as ev

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = "gaokao-compass"

# 教育部国标码（官方固定，985/211 抽查表，用于验证口径——非全量，全量表第二步补）
NATIONAL_CODES = {
    "10001": "北京大学", "10002": "中国人民大学", "10003": "清华大学",
    "10006": "北京航空航天大学", "10007": "北京理工大学", "10008": "北京科技大学",
    "10010": "北京化工大学", "10019": "中国农业大学", "10022": "北京林业大学",
    "10027": "北京师范大学", "10030": "北京外国语大学", "10034": "中央财经大学",
    "10036": "对外经济贸易大学", "10052": "中央民族大学", "10053": "中国政法大学",
    "10055": "南开大学", "10056": "天津大学", "10080": "河北工业大学",
    "10141": "大连理工大学", "10145": "东北大学", "10151": "大连海事大学",
    "10183": "吉林大学", "10213": "哈尔滨工业大学", "10217": "哈尔滨工程大学",
    "10246": "复旦大学", "10247": "同济大学", "10248": "上海交通大学",
    "10251": "华东理工大学", "10254": "上海海事大学", "10269": "华东师范大学", "10272": "上海财经大学",
    "10284": "南京大学", "10285": "苏州大学", "10286": "东南大学",
    "10287": "南京航空航天大学", "10288": "南京理工大学", "10335": "浙江大学",
    "10358": "中国科学技术大学", "10384": "厦门大学", "10422": "山东大学",
    "10423": "中国海洋大学", "10425": "中国石油大学(华东)", "10459": "郑州大学",
    "10486": "武汉大学", "10487": "华中科技大学", "10532": "湖南大学",
    "10533": "中南大学", "10558": "中山大学", "10561": "华南理工大学",
    "10610": "四川大学", "10611": "重庆大学", "10614": "电子科技大学",
    "10698": "西安交通大学", "10699": "西北工业大学", "10712": "西北农林科技大学",
    "10730": "兰州大学", "10651": "西南财经大学", "10307": "南京农业大学",
}


def _cfg():
    """读 config.yml（惰性）。"""
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _same_name(a, b):
    """宽松同名：全角/半角括号归一后相等或互相包含。"""
    if not a or not b:
        return False
    a, b = a.replace("（", "(").replace("）", ")"), b.replace("（", "(").replace("）", ")")
    return a == b or a in b or b in a


def _nat_codes(con) -> dict:
    """全量国标码表：从 school_index（掌上高考官方口径）构建 {code: 官方校名}。"""
    d = {}
    for code, name in con.execute(
            "SELECT national_code, name FROM school_index WHERE national_code IS NOT NULL AND name IS NOT NULL"):
        if code and name:
            d.setdefault(str(code), name)
    return d


def _cross_check(nat_codes: dict) -> dict:
    """school_index 口径与内置 56 个 985/211 官方固定码交叉验证（防 school_index 误标）。"""
    ok = bad = 0
    mismatches = []
    for code, name in NATIONAL_CODES.items():
        if code in nat_codes:
            if _same_name(nat_codes[code], name):
                ok += 1
            else:
                bad += 1
                mismatches.append((code, name, nat_codes[code]))
    return {"ok": ok, "bad": bad, "mismatches": mismatches[:10]}


def _classify_rows(rows, nat_codes):
    """遍历 score/major_score 行：5 位国标码（校名一致→已验证）/ 5 位非已知→省码候选标 unmapped / ≤4 位→省码候选。"""
    nat_by_name = {}      # name -> set(national_code)
    nat_verified = set()  # 已验证国标码
    amb = []              # 5位但校名不符/不在表
    school_rows = []      # 省招生代码候选
    for prov, year, cat, batch, name, code, group in rows:
        if not code:
            continue
        code = str(code).strip()
        if len(code) == 5:
            official = nat_codes.get(code)
            if official and _same_name(official, name):
                nat_by_name.setdefault(name, set()).add(code)
                nat_verified.add(code)
            else:
                # 5位但非已知国标码：口径待核实（可能5位省代码或国标码表未覆盖）
                # 不猜测——按省招生代码候选处理，code_map 标 unmapped
                amb.append((prov, year, name, code))
                school_rows.append((prov, year, cat, batch, name, code, group))
        elif 0 < len(code) <= 4:
            school_rows.append((prov, year, cat, batch, name, code, group))
    return nat_by_name, nat_verified, amb, school_rows


def _write_national(con, nat_by_name):
    """写入 university.national_code（仅验证过的）。"""
    for name, codes in nat_by_name.items():
        for c in codes:
            con.execute("UPDATE university SET national_code=? WHERE university_name=?",
                        (c, name))
    con.commit()


def _write_school_code(con, school_rows, as_of):
    """写 school_code（省招生代码，含溯源）。返回条数。"""
    con.execute("DELETE FROM school_code")
    n_sch = 0
    for prov, year, cat, batch, name, code, group in school_rows:
        digest = ev.row_digest({"p": prov, "y": year, "n": name, "c": code})
        eid = ev.evidence_id(prov, year, cat or "", batch or "", name, "", SOURCE, digest)
        dbm.upsert(con, "school_code", {
            "evidence_id": eid, "province": prov, "year": year,
            "category": cat, "batch": batch, "university_name": name,
            "code": code, "code_len": len(code), "source": SOURCE,
            "source_url": "", "as_of": as_of,
        })
        n_sch += 1
    con.commit()
    return n_sch


def _write_code_map(con, school_rows, nat_by_name, as_of):
    """写 code_map（映射链路）。返回 (n_map, n_unmapped)。"""
    con.execute("DELETE FROM code_map")
    n_map = n_unmapped = 0
    seen = set()
    for prov, year, cat, batch, name, code, group in school_rows:
        key = (name, prov, year)
        if key in seen:
            continue
        seen.add(key)
        nat = sorted(nat_by_name.get(name, []))
        status = "mapped" if nat else "unmapped"
        dbm.upsert(con, "code_map", {
            "university_name": name, "national_code": nat[0] if nat else None,
            "province": prov, "year": year, "school_code": code,
            "major_group": group, "status": status,
            "evidence_id": ev.evidence_id(prov, year, "", "", name, "", SOURCE,
                                          ev.row_digest({"n": name, "c": code})),
            "as_of": as_of,
        })
        n_map += 1
        if status == "unmapped":
            n_unmapped += 1
    con.commit()
    return n_map, n_unmapped


def build_codes(con, provinces: list = None) -> dict:
    """构建 school_code/code_map/national_code：5 位码→国标码交叉验证（不猜测，
    5 位非已知→省码候选标 unmapped）；写入三表并返回统计。"""
    as_of = datetime.utcnow().strftime("%Y-%m-%d")
    nat_codes = _nat_codes(con)
    cross = _cross_check(nat_codes)
    rows = con.execute(
        """SELECT DISTINCT s.province, s.year, s.category, s.batch, u.university_name,
                  s.university_code, s.major_group
           FROM score_norm s JOIN university u ON u.id=s.university_id
           UNION
           SELECT DISTINCT ms.province, ms.year, ms.category, ms.batch, u.university_name,
                  ms.university_code, ms.major_group
           FROM major_score_norm ms JOIN university u ON u.id=ms.university_id""").fetchall()

    nat_by_name, nat_verified, amb, school_rows = _classify_rows(rows, nat_codes)

    # 写入 university.national_code（仅验证过的）
    _write_national(con, nat_by_name)

    # 写 school_code（省招生代码，含溯源）
    n_sch = _write_school_code(con, school_rows, as_of)

    # 写 code_map（映射链路）
    n_map, n_unmapped = _write_code_map(con, school_rows, nat_by_name, as_of)

    return {
        "national_verified": len(nat_verified),
        "national_names": len(nat_by_name),
        "national_table_size": len(nat_codes),
        "cross_check": cross,
        "ambiguous": len(amb),
        "school_codes": n_sch,
        "code_map": n_map,
        "unmapped": n_unmapped,
        "amb_samples": amb[:8],
    }


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    print(json.dumps(build_codes(con), ensure_ascii=False, indent=1))
