"""类型标签构建：性质（公办/民办/中外合作）+ 层次（本科/专科）+ 重点（985/211）。

来源均为 GaokaoCompass 数据集字段（nature/is_985/is_211/batch），不 LLM 猜（约束3）。
每校可多标签（university_tag 表，UNIQUE(university_id,tag)）。
"""
import os
from datetime import datetime

import yaml

from . import db as dbm

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = "gaokao-compass"

NATURE_TAGS = {
    "公办": "公办", "民办": "民办",
    "中外合作办学": "中外合作办学",
    "内地与港澳台地区合作办学": "内地与港澳台合作办学",
}


def _cfg():
    """读 config.yml（惰性）。"""
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _batch_tags(batch: str):
    """按批次推断层次标签（数据集字段）。"""
    if not batch:
        return []
    b = str(batch)
    tags = []
    if "专科" in b or "高职" in b:
        tags.append("专科")
    if "本科" in b:
        tags.append("本科")
    return tags


def build_tags(con) -> dict:
    """按批次聚合标签 + 主表派生标签（985/211/性质），重建 university_tag；返回统计。"""
    as_of = datetime.utcnow().strftime("%Y-%m-%d")
    # 1) 按校名聚合招生批次（从 score_norm/plan_norm 的 batch，河北）
    batch_by_name = {}
    for t in ("score_norm", "plan_norm"):
        rows = con.execute(
            f"SELECT u.university_name, {t}.batch FROM {t} JOIN university u ON u.id={t}.university_id "
            f"WHERE {t}.batch IS NOT NULL").fetchall()
        for name, batch in rows:
            batch_by_name.setdefault(name, set()).update(_batch_tags(batch))

    # 2) 读 university 主表，派生标签
    univs = con.execute(
        "SELECT id, university_name, nature, is_985, is_211 FROM university").fetchall()
    con.execute("DELETE FROM university_tag")
    n_tag = 0
    n_univ = 0
    for uid, name, nature, is985, is211 in univs:
        tags = []  # (tag, tag_group)
        nat = NATURE_TAGS.get(nature)
        if nat:
            tags.append((nat, "性质"))
        for t in batch_by_name.get(name, []):
            tags.append((t, "层次"))
        if is985 == 1:
            tags.append(("985", "重点"))
        if is211 == 1:
            tags.append(("211", "重点"))
        if not tags:
            tags.append(("未知", "其他"))
        for tag, group in tags:
            dbm.upsert(con, "university_tag", {
                "university_id": uid, "tag": tag, "tag_group": group,
                "source": SOURCE, "as_of": as_of,
            })
            n_tag += 1
        n_univ += 1
    con.commit()
    return {"universities": n_univ, "tags": n_tag}


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    print(build_tags(con))
