#!/usr/bin/env python3
"""补充学校官网 official_url（复用现有数据源，不抓个人页/不 LLM 猜/不拼域名）。

数据源优先级（复用现有，不新建抓取个人页）：
1. school_index 官网列（若存在）
2. 掌上高考 per-school info.json（404/退役，跳过）
3. 阳光高考 gaokao.chsi.com.cn（412，跳过）
4. 官方名单 apply_official（无官网列）

当前实测（2026-12-22）：school_index 无官网列、per-school info.json 404、阳光高考 412、官方名单无官网
→ 官网字段不可得，全部标 empty（查无，不伪造）；is_official_url 校验保留（非官方域名拒绝）。

约束：仅接受官方/权威域名（.edu.cn/.gov.cn 或已核实官方站）；查不到/不匹配/非官方 → 留空 + empty/unconfirmed，禁止伪造。
"""
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest import db as dbm  # noqa: E402

AS_OF = "2026-12-22"
# 官方/权威域名判定（不拼域名、不猜）
OFFICIAL_SUFFIX = (".edu.cn", ".gov.cn")


def is_official_url(url: str) -> bool:
    """仅接受官方/权威域名（.edu.cn/.gov.cn 或已核实官方站）；非官方/个人页 → False（拒绝）。"""
    if not url:
        return False
    u = url.strip().lower()
    if not u.startswith(("http://", "https://")):
        return False
    host = urllib.parse.urlparse(u).netloc.lower().lstrip("www.")
    if not host:
        return False
    # 官方域名：.edu.cn（高校）/ .gov.cn（政府）；拒绝个人站点/拼凑域名
    return any(host == s or host.endswith(s) for s in OFFICIAL_SUFFIX)


def fetch_official_urls(con):
    """从可及数据源取官网；当前 school_index 无官网列 → 全部 empty（查无，不伪造）。"""
    cols = dbm.table_cols(con, "school_index")
    # 官网列候选（school_index 若含 site/official/url/web 列则复用）
    site_col = next((c for c in cols
                     if any(k in c.lower() for k in ("site", "official", "url", "web", "domain"))), None)
    n_ok = n_unconfirmed = 0
    if site_col:
        rows = con.execute(
            f"SELECT name, {site_col} FROM school_index WHERE {site_col} IS NOT NULL AND {site_col} != ''"
        ).fetchall()
        for name, url in rows:
            url = str(url).strip()
            status = "ok" if is_official_url(url) else "unconfirmed"
            con.execute(
                "UPDATE university SET official_url=?, official_url_source='school_index', "
                "official_url_as_of=?, official_url_status=? WHERE university_name=?",
                (url if status == "ok" else None, AS_OF, status, name))
            if status == "ok":
                n_ok += 1
            else:
                n_unconfirmed += 1
    else:
        # school_index 无官网列（当前实测）：只对白名单/主校（2,410）标 empty（查无，不伪造）；
        # 非白名单（独立学院无码/校区/未确认/港澳台等 2,903）不刷，保持 NULL（不作全量刷 empty）
        # 清回：非白名单之前误刷的 empty → NULL（保持未处理）
        con.execute(
            "UPDATE university SET official_url=NULL, official_url_source=NULL, "
            "official_url_as_of=NULL, official_url_status=NULL "
            "WHERE whitelist=0 AND official_url_status='empty'")
        con.execute(
            "UPDATE university SET official_url=NULL, official_url_source='暂无', "
            "official_url_as_of=?, official_url_status='empty' "
            "WHERE whitelist=1 AND official_url_status IS NULL",
            (AS_OF,))
    con.commit()
    return {"ok": n_ok, "empty": 0, "unconfirmed": n_unconfirmed}


def report(con):
    """主校（白名单 2,410）填充率单独统计；非白名单不刷（保持 NULL）。"""
    total = con.execute("SELECT COUNT(*) FROM university").fetchone()[0]
    wl_total = con.execute("SELECT COUNT(*) FROM university WHERE whitelist=1").fetchone()[0]
    ok = con.execute("SELECT COUNT(*) FROM university WHERE official_url_status='ok'").fetchone()[0]
    empty = con.execute("SELECT COUNT(*) FROM university WHERE official_url_status='empty'").fetchone()[0]
    unc = con.execute("SELECT COUNT(*) FROM university WHERE official_url_status='unconfirmed'").fetchone()[0]
    wl_ok = con.execute("SELECT COUNT(*) FROM university WHERE whitelist=1 AND official_url_status='ok'").fetchone()[0]
    wl_empty = con.execute("SELECT COUNT(*) FROM university WHERE whitelist=1 AND official_url_status='empty'").fetchone()[0]
    wl_unc = con.execute("SELECT COUNT(*) FROM university WHERE whitelist=1 AND official_url_status='unconfirmed'").fetchone()[0]
    # 分开统计：公开源（source != manual_import）vs 手动补录（manual_import，人工工具不计入公开源验收）
    pub_ok = con.execute(
        "SELECT COUNT(*) FROM university WHERE whitelist=1 AND official_url_status='ok' "
        "AND COALESCE(official_url_source,'') != 'manual_import'").fetchone()[0]
    manual_ok = con.execute(
        "SELECT COUNT(*) FROM university WHERE whitelist=1 AND official_url_status='ok' "
        "AND official_url_source='manual_import'").fetchone()[0]
    wl_null = wl_total - wl_ok - wl_empty - wl_unc
    return {"total": total, "ok": ok, "empty": empty, "unconfirmed": unc,
            "fill_rate": round(ok / total * 100, 2) if total else 0,
            # 主校（白名单 2,410）口径
            "whitelist_total": wl_total, "whitelist_ok": wl_ok, "whitelist_empty": wl_empty,
            "whitelist_unconfirmed": wl_unc, "whitelist_null": wl_null,
            "whitelist_fill_rate": round(wl_ok / wl_total * 100, 2) if wl_total else 0,
            # 分开：公开源填充率（不计手动补录） / 手动补录数（单列）
            "public_source_ok": pub_ok, "manual_ok": manual_ok,
            "public_source_fill_rate": round(pub_ok / wl_total * 100, 2) if wl_total else 0}


def main():
    """补充学校官网 official_url（复用现有数据源，校验官方域名，不 LLM 猜/不拼域名）。"""
    con = dbm.connect()
    dbm.init_db(con)
    res = fetch_official_urls(con)
    r = report(con)
    print(json.dumps({"filled": res, "report": r}, ensure_ascii=False))
    print("样例（ok 有则展示，无则说明）：")
    for row in con.execute(
            "SELECT university_name, official_url, official_url_status FROM university "
            "WHERE official_url_status='ok' LIMIT 5"):
        print(" ", row)
    if r["ok"] == 0:
        print("  （当前数据源无官网字段 → 全部 empty/查无；样例='暂无官网/待核实'）")


if __name__ == "__main__":
    main()
