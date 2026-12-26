"""央企/国企校园招聘（recruitment_demand 国企类）。

来源：jingjia.org 国央企校招公告汇总（公告+招聘人数）+ 国资委（sasac 新兴际华/国家电网）
+ 山西国资委（山西建投）。仅岗位/地区/人数统计，不采个人数据，确定性提取。
"""
import re

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "recruitment-guoyou"
YEAR = "2026"

# 央企校招公告汇总（公告 + 招聘人数）
JINGJIA = "https://m.jingjia.org/index.php?a=show&c=index&id=527283&m=index"
# 国资委央企校招（新兴际华 450 人 / 国家电网）
SASAC_XINXING = "http://www.sasac.gov.cn/n2588035/n2588325/n2588350/c34935891/content.html"
SASAC_GW = "http://www.sasac.gov.cn/n2588035/n2588325/n2588350/c35416969/content.html"
# 山西国资委（山西建投 721 人）
SHANXI = "https://gzw.shanxi.gov.cn/xwfb/gqzp/202605/t20260528_10135366.shtml"

# 央企校招公告正则：2026XX招聘...N人公告 / N人公告
_ANNOUNCE = re.compile(
    r"((?:20\d\d)?(?:中国|国家电网|国家开发投资|中煤|中广核|中建|中国电科|中国宝武|"
    r"中国南方电网|华润|中国冶金|中国船级|一汽丰田|广东能源|内蒙古电力|中国水利水电|"
    r"中国煤炭地质|中国星网|中国电子|中国化学|中国南方航空|中国铝业|国机|中国出版|"
    r"中国建科|中国建研|鞍钢|中投)[^|]{0,24}?招聘[^|]{0,30}?(\d+)人公告|"
    r"招聘(\d+)人公告|校园招聘(\d+)人公告)")


def fetch(conn, limit=120):
    """抓取央企/国企校园招聘，入库 recruitment_demand；健康登记；返回条数。"""
    got = 0

    def _fetch_jingjia():
        # 1) 央企校招公告汇总（jingjia）
        nonlocal got
        r = get(JINGJIA, timeout=15, retries=1)
        if r:
            h = text_of(r)
            # 行内公告+人数
            for m in _ANNOUNCE.finditer(h):
                txt = re.sub(r"\s+", " ", m.group(0))
                num = None
                for g in m.groups():
                    if g and g.isdigit():
                        num = int(g)
                        break
                if not num:
                    continue
                name = txt[:22]
                row = {"source_url": JINGJIA, "as_of": now_iso(),
                       "region": "全国", "recruit_type": "国企",
                       "category": "央企校招", "industry": "央国企",
                       "occupation": name, "headcount": num,
                       "statistic_scope": "2026 央企/国企校园招聘公告（招聘人数，公告口径）",
                       "summary": "%s（招聘 %s 人）" % (name, num),
                       "publish_date": "2025-11-24", "status": "ok",
                       "data_quality": "ok", "data_year": YEAR}
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]
                if got >= limit:
                    break

    def _fetch_sasac():
        # 2) 国资委新兴际华（450 人）
        nonlocal got
        for name, u in [("新兴际华集团", SASAC_XINXING), ("国家电网", SASAC_GW)]:
            r2 = get(u, timeout=15, retries=1)
            if not r2:
                continue
            h = text_of(r2)
            m = re.search(r"计划招聘人数(\d+)余人", h) or re.search(r"招聘(\d+)人", h)
            if m:
                num = int(m.group(1))
                row = {"source_url": u, "as_of": now_iso(),
                       "region": "全国", "recruit_type": "国企",
                       "category": "央企校招", "industry": "央国企",
                       "occupation": name, "headcount": num,
                       "statistic_scope": "2026 %s 校招（招聘人数）" % name,
                       "summary": "%s 2026 校招计划招聘 %s 人" % (name, num),
                       "publish_date": "2025-11-24", "status": "ok",
                       "data_quality": "ok", "data_year": YEAR}
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]

    def _fetch_shanxi():
        # 3) 山西建投（721 人）
        nonlocal got
        r3 = get(SHANXI, timeout=15, retries=1)
        if r3:
            h = text_of(r3)
            m = re.search(r"提供(\d+)个岗位[^。]{0,20}招聘(\d+)人", h) or re.search(r"共计招聘(\d+)人", h)
            if m:
                num = int(m.group(2)) if m.lastindex == 2 else int(m.group(1))
                row = {"source_url": SHANXI, "as_of": now_iso(),
                       "region": "山西", "recruit_type": "国企",
                       "category": "国企校招", "industry": "建筑",
                       "occupation": "山西建设投资集团", "headcount": num,
                       "statistic_scope": "2026 山西建投校招（招聘人数）",
                       "summary": "山西建投 2026 校招：212 个岗位，招聘 %s 人" % num,
                       "publish_date": "2026-05-28", "status": "ok",
                       "data_quality": "ok", "data_year": YEAR}
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]

    try:
        _fetch_jingjia()
        _fetch_sasac()
        _fetch_shanxi()
        upsert_source_health(conn, SOURCE, "ok", "央企校招 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
