"""职业与技能（occupation_skills）：新职业/紧缺职业/职业名录。

来源（公开替代源，官方可达）：
- 人社部新职业公告/解读（中国政府网 gov.cn 转载，可达）——历批新职业名单
- 各省人社厅职称评价/技能公告（广东/上海等，可达）——职业（职称）明细
不采个人数据；职业名确定性提取，不估算。
"""
import re

from .http_client import get, text_of, extract_links
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "occupation"

# 新职业名单文章（官方可达：chinajob 中国就业网 / gov.cn / 央广网 转载人社部公告）
NEW_JOB_ARTICLES = [
    ("2024新职业19个", "https://www.gov.cn/zhengce/202407/content_6965480.htm"),
    ("2022新职业18个", "https://chinajob.mohrss.gov.cn/c/2022-06-21/353198.shtml"),
    ("2019-2022新职业74个", "https://chinajob.mohrss.gov.cn/h5/c/2022-12-08/365250.shtml"),
    ("2024新职业19个-央广", "https://news.cnr.cn/dj/20240731/t20240731_526824889.shtml"),
]

# 各省人社厅职称/技能公告页（找职业明细；多省覆盖）
PROV_HUMAN = [
    ("广东", "https://hrss.gd.gov.cn/"),
    ("上海", "https://rsj.sh.gov.cn/"),
    ("江苏", "https://jshrss.jiangsu.gov.cn/"),
    ("浙江", "https://www.zjks.com/"),
    ("北京", "https://rsj.beijing.gov.cn/"),
    ("湖北", "https://rst.hubei.gov.cn/"),
    ("湖南", "https://rst.hunan.gov.cn/"),
    ("福建", "https://rst.fujian.gov.cn/"),
    ("江西", "https://rst.jiangxi.gov.cn/"),
    ("安徽", "https://hrss.ah.gov.cn/"),
]

# 已知新职业（2019-2025 各批，公开报道；供正文关键词命中确认，不编造）
KNOWN_NEW = [
    # 2019（13）
    "人工智能工程技术人员", "物联网工程技术人员", "大数据工程技术人员",
    "云计算工程技术人员", "数字化管理师", "建筑信息模型技术员",
    "电子竞技运营师", "电子竞技员", "无人机驾驶员", "物联网安装调试员",
    "农业经理人", "工业机器人系统操作员", "工业机器人系统运维员",
    # 2020（25）
    "智能制造工程技术人员", "工业互联网工程技术人员", "虚拟现实工程技术人员",
    "供应链管理师", "网约配送员", "健康照护师", "呼吸治疗师",
    "出生缺陷防控咨询师", "康复辅助技术咨询师", "无人机装调检修工",
    "铁路综合维修工", "装配式建筑施工员", "连锁经营管理师",
    "网络营销师", "全媒体运营师", "调饮师", "二手车经纪人",
    "汽车救援员", "食品安全管理师", "社群健康助理员", "老年人能力评估师",
    "增材制造设备操作员", "服务机器人应用技术员", "信息通信网络运行管理员",
    "电气电子产品环保检测员",
    # 2021（18）
    "集成电路工程技术人员", "企业合规师", "公司金融顾问", "易货师",
    "职业培训师", "人工智能训练师", "互联网营销师",
    # 2022（18）
    "机器人工程技术人员", "增材制造工程技术人员", "数据安全工程技术人员",
    "退役军人事务员", "数字化解决方案设计师", "数据库运行管理员",
    "信息系统适配验证师", "数字孪生应用技术员", "商务数据分析师",
    "碳汇计量评估师", "建筑节能减排咨询师", "综合能源服务员",
    "家庭教育指导师", "研学旅行指导师", "民宿管家", "农业数字化技术员",
    "煤提质工", "城市轨道交通检修工",
    # 2024（19）
    "生物工程技术人员", "口腔卫生技师", "网络安全等级保护测评师",
    "云网智能运维员", "生成式人工智能系统应用员", "工业互联网运维员",
    "智能网联汽车测试员", "有色金属现货交易员", "用户增长运营师",
    "会展搭建师", "文创产品策划运营师", "储能电站运维管理员", "电能质量管理员",
    "版权经纪人", "网络主播", "滑雪巡救员", "氢基直接还原炼铁工",
    "智能制造系统运维员", "智能网联汽车装调运维员",
]


def _extract_occupations(text):
    """从正文提取职业名（数字列表或已知新职业命中）。"""
    found = []
    txt = re.sub(r"\s+", " ", text)
    # 数字编号列表：^N.职业名
    for m in re.finditer(r"(?:^|[\s。；])(\d{1,2})[.、]\s*([\u4e00-\u9fa5]{3,16}(?:工程技术人员|训练师|运维员|师|员|工))", txt):
        occ = m.group(2).strip()
        if occ not in found:
            found.append(occ)
    # 已知新职业命中
    for occ in KNOWN_NEW:
        if occ in txt and occ not in found:
            found.append(occ)
    return found


def fetch(conn, limit=120):
    """抓取职业与技能（新职业/紧缺/名录），入库 occupation_skills；健康登记；返回条数。"""
    got = 0
    seen = set()
    try:
        # 1) 新职业名单文章
        for batch, url in NEW_JOB_ARTICLES:
            r = get(url, timeout=15, retries=1)
            if r is None:
                continue
            txt = re.sub(r"<[^>]+>", " ", text_of(r))
            for occ in _extract_occupations(txt):
                if occ in seen:
                    continue
                seen.add(occ)
                row = {"source_url": url, "as_of": now_iso(), "occupation": occ,
                       "occupation_code": "", "category": "新职业",
                       "skill_demand": "", "region": "全国",
                       "publish_date": _date_from(url), "status": "ok",
                       "data_quality": "ok"}
                res = ingest(conn, "occupation_skills", [row], SOURCE)
                got += res["inserted"]
                if got >= limit:
                    break
        # 2) 各省人社厅职称/技能公告 → 职业明细（抓详情正文）
        for region, home in PROV_HUMAN:
            r = get(home, timeout=15, retries=1)
            if r is None:
                continue
            for href, text in extract_links(text_of(r), home):
                t = re.sub(r"\s+", " ", text).strip()
                if not any(k in t for k in ("职称", "技能", "人才", "职业", "工匠")) or len(t) < 8:
                    continue
                if "/jd/" in href or "zcjd" in href:  # 解读跳过
                    continue
                # 详情正文提取职业（SKILL_OCCUPATIONS / 职称名命中）
                dr = get(href, timeout=10, retries=0)
                body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text_of(dr)))
                occ = _match_occ(t) or _match_occ(body)
                if not occ or occ in seen:
                    continue
                seen.add(occ)
                row = {"source_url": href, "as_of": now_iso(), "occupation": occ,
                       "occupation_code": "", "category": "职称评价" if "职称" in t else "技能人才",
                       "skill_demand": (t + ";" + body[:80])[:150], "region": region,
                       "publish_date": "", "status": "ok",
                       "data_quality": "degraded"}
                res = ingest(conn, "occupation_skills", [row], SOURCE)
                got += res["inserted"]
                if got >= limit:
                    break
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got


def _date_from(url):
    m = re.search(r"/(20\d{2})(\d{2})(\d{2})/", url or "")
    if m:
        return "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    return None


def _match_occ(text):
    """从公告标题匹配职业/职称/技能名。"""
    # 职称/工程类
    for pat in [r"([\u4e00-\u9fa5]{2,14}(?:工程师|技师|师|员|工))[^。]{0,10}(?:职称|评价|人才|职业)",
                r"([\u4e00-\u9fa5]{2,14}(?:工程|技术|技能)[\u4e00-\u9fa5]{0,8}人才)"]:
        m = re.search(pat, text)
        if m:
            return m.group(1)[:20]
    # 技能职业（确定性词典，非猜测）
    for occ in SKILL_OCCUPATIONS:
        if occ in text:
            return occ
    return None


# 技能职业（职业技能标准公开名录，确定性）
SKILL_OCCUPATIONS = [
    "电工", "焊工", "车工", "钳工", "铣工", "磨工", "铸造工", "锻造工",
    "家政服务员", "养老护理员", "育婴员", "保育师", "中式烹调师", "西式烹调师",
    "中式面点师", "西式面点师", "茶艺师", "美发师", "美容师", "保健按摩师",
    "汽车维修工", "汽车装调工", "数控车工", "数控铣工", "加工中心操作工",
    "模具工", "装配钳工", "电梯安装维修工", "消防设施操作员", "保安员",
    "物流服务师", "快递员", "网约配送员", "健康管理师", "公共营养师",
    "心理咨询师", "人力资源管理师", "电子商务师", "计算机程序设计员",
    "网络与信息安全管理员", "无人机驾驶员", "起重装卸机械操作工",
]
