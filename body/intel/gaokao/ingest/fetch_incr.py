"""增量抓取：掌上高考 static-data.gaokao.cn（无 auth）。

流程：下载 gaokao-pro school-index.json.gz（校名→school_id）→ 按 db.university 校名匹配 id
      → 抓 school/{id}/info.json → data/incr/school_{id}.json。
注意：2026-06 起 per-school plan/score 静态对象 404（已移 api.zjzw.cn 动态）；school/info.json 幸存。
"""
import gzip
import json
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INCR_DIR = os.path.join(BASE, "data", "incr")
INDEX_URL = "https://raw.githubusercontent.com/HA7CH/gaokao-pro/main/data/school-index.json.gz"
UA = {"User-Agent": "gaokao-mod/0.1 (+local)"}


def _cfg():
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _get(url: str, timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_index() -> dict:
    """下载+解析 school-index.json.gz → {校名: school_id}。"""
    data = _get(INDEX_URL)
    try:
        obj = json.loads(gzip.decompress(data))
    except Exception:  # noqa: BLE001
        obj = json.loads(data)
    mapping = {}
    # 支持 dict 或 list 结构
    items = obj if isinstance(obj, list) else obj.get("data", obj.get("schools", []))
    for it in items:
        if isinstance(it, dict):
            name = it.get("name") or it.get("school_name")
            sid = it.get("school_id") or it.get("id")
            if name and sid:
                mapping[name] = sid
    return mapping


def fetch_school_info(school_id, base_url: str, timeout: int = 40) -> dict:
    url = f"{base_url}/school/{school_id}/info.json"
    data = _get(url, timeout)
    return json.loads(data)


def fetch_for_universities(con, workers: int = 6) -> dict:
    """按 db.university 校名匹配 id，抓 info.json。"""
    cfg = _cfg()
    base = cfg["incr_base"]
    mapping = load_index()
    names = [r[0] for r in con.execute(
        "SELECT DISTINCT university_name FROM university WHERE university_name IS NOT NULL").fetchall()]
    matched = {n: mapping[n] for n in names if n in mapping}
    os.makedirs(INCR_DIR, exist_ok=True)
    result = {"matched": len(matched), "fetched": [], "failed": []}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fetch_school_info, sid, base): (n, sid) for n, sid in matched.items()}
        for fut in as_completed(futs):
            n, sid = futs[fut]
            try:
                info = fut.result()
                p = os.path.join(INCR_DIR, f"school_{sid}.json")
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(info, f, ensure_ascii=False)
                result["fetched"].append({"name": n, "school_id": sid, "path": p})
            except Exception as e:  # noqa: BLE001
                result["failed"].append({"name": n, "school_id": sid, "err": str(e)[:100]})
    return result


if __name__ == "__main__":
    from . import db as dbm

    con = dbm.connect()
    r = fetch_for_universities(con)
    print("matched:", r["matched"], "| fetched:", len(r["fetched"]), "| failed:", len(r["failed"]))
