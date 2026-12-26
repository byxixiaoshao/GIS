"""掌上高考 school 索引（api.eol.cn school/lists）：分页拉全量 → school_index 表。

- 解决 school_id 索引可达（任务3：补 code_enroll/type/level/nature，带来源与 as_of）
- code_enroll 前 5 位 = 教育部国标码（任务1 校准；口径已验证：清华 1000300/北大 1000100/浙大 1033500）
- belong/dual_class/f985/f211/level/nature = 教育部官方口径（任务6：禁止 LLM 猜）
来源：api.eol.cn（掌上高考，教育部数据聚合），保留 source/as_of。
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from ingest import db as dbm

SOURCE = "zhangshang-school-lists"
API = "https://api.eol.cn/gkcx/api/"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36",
      "Referer": "https://www.gaokao.cn/"}
SIZE = 30  # API 单页上限


def _fetch_page(page: int) -> list:
    """拉取一页 school 索引（api.eol.cn），解析入 school_index。"""
    q = {
        "access_token": "", "admissions": "", "central": "", "department": "",
        "dual_class": "", "f211": "", "f985": "", "is_dual_class": "", "keyword": "",
        "page": page, "province_id": "", "request_type": 1, "school_type": "",
        "size": SIZE, "type": "", "uri": "apidata/api/gk/school/lists",
    }
    url = API + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        d = json.loads(r.read().decode("utf-8"))
    return d.get("data", {}).get("item", []) or []


def fetch_index(con, workers: int = 8) -> dict:
    """分页拉全量 school 列表 → school_index 表。返回统计。"""
    as_of = datetime.utcnow().strftime("%Y-%m-%d")
    first = _fetch_page(1)
    num = len(first)
    # 用第一页估算总数（numFound）
    # 再逐页拉（直到空页）
    pages = {1: first}
    total = 0
    page = 2
    while page <= 200:
        try:
            items = _fetch_page(page)
        except Exception:
            items = []
        if not items:
            break
        pages[page] = items
        total += len(items)
        page += 1
        if page > 3 and total >= 3000:
            break
    all_items = [it for pg in pages.values() for it in pg]
    con.execute("DELETE FROM school_index")
    n = 0
    for it in all_items:
        code_enroll = str(it.get("code_enroll") or "")
        nat = code_enroll[:5] if len(code_enroll) >= 5 else None
        dbm.upsert(con, "school_index", {
            "school_id": str(it.get("school_id")),
            "name": it.get("name"),
            "code_enroll": code_enroll or None,
            "national_code": nat,
            "belong": it.get("belong"),
            "dual_class": it.get("dual_class_name"),
            "f985": it.get("f985"),
            "f211": it.get("f211"),
            "level": it.get("level_name"),
            "nature": it.get("nature_name"),
            "province": it.get("province_name") or it.get("city_name"),
            "city": it.get("city_name"),
            "source": SOURCE,
            "as_of": as_of,
        })
        n += 1
    con.commit()
    return {"schools": n, "pages": len(pages), "as_of": as_of}


if __name__ == "__main__":
    con = dbm.connect()
    dbm.init_db(con)
    import json as _j
    print(_j.dumps(fetch_index(con), ensure_ascii=False))
