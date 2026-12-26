"""教育部（moe.gov.cn）：专业/就业/劳动教育相关新闻采集。

来源：moe.gov.cn/jyb_xwfb/gzdt_gzdt/（工作动态）。就业/专业/劳动/技能相关 →
major_employment（就业质量/专业）或 policy_events（就业政策）。
"""
import re
from urllib.parse import urljoin

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "moe"
BASE = "https://www.moe.gov.cn/jyb_xwfb/gzdt_gzdt/"

# 相关关键词
KEYWORDS = ("就业", "专业", "劳动", "技能", "职业", "创业", "人才", "校企", "实训")


def _date(href):
    """从 href 提取 tYYYYMMDD → YYYY-MM-DD；无 → None。"""
    m = re.search(r"t(\d{8})", href or "")
    if m:
        d = m.group(1)
        return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])
    return None


def _classify(title):
    """就业/专业相关 → 目标表。"""
    if any(k in title for k in ("就业", "创业", "校企", "人才")):
        return "policy_events"
    if any(k in title for k in ("专业", "劳动", "技能", "职业", "实训")):
        return "major_employment"
    return None


def fetch(conn, limit=25):
    """抓取教育部就业/专业动态，分类入库（policy_events/major_employment），健康登记；返回条数。"""
    got = 0
    try:
        r = get(BASE, timeout=20, retries=1)
        if r is None:
            upsert_source_health(conn, SOURCE, "blocked", "页面不可达")
            return 0
        html = text_of(r)
        n = 0
        for m in re.finditer(r'href=["\']([^"\']+t\d{8}[^"\']*\.html)["\'][^>]*>\s*([^<]{8,90}?)\s*</a>', html):
            href, title = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
            if not any(k in title for k in KEYWORDS):
                continue
            date = _date(href)
            table = _classify(title)
            if table is None:
                continue
            url = urljoin("https://www.moe.gov.cn", href)
            if table == "policy_events":
                row = {"source_url": url, "publish_date": date, "as_of": now_iso(),
                       "title": title, "policy_type": "就业", "level": "部委",
                       "region": "全国", "industry": "", "summary": "", "status": "ok",
                       "data_quality": ("ok" if date else "degraded")}
            else:
                row = {"source_url": url, "publish_date": date, "as_of": now_iso(),
                       "major": "", "major_type": "本科", "metric": "就业/专业动态",
                       "period": "", "summary": title, "status": "ok",
                       "data_quality": ("ok" if date else "degraded")}
            ingest(conn, table, [row], SOURCE)
            got += 1
            n += 1
            if n >= limit:
                break
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
