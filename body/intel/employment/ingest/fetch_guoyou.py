"""央企/国企岗位明细（recruitment_demand，recruit_type=央企/国企）。

来源：国家电网各省级公司校招公告（东南大学就业网 ee.seu.edu.cn 转载，含全国省公司
专业类+具体专业；国网陕西 m.gccrcw.com 岗位条件表）。岗位宏观统计，不采个人数据；
确定性正则解析（公告文本），不估算；专业类=明确专业大类，具体专业=明确专业。

说明：国网公告「招聘专业主要包括：电工类（包含电气工程、电力系统及其自动化...），
电子信息类（包含计算机科学与技术...），少量招收：土木工程、会计学...」——
专业类+具体专业均为官方口径，按岗位明细（employer/position/major_req/edu/region）入库。
"""
import re

from .http_client import get
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "recruitment-guoyou"
YEAR = "2025"

# 国网省公司校招公告（专业类+具体专业；东南大学就业网转载全国公告）
GUOYOU_PAGES = [
    ("国家电网有限公司总部",
     "https://www.cpnn.com.cn/news/zhaopinxinxi2023/202410/t20241025_1745973.html",
     "国家电网有限公司2025年招聘高校毕业生（总部+各分部，招聘计划/专业/学历）"),
    ("国家电网（全国省公司第二批）",
     "https://ee.seu.edu.cn/2025/0218/c25267a518905/page.htm",
     "国家电网公司2025年高校毕业生招聘（第2批，全国省公司专业类+具体专业+学历）"),
    ("国网陕西省电力公司",
     "https://m.gccrcw.com/region/shanx/sanxqsy/202502/24118142.html",
     "国网陕西省电力有限公司2025年招聘高校毕业生公告（第二批，岗位条件表）"),
]

# 专业类 → 大类标签
CATEGORY_LABEL = {
    "电工类": "电工类（电气工程/电力系统及其自动化/电气工程及其自动化/高电压与绝缘技术/电力电子与电力传动等）",
    "电子信息类": "电子信息类（计算机科学与技术/软件工程/信息与通信工程/通信与信息系统/网络空间安全/人工智能等）",
    "其他工学类": "其他工学类（土木工程/机械工程/自动化/环境工程/测绘工程/水利水电工程等）",
    "金融财会类": "金融财会类（会计学/财务管理/审计学等）",
    "管理类": "管理类（技术经济及管理/工程管理/管理科学与工程/人力资源管理/企业管理等）",
    "其他专业": "其他专业（法学/马克思主义哲学/汉语言文学等）",
}


def _strip_tags(h):
    t = re.sub(r"<script.*?</script>", " ", h, flags=re.S | re.I)
    t = re.sub(r"<style.*?</style>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t)


def _decode(r):
    try:
        return r.content.decode("utf-8", "ignore")
    except Exception:
        return r.content.decode("gbk", "ignore")


def _decode_detect(r):
    """自动检测编码（UTF-8 严格失败 → GBK）。"""
    try:
        return r.content.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return r.content.decode("gbk")
        except Exception:
            return r.content.decode("utf-8", "ignore")


def _parse_company(txt):
    """解析公告文本中的省公司段落 → [(company, category, majors, edu)]。"""
    out = []
    # 按公司名分块（国网XX电力公司/国家电网有限公司XX分部）
    companies = re.findall(r"(国网[\u4e00-\u9fa5]{2,10}电力有限公司|国家电网有限公司[\u4e00-\u9fa5]{2,8}分部|国家电网有限公司技术学院分公司|中共国家电网有限公司党校)", txt)
    if not companies:
        return out
    # 公司名 → 段落到下一个公司名
    spans = []
    for m in re.finditer(r"(国网[\u4e00-\u9fa5]{2,10}电力有限公司|国家电网有限公司[\u4e00-\u9fa5]{2,8}分部|国家电网有限公司技术学院分公司|中共国家电网有限公司党校)", txt):
        spans.append((m.start(), m.group(1)))
    for i, (pos, name) in enumerate(spans):
        end = spans[i + 1][0] if i + 1 < len(spans) else len(txt)
        block = txt[pos:end]
        # 招聘专业类 + 具体专业：电工类（包含电气工程、电力系统及其自动化...）
        cats = re.findall(r"([电工信息其他金融管理][\u4e00-\u9fa5]{0,6}类|其他专业)[（(]?[^（(]*(?:、[^（(]*)*?[）)]?", block)
        # 明确专业类 + 具体专业（必须括号才取具体专业，无括号=仅专业类）
        for catm in re.finditer(r"(电工类|电子信息类|其他工学类|金融财会类|管理类|其他专业)[（(]([^）)]{0,200})[）)]", block):
            cat = catm.group(1)
            detail = (catm.group(2) or "").strip()
            if cat not in CATEGORY_LABEL:
                continue
            # 具体专业列表（剔除“包含/包括/主要”等前缀词）
            detail_clean = re.sub(r"^(包含|包括|主要包括|主要含|主要有)", "", detail)
            majors = re.findall(r"([\u4e00-\u9fa5]{2,14}工程|[\u4e00-\u9fa5]{2,14}学|[\u4e00-\u9fa5]{2,14}技术)", detail_clean)
            majors = [m for m in majors if "专业" not in m and "包含" not in m and "包括" not in m and "主要" not in m and not m.isdigit() and len(m) >= 2][:12]
            if not majors and detail:
                majors = [detail[:40]]
            out.append((name, cat, majors[:12] or [cat], "本科及以上" if "硕士" not in block[:400] else "硕士研究生及以上"))
        # 取首个大块即可（省公司明细多在正文）
    return out


def _parse_shaanxi(raw_html, txt=None):
    """解析国网陕西岗位条件表（原始 HTML <table><tr><td>）。"""
    out = []
    for t in re.findall(r"<table[^>]*>(.*?)</table>", raw_html, re.S | re.I):
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.S | re.I):
            cells = [re.sub(r"<[^>]+>", " ", c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)]
            cells = [re.sub(r"\s+", " ", c) for c in cells if c]
            if len(cells) < 4:
                continue
            num, pos, cond, loc = cells[0], cells[1], cells[2], cells[3]
            if not num.isdigit() or len(pos) < 3 or len(cond) < 3:
                continue
            out.append(("国网陕西省电力公司", pos, [re.sub(r"\s+", "", cond)[:40]], "专科及以上" if "专科" in cond else "本科及以上", loc))
    return out


def fetch(conn, limit=1200):
    """抓取央企/国企岗位明细，入库 recruitment_demand；健康登记；返回条数。"""
    got = 0
    try:
        rows = []
        for employer, url, title in GUOYOU_PAGES:
            r = get(url, timeout=25, retries=1)
            if not r or r.status_code != 200:
                continue
            txt = _strip_tags(_decode_detect(r))
            if "国网陕西省" in employer or "陕西" in employer:
                raw = _decode_detect(r)
                parsed = _parse_shaanxi(raw)
            else:
                parsed = _parse_company(txt)
            for company, pos, majors, edu, *loc in parsed:
                if len(majors) == 1 and majors[0] in CATEGORY_LABEL:
                    major_str = CATEGORY_LABEL[majors[0]]
                else:
                    major_str = "、".join(majors)
                row = {
                    "source_url": url, "as_of": now_iso(),
                    "region": "陕西" if "陕西" in company else ("北京" if "北京" in company or "总部" in company else "全国"),
                    "recruit_type": "央企",
                    "category": "岗位明细",
                    "industry": "电力",
                    "occupation": major_str[:100],
                    "positions": 1,
                    "headcount": 0,
                    "statistic_scope": "%s %s 岗位明细（专业类+具体专业，官方公告口径）" % (company, title),
                    "summary": "%s：%s（专业%s，学历%s）" % (company, pos, major_str[:40], edu),
                    "publish_date": "2025-02-18", "status": "ok",
                    "data_quality": "ok", "data_year": YEAR,
                }
                rows.append(row)
                got += 1
                if got >= limit:
                    break
            if got >= limit:
                break
        if rows:
            res = ingest(conn, "recruitment_demand", rows, SOURCE)
            got = res["inserted"]
        upsert_source_health(conn, SOURCE, "ok", "央企岗位明细 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
