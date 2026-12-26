"""单省 MVP 一键：init_db → fetch → ingest → classify → validate → smoke。

用法：/root/monitor-venv/bin/python -B scripts/run_mvp.py [--skip-fetch]
"""
import argparse
import os
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ingest import classify, db as dbm, fetch_base, ingest_base, validate  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = yaml.safe_load(open(os.path.join(BASE, "config.yml"), encoding="utf-8"))


def main():
    """单省 MVP 一键：init_db → fetch → ingest → classify → validate → smoke。"""
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-fetch", action="store_true", help="跳过下载（用已有 data/base）")
    args = ap.parse_args()

    con = dbm.connect()
    dbm.init_db(con)
    print("== 建表 ok ==")

    if not args.skip_fetch:
        print("== 下载河北四表 ==")
        r = fetch_base.fetch_all()
        print("   ok:", len(r["ok"]), "| missing:", len(r["missing"]),
              "| bad:", len(r["bad"]), "| failed:", len(r["failed"]))
        if r["missing"]:
            print("   missing 文件:", r["missing"])

    print("== 打底入库 ==")
    s = ingest_base.ingest_all(con)
    tot_read = sum(v["read"] for v in s.values())
    tot_ok = sum(v["ok"] for v in s.values())
    tot_rej = sum(v["reject"] for v in s.values())
    print(f"   文件 {len(s)} | 行 {tot_read} | 入库 {tot_ok} | 拒绝 {tot_rej}")

    print("== 高校分类 ==")
    c = classify.classify(con)
    print("   高校数:", c["universities"])

    print("== 全量校验 ==")
    v = validate.validate_all(con, CFG["province_zh"])
    for t, r in v.items():
        flag = "OK" if (r.get("bad", 0) == 0 and r.get("dup", 0) == 0) else "!!"
        print(f"   [{flag}] {t}: {r}")

    con.close()
    print("== MVP 完成 ==")


if __name__ == "__main__":
    main()
