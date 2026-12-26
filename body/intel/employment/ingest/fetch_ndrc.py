"""发改委（ndrc.gov.cn）：产业规划/政策文件采集。

来源：ndrc.gov.cn/xxgk/zcfb/（ghxwj 规划文件 / tz 通知）。政策通知/规划 →
policy_events（含文号）；解读/答记者问过滤（非原始政策，避免口径混用）。
"""
import re
from urllib.parse import urljoin

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "ndrc"
SECTIONS = [
    ("https://www.ndrc.gov.cn/xxgk/zcfb/ghxwj/", "规划文件"),
    ("https://www.ndrc.gov.cn/xxgk/zcfb/tz/", "通知"),
]

# 政策类型关键词
TYPE_MAP = [("就业", "就业"), ("人才", "人才"), ("产业", "产业"), ("能源", "能源"),
            ("数字经济", "数字经济"), ("人工智能", "人工智能"), ("消费", "消费"),
            ("创新", "创新"), ("科技", "科技"), ("区域", "区域")]

# 过滤解读/答记者问
SKIP = ("解读", "答记者问", "新闻发布会", "图解")


def _doc_no(title):
    """提取文号（发改环资规〔2026〕182号 / 发改能源规〔2026〕1741号）。"""
    m = re.search(r"\(([^()]*?〔\d{4}〕[^()]*?)\)", title)
    if m:
        return m.group(1).strip()
    m = re.search(r"([\u4e00-\u9fa5]{2,10}〔\d{4}〕\d+号)", title)
    return m.group(1) if m else None


def _date(href):
    """从 href 提取 tYYYYMMDD → YYYY-MM-DD；无 → None。"""
    m = re.search(r"t(\d{8})", href or "")
    if m:
        d = m.group(1)
        return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])
    return None


def _policy_type(title):
    """标题 → 政策类型（默认 产业）。"""
    for k, t in TYPE_MAP:
        if k in title:
            return t
    return "产业"


def fetch(conn, limit_each=15):
    """抓取发改委政策列表（多页），解析入库，健康登记；返回条数。"""
    got = 0
    try:
        for base, section in SECTIONS:
            # 多页：首页 + index_1/index_2...
            for pi in range(2):
                url = base if pi == 0 else base.rstrip("/") + "/index_%d.html" % pi
                r = get(url, timeout=20, retries=1)
                if r is None:
                    continue
                html = text_of(r)
                n = 0
                for m in re.finditer(r'href=["\']([^"\']+t\d{8}[^"\']*\.html)["\'][^>]*>\s*([^<]{8,90}?)\s*</a>', html):
                    href, title = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
                    if any(s in title for s in SKIP):
                        continue
                    if "/jd/" in href:  # 解读路径跳过
                        continue
                    doc = _doc_no(title)
                    date = _date(href)
                    row = {"source_url": urljoin("https://www.ndrc.gov.cn", href),
                           "publish_date": date, "as_of": now_iso(),
                           "title": title, "doc_no": doc, "policy_type": _policy_type(title),
                           "level": "部委", "region": "全国", "industry": "",
                           "summary": "", "status": "ok",
                           "data_quality": ("ok" if date else "degraded")}
                    ingest(conn, "policy_events", [row], SOURCE)
                    got += 1
                    n += 1
                    if n >= limit_each:
                        break
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
