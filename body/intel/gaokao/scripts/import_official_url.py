#!/usr/bin/env python3
"""手动导入学校官网（CSV/后台补录官方 URL）。

- 仅接受官方/权威域名（.edu.cn/.gov.cn，`is_official_url` 校验）；非官方/百科/伪官方 → 拒绝（不写）。
- 校验通过后写入：official_url + official_url_source='manual_import' + official_url_as_of + status='ok'。
- evidence_id = sha256(url)[:16]（溯源）；仅接受白名单/主校（whitelist=1），非白名单跳过。
- 禁止 LLM 猜 / 拼域名 / 百科链接；只写入人工核实的官方 URL。

CSV 格式（表头）：university_name,url
"""
import csv
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ingest import db as dbm  # noqa: E402
from scripts.fetch_official_url import is_official_url  # noqa: E402

AS_OF = "2026-12-22"


def import_csv(con, csv_path: str):
    """CSV 补录：university_name,url → 校验 .edu.cn/.gov.cn 后写 ok。返回统计+样例。"""
    ok = rejected = not_found = 0
    samples = []
    with open(csv_path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = (row.get("university_name") or "").strip()
            url = (row.get("url") or "").strip()
            if not name or not url:
                continue
            # 只接受官方/权威域名；非官方 → 拒绝（不写）
            if not is_official_url(url):
                rejected += 1
                samples.append({"university_name": name, "url": url, "status": "rejected_non_official"})
                continue
            # 仅白名单/主校（whitelist=1）
            hit = con.execute(
                "SELECT id FROM university WHERE university_name=? AND whitelist=1", (name,)).fetchone()
            if not hit:
                not_found += 1
                samples.append({"university_name": name, "url": url, "status": "not_in_whitelist"})
                continue
            eid = hashlib.sha256(url.encode()).hexdigest()[:16]
            con.execute(
                "UPDATE university SET official_url=?, official_url_source='manual_import', "
                "official_url_as_of=?, official_url_status='ok' WHERE university_name=?",
                (url, AS_OF, name))
            ok += 1
            samples.append({"university_name": name, "url": url, "status": "ok", "evidence_id": eid})
    con.commit()
    return {"ok": ok, "rejected": rejected, "not_found": not_found, "samples": samples[:5]}


def main():
    """手动导入学校官网（CSV/后台补录），仅接受官方域名，写 official_url + 溯源。"""
    if len(sys.argv) < 2:
        print("用法: python -B scripts/import_official_url.py <csv>")
        print("CSV 表头: university_name,url（示例: 清华大学,https://www.tsinghua.edu.cn）")
        return
    con = dbm.connect()
    dbm.init_db(con)
    res = import_csv(con, sys.argv[1])
    import json
    print(json.dumps(res, ensure_ascii=False))
    for s in res["samples"]:
        print(" ", s)


if __name__ == "__main__":
    main()
