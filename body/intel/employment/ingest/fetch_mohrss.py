"""人社部（mohrss.gov.cn）：就业/人才/职业政策采集。

站点用 EO_Bot JS 反爬（obfuscated challenge），普通请求返回 JS challenge（len<2KB）。
本模块尝试直接列表页；若命中 JS challenge → 记录 blocked（fail-closed，不编造）。
职业能力建设（新职业/紧缺职业）如后续可绕过 JS 再补。
"""
import re
from urllib.parse import urljoin

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "mohrss"
SECTIONS = [
    ("https://www.mohrss.gov.cn/SYrlzyhshbzb/zwgk/zcwj/", "政策文件"),
    ("https://www.mohrss.gov.cn/SYrlzyhshbzb/dongtai/", "工作动态"),
]


def _is_js_challenge(html):
    """EO_Bot JS challenge：len 很小且含 EO_Bot / obfuscated script。"""
    return len(html) < 3000 and ("EO_Bot" in html or "_0x" in html)


def _date(href):
    """从 href 提取 tYYYYMMDD → YYYY-MM-DD；无 → None。"""
    m = re.search(r"t(\d{8})", href or "")
    if m:
        d = m.group(1)
        return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])
    return None


def fetch(conn, limit_each=15):
    """抓取人社部政策列表，入库 policy_events；JS 反爬 → blocked；返回条数。"""
    got = 0
    blocked = []
    for base, section in SECTIONS:
        r = get(base, timeout=20, retries=1)
        if r is None:
            blocked.append(base)
            continue
        html = text_of(r)
        if _is_js_challenge(html):
            blocked.append(base)
            continue
        n = 0
        for m in re.finditer(r'href=["\']([^"\']+t\d{8}[^"\']*\.html)["\'][^>]*>\s*([^<]{8,90}?)\s*</a>', html):
            href, title = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
            date = _date(href)
            url = urljoin("https://www.mohrss.gov.cn", href)
            row = {"source_url": url, "publish_date": date, "as_of": now_iso(),
                   "title": title, "policy_type": "就业", "level": "部委",
                   "region": "全国", "industry": "", "summary": "", "status": "ok",
                   "data_quality": ("ok" if date else "degraded")}
            ingest(conn, "policy_events", [row], SOURCE)
            got += 1
            n += 1
            if n >= limit_each:
                break
    if blocked:
        upsert_source_health(conn, SOURCE, "blocked",
                             "JS 反爬不可解析（%s）" % "、".join(blocked))
    else:
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    return got
