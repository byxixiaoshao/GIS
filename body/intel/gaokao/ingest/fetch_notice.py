"""官网公告抓取：目标高校招生网 / 阳光高考公告页。

MVP：config target_universities 为空 → 无目标，返回提示（不抓取全国）。
给定 univ_name + 公告页 URL：抓正文 → content_hash（标题|正文归一化）→ notice 行（status=unverified）。
未核实公告不写为"已确认事实"（约束4）。
"""
import hashlib
import os
import re
import urllib.request
from datetime import datetime

import yaml

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOTICE_DIR = os.path.join(BASE, "data", "notices")
UA = {"User-Agent": "gaokao-mod/0.1 (+local)"}


def _cfg():
    with open(os.path.join(BASE, "config.yml"), encoding="utf-8") as f:
        return yaml.safe_load(f)


def _norm_text(html: str) -> str:
    """去标签/空白 → 归一化正文。"""
    html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = re.sub(r"&nbsp;?", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def content_hash(title: str, body: str) -> str:
    return hashlib.sha256((title + "|" + body).encode("utf-8")).hexdigest()[:16]


def fetch_page(url: str, timeout: int = 40) -> dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        html = r.read().decode("utf-8", "ignore")
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    title = _norm_text(title.group(1)) if title else url
    body = _norm_text(html)
    return {"title": title, "body": body, "html_len": len(html), "url": url}


def build_notice(univ_name: str, url: str, source: str = "university-site",
                 notice_type: str = "公告", published_at: str = "") -> dict:
    """抓单页 → notice 行（不含 evidence_id，ingest_notice 生成）。"""
    page = fetch_page(url)
    ch = content_hash(page["title"], page["body"][:8000])
    os.makedirs(NOTICE_DIR, exist_ok=True)
    raw = os.path.join(NOTICE_DIR, f"{ch}.html")
    with open(raw, "w", encoding="utf-8") as f:
        f.write(page["title"] + "\n" + page["body"])
    return {
        "university_code": None, "university_name": univ_name,
        "title": page["title"], "url": url,
        "content_hash": ch, "published_at": published_at or None,
        "notice_type": notice_type, "source": source,
        "status": "unverified",   # 未核实（约束4）
        "fetched_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": datetime.utcnow().strftime("%Y-%m-%d"),
        "_raw_path": raw,
    }


def fetch_targets(con=None) -> dict:
    """按 config target_universities 抓取（MVP 空 → 提示）。"""
    cfg = _cfg()
    targets = cfg.get("target_universities", [])
    if not targets:
        return {"status": "no_target", "detail": "config.target_universities 为空（第二步指定目标高校）"}
    out = {"fetched": [], "failed": []}
    for t in targets:
        name = t.get("name")
        for url in t.get("urls", []):
            try:
                n = build_notice(name, url, t.get("source", "university-site"),
                                 t.get("notice_type", "公告"), t.get("published_at", ""))
                out["fetched"].append(n)
            except Exception as e:  # noqa: BLE001
                out["failed"].append({"name": name, "url": url, "err": str(e)[:120]})
    return out


if __name__ == "__main__":
    print(fetch_targets())
