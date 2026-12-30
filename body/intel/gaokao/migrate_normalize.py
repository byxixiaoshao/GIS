#!/usr/bin/env python3
"""高考数据规范化迁移：gaokao.db → gaokao_norm.db（拆表 ID 引用）。

- university：保留（补入 score/major_score/plan 的 university_name，保证 JOIN 全覆盖）
- major：新建（major_id + major_name UNIQUE，从 major_score/plan distinct）
- major_score/plan：删 university_name/major_name → 加 university_id/major_id（保留原列类型）
- score：删 university_name → 加 university_id
- evidence/score_range/university_tag/school_code/code_map/school_index：保留（原样复制）

读 src 连接、写 dst 连接（跨连接 chunked）；对账：norm 行数 == 原行数。
用法：python3 monitor/gaokao/migrate_normalize.py [--src data/gaokao.db] [--dst data/gaokao_norm.db]
"""
import argparse
import hashlib
import os
import sqlite3
import time


def _clean_univ_name(s):
    """清洗大学名：strip 前导常见脏符号（. / 。/ | / 、 / 〔 / 】 / · / • 等）与空白，
    去重连续空白，trim 首尾。用于入库层 + 查询层兜底，消除脏名
    （如 '.湖南工商大学'→'湖南工商大学'、'|上海建桥学院'→'上海建桥学院'）。"""
    if not s:
        return s
    s = str(s).strip()
    s = s.lstrip("|、〔〕【】·•.。，,()（）[]《「『\"'　 ").strip()
    s = " ".join(s.split())
    return s

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))  # 工作副本根

KEEP = ["evidence", "score_range", "university_tag", "school_code",
        "code_map", "school_index"]
CHUNK = 20000


def _conn(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _tables(cur):
    return {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _cols(cur, tbl):
    return [(r[1], r[2]) for r in cur.execute("PRAGMA table_info(%s)" % tbl).fetchall()]


def _copy(src_cur, dst_cur, tbl, dst_con):
    """从 src_cur 读 tbl 全部，写 dst_cur（chunked，INSERT OR IGNORE）。"""
    cols = [c for c, _ in _cols(src_cur, tbl)]
    src_cur.execute("SELECT %s FROM %s" % (",".join(cols), tbl))
    n = 0
    while True:
        rows = src_cur.fetchmany(CHUNK)
        if not rows:
            break
        ph = ",".join(["?"] * len(cols))
        dst_cur.executemany(
            "INSERT OR IGNORE INTO %s (%s) VALUES (%s)" % (tbl, ",".join(cols), ph),
            [tuple(r) for r in rows])
        dst_con.commit()
        n += len(rows)
    return n


def build_major_and_patch_university(src, dst):
    scon = _conn(src)
    dcon = _conn(dst)
    scur, dcur = scon.cursor(), dcon.cursor()
    t0 = time.time()

    # ---- 1. 建保留表（schema 从 src）+ 复制数据 ----
    for t in KEEP + ["university"]:
        if t not in _tables(scur):
            continue
        sch = scur.execute(
            "SELECT sql FROM sqlite_master WHERE name=? AND type='table'", (t,)).fetchone()
        if sch and sch[0]:
            dcur.execute(sch[0])
    for idx in scur.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL").fetchall():
        if idx[0] and any(("ON %s" % t) in idx[0] for t in KEEP + ["university"]):
            dcur.execute(idx[0])
    dcon.commit()
    for t in KEEP + ["university"]:
        if t not in _tables(scur):
            continue
        n = _copy(scur, dcur, t, dcon)
        print("  keep %s: %d" % (t, n))

    # ---- 2. 补 university（从 src 读，JOIN 全覆盖）----
    # tag_source/evidence_id/tag_as_of 均 NOT NULL（无 default），补行需提供（否则 IGNORE 忽略）
    univ_src = scur.execute("""
        SELECT DISTINCT university_name FROM (
          SELECT university_name FROM score WHERE university_name IS NOT NULL AND university_name != ''
          UNION SELECT university_name FROM major_score WHERE university_name IS NOT NULL AND university_name != ''
          UNION SELECT university_name FROM plan WHERE university_name IS NOT NULL AND university_name != ''
        )""").fetchall()
    nu = 0
    for (name,) in univ_src:
        name = _clean_univ_name(name) or name
        eid = "patch-" + hashlib.sha256((name or "").encode()).hexdigest()[:16]
        dcur.execute(
            "INSERT OR IGNORE INTO university (university_name, tag_source, evidence_id, tag_as_of) "
            "VALUES (?, '', ?, '')", (name, eid))
        nu += 1
        if nu % 5000 == 0:
            dcon.commit()
    dcon.commit()
    print("  patch university: +%d (total %d)" % (nu, dcur.execute(
        "SELECT COUNT(*) FROM university").fetchone()[0]))

    # ---- 3. 建 major ----
    dcur.execute("""CREATE TABLE IF NOT EXISTS major (
        major_id INTEGER PRIMARY KEY AUTOINCREMENT,
        major_name TEXT NOT NULL UNIQUE)""")
    maj = scur.execute("""
        SELECT DISTINCT major_name FROM (
          SELECT major_name FROM major_score WHERE major_name IS NOT NULL AND major_name != ''
          UNION SELECT major_name FROM plan WHERE major_name IS NOT NULL AND major_name != ''
        )""").fetchall()
    dcur.executemany("INSERT OR IGNORE INTO major (major_name) VALUES (?)",
                     [(m[0],) for m in maj])
    dcon.commit()
    print("  major: %d distinct" % dcur.execute(
        "SELECT COUNT(*) FROM major").fetchone()[0])

    # ---- 4. 拆列迁移（内存映射 + chunked 读 src + 写 dst）----
    # 先加载维度映射（dst 连接读，src 连接读行）
    univ_map = {r[0]: r[1] for r in dcon.execute(
        "SELECT university_name, id FROM university").fetchall()}
    major_map = {r[0]: r[1] for r in dcon.execute(
        "SELECT major_name, major_id FROM major").fetchall()}

    def _migrate(tbl, new_tbl, drop, join_major):
        cols = _cols(scur, tbl)
        new_cols = [(c, t) for c, t in cols if c not in drop]
        sel_cols = [c for c, _ in new_cols]
        # 读时需映射列（university_name/major_name），输出时删
        map_cols = ["university_name"] + (["major_name"] if join_major else [])
        read_cols = sel_cols + [c for c in map_cols if c not in sel_cols]
        all_cols = sel_cols + ["university_id"] + (["major_id"] if join_major else [])
        extra_decl = ["university_id INTEGER"] + (["major_id INTEGER"] if join_major else [])
        decl = ",".join(["%s %s" % (c, t) for c, t in new_cols] + extra_decl)
        if any(c == "id" for c, _ in new_cols):
            decl += ", PRIMARY KEY(id)"
        dcur.execute("CREATE TABLE IF NOT EXISTS %s (%s)" % (new_tbl, decl))
        # 读 src（chunked），映射替换，写 dst
        scur2 = scon.cursor()
        scur2.execute("SELECT %s FROM %s" % (",".join(read_cols), tbl))
        n = 0
        while True:
            rows = scur2.fetchmany(CHUNK)
            if not rows:
                break
            out = []
            for r in rows:
                d = dict(r)
                # 保留脏行（university_name/major_name NULL/空 → 引用 NULL，不丢行）
                uid = univ_map.get(d.get("university_name"))
                row_out = [d.get(c) for c in sel_cols] + [uid]
                if join_major:
                    mid = major_map.get(d.get("major_name"))
                    row_out.append(mid)
                out.append(row_out)
            if out:
                ph = ",".join(["?"] * len(all_cols))
                dcur.executemany(
                    "INSERT INTO %s (%s) VALUES (%s)" % (new_tbl, ",".join(all_cols), ph),
                    out)
                dcon.commit()
                n += len(out)
        print("  %s → %s: %d rows" % (tbl, new_tbl, n))
        return n

    r = {}
    r["major_score"] = _migrate("major_score", "major_score_norm",
                                ["university_name", "major_name"], True)
    r["score"] = _migrate("score", "score_norm", ["university_name"], False)
    r["plan"] = _migrate("plan", "plan_norm", ["university_name", "major_name"], True)

    dcon.close()
    scon.close()
    print("迁移耗时 %.1fs" % (time.time() - t0))
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(_ROOT, "data", "gaokao.db"))
    ap.add_argument("--dst", default=os.path.join(_ROOT, "data", "gaokao_norm.db"))
    a = ap.parse_args()
    print("src:", a.src, "\ndst:", a.dst)
    if os.path.exists(a.dst):
        os.remove(a.dst)
    r = build_major_and_patch_university(a.src, a.dst)
    print("RESULT", r)


if __name__ == "__main__":
    main()
