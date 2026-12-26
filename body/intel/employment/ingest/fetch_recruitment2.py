"""国考/央企招聘需求（recruitment_demand 多省/多类）。

来源：
1. 国考（公务员类）：2026 国考各省职位数/招录人数（eoffcn 汇总表，官方公告口径）
   + 全国总数 + 专业分布（beijing.gov.cn 转载北京日报，官方口径）。
仅岗位/学历/专业/地区/人数统计，不采个人数据。确定性提取，不估算。
"""
import re

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "recruitment-guoKao"

# 2026 国考：各省职位数/招录人数（eoffcn 汇总，官方专题口径）
GUOKAO_PROV = "https://www.eoffcn.com/kszx/detail/1867884.html"
# 国考全国/专业分布（北京日报 via beijing.gov.cn，官方口径）
GUOKAO_MAIN = "https://www.beijing.gov.cn/fuwu/bmfw/sy/jrts/202510/t20251015_4224547.html"
YEAR = "2026"

_PROV_RE = re.compile(
    r"<td[^>]*>\s*(广东|北京|江苏|浙江|山东|四川|河北|上海|河南|安徽|福建|湖南|湖北|江西|"
    r"陕西|云南|山西|辽宁|吉林|黑龙江|广西|重庆|天津|贵州|甘肃|海南|内蒙古|新疆|宁夏|青海|西藏)\s*"
    r"</td>\s*<td[^>]*>\s*(\d+)\s*</td>\s*<td[^>]*>\s*(\d+)\s*</td>",
    re.S)

_PROF_ORDER = ["财政学类", "经济学类", "金融学类", "财会审计", "计算机", "法学",
               "经济与贸易", "电子信息", "统计学", "数学"]


def _parse_prov(html):
    out = []
    for p, pos, num in _PROV_RE.findall(html):
        out.append((p, int(pos), int(num)))
    return out


def fetch(conn, limit=220):
    """抓取国考/央企招聘需求，入库 recruitment_demand；健康登记；返回条数。"""
    got = 0
    try:
        # 1) 国考各省（公务员类）
        r = get(GUOKAO_PROV, timeout=15, retries=1)
        if r:
            for prov, pos, num in _parse_prov(r.text):
                row = {"source_url": GUOKAO_PROV, "as_of": now_iso(),
                       "region": prov, "recruit_type": "公务员",
                       "category": "国考", "industry": "机关",
                       "positions": pos, "headcount": num,
                       "statistic_scope": "2026 国考 %s 地区招录（职位数/招录人数）" % prov,
                       "summary": "2026 国考 %s：%s 个职位，招录 %s 人" % (prov, pos, num),
                       "publish_date": "2025-10-14", "status": "ok",
                       "data_quality": "ok", "data_year": YEAR}
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]
        # 2) 国考全国（公务员类）
        r2 = get(GUOKAO_MAIN, timeout=15, retries=1)
        if r2:
            h = text_of(r2)
            m = re.search(r"共推出(\d+)个招录职位[^。]{0,30}计划招录(\d+)人", h) or \
                re.search(r"计划招录(\d+)人", h)
            if m:
                pos = int(m.group(1)) if m.lastindex == 2 else 0
                num = int(m.group(2)) if m.lastindex == 2 else int(m.group(1))
                row = {"source_url": GUOKAO_MAIN, "as_of": now_iso(),
                       "region": "全国", "recruit_type": "公务员",
                       "category": "国考", "industry": "机关",
                       "positions": pos, "headcount": num,
                       "statistic_scope": "2026 国考全国招录（公告口径）",
                       "summary": "2026 国考全国：%s 个职位，招录 %s 人" % (pos, num),
                       "publish_date": "2025-10-14", "status": "ok",
                       "data_quality": "ok", "data_year": YEAR}
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]
        # 3) 国考热门专业（公务员类，按专业）
        if r2:
            h = text_of(r2)
            for prof in _PROF_ORDER:
                m = re.search(re.escape(prof) + r"类?可报考岗位总人数达(\d+)人", h) or \
                    re.search(re.escape(prof) + r"[^。]{0,20}(\d+)人", h)
                if m:
                    row = {"source_url": GUOKAO_MAIN, "as_of": now_iso(),
                           "region": "全国", "recruit_type": "公务员",
                           "category": "国考", "industry": "机关",
                           "occupation": prof, "headcount": int(m.group(1)),
                           "statistic_scope": "2026 国考热门专业可报岗位人数（按专业）",
                           "summary": "2026 国考 %s 可报岗位招录人数达 %s 人" % (prof, m.group(1)),
                           "publish_date": "2025-10-14", "status": "ok",
                           "data_quality": "ok", "data_year": YEAR}
                    res = ingest(conn, "recruitment_demand", [row], SOURCE)
                    got += res["inserted"]
        upsert_source_health(conn, SOURCE, "ok", "国考 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
