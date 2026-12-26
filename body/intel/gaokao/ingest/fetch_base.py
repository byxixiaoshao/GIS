"""打底下载：hf-mirror 下载 GaokaoCompass 河北四表 CSV。

逐文件（year×table）尝试；"Entry not found" 视为该组合不存在（missing，不失败）。
并发下载；输出 data/base/<year>/<table>.csv。
"""
import os
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_BASE = os.path.join(BASE, "data", "base")
UA = {"User-Agent": "gaokao-mod/0.1 (+local)"}

def _cfg():
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _download(url: str, out: str, timeout: int = 120) -> str:
    """单文件下载（year×table），Entry not found → missing 不失败。"""
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "missing"  # 数据集中不存在（861/1116 不全），非网络失败
        raise
    if data.startswith(b"Entry not found") or b"Entry not found" in data[:200]:
        return "missing"
    if len(data) < 200:
        return "bad"
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as f:
        f.write(data)
    return "ok"


def fetch_all(years=None, workers: int = 6, province: str = None, force: bool = False) -> dict:
    """打底下载：hf-mirror 下载 GaokaoCompass 河北四表 CSV，逐文件尝试，并发输出 data/base/。"""
    cfg = _cfg()
    years = years or cfg["years"]
    prov = province or cfg["province"]
    tables = cfg["tables"]
    jobs = []
    for y in years:
        for tbl, fname in tables.items():
            url = f"{cfg['mirror']}/data/{y}/{prov}/{fname}.csv"
            out = os.path.join(DATA_BASE, prov, str(y), f"{tbl}.csv")
            if not force and os.path.exists(out):
                continue  # 已下载，跳过
            jobs.append((y, tbl, url, out))

    result = {"ok": [], "missing": [], "bad": [], "failed": []}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_download, url, out): (y, tbl, url) for (y, tbl, url, out) in jobs}
        for fut in as_completed(futs):
            y, tbl, url = futs[fut]
            try:
                st = fut.result()
                result[st].append(f"{y}/{tbl}")
            except Exception as e:  # noqa: BLE001
                result["failed"].append(f"{y}/{tbl}:{e}")
    return result


if __name__ == "__main__":
    r = fetch_all()
    print("ok   :", len(r["ok"]), r["ok"])
    print("missing:", len(r["missing"]), r["missing"])
    print("bad  :", len(r["bad"]), r["bad"])
    print("failed:", len(r["failed"]), r["failed"])
