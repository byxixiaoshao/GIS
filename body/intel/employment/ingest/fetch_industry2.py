"""行业趋势（industry_trends）补充：工信部行业运行数据（重点行业）。

来源：工信部首页运行监测（miit.gov.cn，可达）。标题为官方口径（如
"2026年1—10月电子信息制造业运行情况"）。确定性归类到重点行业；
标题级无具体数值 → value 缺失标 degraded（不估算，fail-closed）。
"""
import re

from .http_client import get, text_of, extract_links
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "miit-data"
MIIT = "https://www.miit.gov.cn/"

# 行业运行标题 → (industry, 口径关键词)
INDUSTRY_MAP = [
    ("电子信息制造业", "电子信息", "半导体"),
    ("软件业", "软件", "数字经济"),
    ("软件和信息技术服务业", "软件", "数字经济"),
    ("互联网和相关服务业", "互联网", "数字经济"),
    ("通信业", "通信", "数字经济"),
    ("汽车工业", "汽车", "高端装备"),
    ("原材料工业", "原材料", "高端装备"),
    ("装备工业", "装备", "高端装备"),
    ("工业", "工业", ""),
]


def _classify(title):
    for label, ind, sub in INDUSTRY_MAP:
        if label in title:
            return ind, sub
    return None, None


def fetch(conn, limit=40):
    """抓取工信部行业运行数据，入库 industry_trends；健康登记；返回条数。"""
    got = 0
    try:
        r = get(MIIT, timeout=20, retries=1)
        if r is None:
            upsert_source_health(conn, SOURCE, "blocked", "工信部不可达")
            return 0
        h = text_of(r)
        seen = set()
        for href, text in extract_links(h, MIIT):
            title = re.sub(r"\s+", " ", text).strip()
            if "运行" not in title and "统计" not in title and "情况" not in title:
                continue
            if len(title) < 10 or title in seen:
                continue
            ind, sub = _classify(title)
            if not ind or ind in ("工业",):
                continue
            seen.add(title)
            date = _date_from(title)
            row = {"source_url": href, "as_of": now_iso(), "industry": ind,
                   "metric": "运行情况", "period": title[:14], "unit": "",
                   "value": None, "value_text": title[:120],
                   "statistic_scope": "全国（工信部运行监测口径）", "region": "全国",
                   "summary": title[:140], "publish_date": date,
                   "status": "ok", "data_quality": ("ok" if date else "degraded")}
            res = ingest(conn, "industry_trends", [row], SOURCE)
            got += res["inserted"]
            if got >= limit:
                break
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got


def _date_from(title):
    """从标题提取期数年份（如 2026年1—10月 → 2026）。"""
    m = re.search(r"(20\d{2})年", title or "")
    return "%s-01-01" % m.group(1) if m else None
