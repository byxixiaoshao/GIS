"""构建有效普通高校主校白名单（任务1/2/3/4）。

- 白名单口径：有 5 位国标码 且 entity_status ∈ (normal, independent_college)；
  排除 继续教育/港澳台/停办/历史旧名/未确认（无码专科，待官方）。
- 独立学院（290）保留独立实体，whitelist=1，entity_status='independent_college'（不并入母体）。
- 无国标码（2,900，专科/职院）+ 新设职院 → entity_status='unconfirmed'（推荐层过滤历史与停办）。
- 校区标记 campus_of（归属母体）；别名保留 alias（不模糊猜）。
- 代码状态 code_status：mapped | unmapped | 待考试院核实（山东/湖北/青海/广东 unmapped 校）。
- 2,404（国标码归并）vs 2,285（名称主校）口径差异在此固化：白名单 = 2,404 中排除非普通实体。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm

HMT = ("香港", "澳门", "台湾")
JX = ("继续教育", "成人", "开放大学", "广播电视大学", "函授")
CAMPUS = ("校区", "分校", "研究院", "研究生院")
# 待考试院核实（5 位省代码省份，任务4：仅院校/专业方向参考）
PRIORITY = ("山东", "湖北", "青海", "广东")


def classify_entity(name: str, nat: str) -> str:
    """实体分类：港澳台/继续教育/独立学院/校区/正常/未确认（白名单判定依据）。"""
    if not name:
        return "unconfirmed"
    if any(k in name for k in HMT):
        return "hmt"
    if any(k in name for k in JX):
        return "continuing_education"
    if "大学" in name and "学院" in name:
        return "independent_college"
    if any(k in name for k in CAMPUS):
        return "campus"
    return "normal" if nat else "unconfirmed"


def campus_parent(name: str) -> str:
    """校区/分校/研究院/研究生院 → 去掉后缀返回主校名；否则 None。"""
    for sep in ("校区", "分校", "研究院", "研究生院"):
        if sep in name:
            return name.split(sep)[0]
    return None


VOCAB = ("职业", "专科", "技术学院", "高等专科", "职业技术学院", "职业学院", "职业技术学院")


def _vocab(name: str) -> bool:
    """是否职业/专科类校名关键词。"""
    return bool(name) and any(k in name for k in VOCAB)


def classify_tier(status: str, nat: str, level: str, whitelist: int, name: str = "") -> str:
    """层级分类：校区/港澳台/继续教育/独立学院/专科职院/本科主校/专科主校/主校未定级。"""
    if status == "campus":
        return "校区"
    if status == "hmt":
        return "港澳台"
    if status == "continuing_education":
        return "继续教育"
    if status == "independent_college":
        return "独立学院" if whitelist else "独立候选待核实"
    if status == "unconfirmed":
        return "专科职院" if _vocab(name) else "未确认"
    # normal
    if level == "本科":
        return "本科主校"
    if level in ("专科", "专科院校"):
        return "专科主校"
    if _vocab(name):
        return "专科主校"
    return "主校未定级"


def build_whitelist(con) -> dict:
    """全量重建 whitelist/tier/code_status/alias：有国标码且正常/独立学院 → 白名单；
    按省 mapped 状态回填 code_status；返回统计。"""
    rows = con.execute(
        "SELECT id, university_name, national_code, province, level_official FROM university").fetchall()
    stats = {}
    tiers = {}
    for uid, name, nat, province, level in rows:
        status = classify_entity(name, nat)
        stats[status] = stats.get(status, 0) + 1
        # 白名单：有码 且 normal/independent_college（独立学院独立实体）
        wl = 1 if (nat and status in ("normal", "independent_college")) else 0
        tier = classify_tier(status, nat, level, wl, name)
        tiers[tier] = tiers.get(tier, 0) + 1
        campus_of = campus_parent(name) if status == "campus" else None
        # 代码状态（全局：该校任一省 mapped；否则按招生省待核实/未映射）
        mapped_any = con.execute(
            "SELECT COUNT(*) FROM code_map WHERE university_name=? AND status='mapped'", (name,)).fetchone()[0]
        if mapped_any:
            code_status = "mapped"
        elif province in PRIORITY:
            code_status = "待考试院核实"
        else:
            code_status = "unmapped"
        con.execute(
            """UPDATE university SET whitelist=?, entity_status=?, alias=?, campus_of=?, code_status=?, tier=?
               WHERE id=?""",
            (wl, status, None, campus_of, code_status, tier, uid))
    con.commit()
    n_wl = con.execute("SELECT COUNT(*) FROM university WHERE whitelist=1").fetchone()[0]
    n_nat = con.execute(
        "SELECT COUNT(DISTINCT national_code) FROM university WHERE national_code IS NOT NULL").fetchone()[0]
    n_main_name = con.execute(
        "SELECT COUNT(*) FROM university WHERE national_code IS NOT NULL AND entity_status='normal'").fetchone()[0]
    n_wl_norm = con.execute(
        "SELECT COUNT(*) FROM university WHERE whitelist=1 AND entity_status='normal'").fetchone()[0]
    n_wl_ind = con.execute(
        "SELECT COUNT(*) FROM university WHERE whitelist=1 AND entity_status='independent_college'").fetchone()[0]
    n_wl_codes = con.execute(
        "SELECT COUNT(DISTINCT national_code) FROM university WHERE whitelist=1").fetchone()[0]
    return {
        "whitelist": n_wl,
        "whitelist_normal": n_wl_norm,
        "whitelist_independent": n_wl_ind,
        "whitelist_unique_codes": n_wl_codes,
        "nat_distinct": n_nat,          # 2,404 国标码归并
        "main_name": n_main_name,       # 2,285 名称主校（normal）
        "stats": stats,
        "tiers": tiers,
    }


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json
    print(json.dumps(build_whitelist(con), ensure_ascii=False, indent=1))
