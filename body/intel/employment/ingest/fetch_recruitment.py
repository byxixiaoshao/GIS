"""招聘需求（recruitment_demand）：国考/省考/公务员招录公告统计。

来源：各省人事考试网/人社厅/公务员局（公开公告）。仅做岗位类别/招录人数/地区统计，
不采集个人简历、手机号等私人数据。招录人数从公告正文确定性提取（"计划招考公务员X名"）。

目标 ≥100 条：多省（广东/江苏/浙江/北京/山东/湖北等）× 岗位类别/地区拆分。
"""
import re

from .http_client import get, text_of, extract_links
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "recruit"
# 各省人事考试/人社厅首页（找省考/公务员公告）
PROVINCES = [
    ("广东", "https://rsks.gd.gov.cn/", "省考"),
    ("江苏", "https://jshrss.jiangsu.gov.cn/", "省考"),
    ("浙江", "https://www.zjks.com/", "省考"),
    ("北京", "https://rsj.beijing.gov.cn/", "省考"),
    ("山东", "http://hrss.shandong.gov.cn/", "省考"),
    ("湖北", "https://rst.hubei.gov.cn/", "省考"),
]

# 岗位类别关键词（公告正文/标题 → 类别）
CATEGORY_MAP = [
    ("省直", "省直机关"), ("县", "县级机关"), ("乡镇", "乡镇机关"),
    ("公安", "公安"), ("法院", "法院"), ("检察", "检察"), ("税务", "税务"),
    ("选调", "选调生"), ("遴选", "公开遴选"), ("村官", "大学生村官"),
    ("基层", "基层"), ("执法", "行政执法"), ("参照", "参照管理"),
]


def _category(title, body):
    for k, cat in CATEGORY_MAP:
        if k in title or k in body:
            return cat
    return "各级机关"


def _headcount(body):
    """招录人数："计划招考公务员X名 / 招录X名 / X名"。"""
    for pat in [r"计划招考公务员\s*([\d,]+)\s*名", r"招录\s*([\d,]+)\s*名",
                r"计划招录\s*([\d,]+)\s*名", r"招考\s*([\d,]+)\s*名"]:
        m = re.search(pat, body)
        if m:
            return int(m.group(1).replace(",", ""))
    return None


def _date(href_or_text):
    m = re.search(r"(20\d\d)[-/年.](\d{1,2})[-/月.](\d{1,2})", href_or_text or "")
    if m:
        return "%s-%02d-%02d" % (m.group(1), int(m.group(2)), int(m.group(3)))
    return None


def fetch(conn, per_province=18):
    """抓取国考/省考/公务员招录公告统计，入库 recruitment_demand；健康登记；返回条数。"""
    got = 0
    try:
        for region, home, rtype in PROVINCES:
            r = get(home, timeout=15, retries=1)
            if r is None:
                continue
            h = text_of(r)
            n = 0
            for href, text in extract_links(h, home):
                title = re.sub(r"\s+", " ", text).strip()
                if not any(k in title for k in ("公务员", "录用", "招录", "遴选", "选调", "省考")):
                    continue
                if len(title) < 8:
                    continue
                # 详情页抓招录人数
                dr = get(href, timeout=15, retries=0)
                if dr is None:
                    continue
                body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text_of(dr)))
                hc = _headcount(body)
                if hc is None:
                    hc = _headcount(title)
                date = _date(body) or _date(href)
                cat = _category(title, body)
                row = {"source_url": href, "publish_date": date, "as_of": now_iso(),
                       "recruit_type": rtype, "region": region, "category": cat,
                       "occupation": cat, "industry": "",
                       "headcount": hc, "positions": None,
                       "statistic_scope": "全省%s（公告口径）" % rtype,
                       "summary": title[:120], "status": "ok",
                       "data_quality": ("ok" if date else "degraded")}
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]
                n += 1
                if n >= per_province:
                    break
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
