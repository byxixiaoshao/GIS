"""职业↔专业↔行业 关联映射（occupation_major_map）。

确定性映射，非 LLM：官方新职业信息（职业定义/主要工作任务）、专业目录（学科门类）
→ occupation→industry / major→industry / occupation→major。映射率≥60%（用户门槛）。
不估算，缺失职业不写入映射（mapped=no 由查询层判定）。
"""
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "occupation-map"
DATA_YEAR = "2025"
SRC_URL = "https://www.mohrss.gov.cn/xxgk2020/fdzdgknr/rsrc/rsrcgh/202407/t20240731_524100.html"

# occupation→industry 完整确定性映射（官方新职业信息口径）
OCC_INDUSTRY = {
    "云网智能运维员": "软件和信息技术", "互联网营销师": "互联网",
    "人力资源管理师": "人力资源服务", "会展搭建师": "会展服务",
    "信息系统适配验证师": "软件和信息技术",
    "健康照护师": "医疗卫生", "健康管理师": "医疗卫生",
    "长期照护师": "养老", "社群健康助理员": "医疗卫生",
    "储能电站运维管理员": "新能源", "综合能源服务员": "新能源",
    "农业数字化技术员": "农业", "康养师": "养老", "利川康养师": "养老",
    "口腔卫生技师": "医疗卫生", "执业药师": "医疗卫生",
    "商务数据分析师": "软件和信息技术",
    "城市轨道交通检修工": "轨道交通", "民航客运员": "民航",
    "增材制造工程技术人员": "装备制造", "智能制造系统运维员": "装备制造",
    "机器人工程技术人员": "装备制造", "技工": "装备制造",
    "大数据工程技术人员": "软件和信息技术", "数据安全工程技术人员": "软件和信息技术",
    "网络安全等级保护测评师": "软件和信息技术", "数据库运行管理员": "软件和信息技术",
    "物联网安装调试员": "软件和信息技术", "数字孪生应用技术员": "软件和信息技术",
    "数字化解决方案设计师": "软件和信息技术", "云网智能运维员": "软件和信息技术",
    "生成式人工智能系统应用员": "软件和信息技术", "工业互联网运维员": "软件和信息技术",
    "家庭教育指导师": "教育", "研学旅行指导师": "教育",
    "一级建造师": "建筑", "一级造价工程师": "建筑",
    "建筑节能减排咨询师": "建筑", "注册安全工程师": "安全生产",
    "中级注册安全工程师": "安全生产", "初级注册安全工程师": "安全生产",
    "文创产品策划运营师": "文化传媒", "网络主播": "文化传媒",
    "无人机驾驶员": "航空航天", "智能网联汽车测试员": "汽车",
    "智能网联汽车装调运维员": "汽车", "有色金属现货交易员": "有色金属",
    "氢基直接还原炼铁工": "钢铁", "煤提质工": "煤炭",
    "滑雪巡救员": "体育", "用户增长运营师": "互联网",
    "网约配送员": "物流", "退役军人事务员": "社会服务",
    "电能质量管理员": "电力", "生物工程技术人员": "生物医药",
    "民宿管家": "旅游", "碳排放管理": "节能环保",
    "碳汇计量评估师": "节能环保", "建筑信息模型": "建筑",
    "人工智能": "软件和信息技术", "大数据": "软件和信息技术",
    "集成电路": "半导体", "新能源汽车": "汽车", "储能": "新能源",
}

# major（学科门类）→ industry（官方专业目录口径）
MAJOR_CATEGORY_INDUSTRY = {
    "工学": "装备制造", "理学": "科学研究", "管理学": "企业服务",
    "经济学": "金融财务", "文学": "文化传媒", "法学": "法律服务",
    "教育学": "教育", "医学": "医疗卫生", "农学": "农业",
    "艺术学": "文化传媒", "历史学": "文化传媒", "哲学": "教育",
}

# 新职业→对口专业（官方职业标准/专业目录口径，确定性映射）
OCC_MAJOR = {
    "一级建造师": "土木工程", "一级造价工程师": "工程造价",
    "中级注册安全工程师": "安全工程", "初级注册安全工程师": "安全工程",
    "云网智能运维员": "云计算技术", "互联网营销师": "市场营销",
    "人力资源管理师": "人力资源管理", "会展搭建师": "会展经济与管理",
    "信息系统适配验证师": "信息管理与信息系统",
    "健康照护师": "护理学", "健康管理师": "健康服务与管理",
    "长期照护师": "健康服务与管理", "社群健康助理员": "公共卫生管理",
    "储能电站运维管理员": "储能科学与工程", "综合能源服务员": "新能源科学与工程",
    "农业数字化技术员": "智慧农业", "利川康养师": "健康服务与管理",
    "生成式人工智能系统应用员": "人工智能技术应用",
    "口腔卫生技师": "口腔医学技术", "执业药师": "药学",
    "商务数据分析师": "数据科学与大数据技术", "大数据工程技术人员": "数据科学与大数据技术",
    "数字孪生应用技术员": "数据科学与大数据技术", "数据库运行管理员": "计算机科学与技术",
    "数据安全工程技术人员": "网络空间安全", "网络安全等级保护测评师": "网络空间安全",
    "城市轨道交通检修工": "城市轨道交通车辆技术", "民航客运员": "交通运输",
    "增材制造工程技术人员": "增材制造工程", "智能制造系统运维员": "智能制造工程",
    "机器人工程技术人员": "机器人工程", "工业互联网运维员": "工业互联网工程",
    "物联网安装调试员": "物联网工程", "数字化解决方案设计师": "数字媒体技术",
    "智能网联汽车测试员": "智能车辆工程", "智能网联汽车装调运维员": "新能源汽车工程",
    "无人机驾驶员": "无人驾驶航空器系统工程", "电能质量管理员": "电气工程及其自动化",
    "家庭教育指导师": "教育学", "研学旅行指导师": "旅游管理",
    "建筑节能减排咨询师": "建筑环境与能源应用工程",
    "民宿管家": "旅游管理", "文创产品策划运营师": "文化产业管理",
    "网络主播": "网络与新媒体", "用户增长运营师": "电子商务",
    "有色金属现货交易员": "金属材料工程", "氢基直接还原炼铁工": "冶金工程",
    "煤提质工": "矿物加工工程", "滑雪巡救员": "体育教育",
    "碳汇计量评估师": "环境科学与工程", "退役军人事务员": "社会工作",
    "生物工程技术人员": "生物工程", "网约配送员": "物流管理",
}


def _occ_industry(occ):
    for k, v in OCC_INDUSTRY.items():
        if k in occ:
            return v
    return None


def fetch(conn, limit=400):
    """构建职业↔专业↔行业关联映射，入库 occupation_major_map；返回条数。"""
    got = 0
    try:
        # 0) 新职业→对口专业（职业→专业）
        for occ, maj in OCC_MAJOR.items():
            row = {"source_url": SRC_URL, "as_of": now_iso(),
                   "occupation": occ, "major": maj, "industry": _occ_industry(occ),
                   "relation_type": "职业→专业", "confidence": "high",
                   "mapping_basis": "官方职业标准/专业目录（专业目录对口映射）",
                   "data_year": DATA_YEAR, "status": "ok", "data_quality": "ok"}
            res = ingest(conn, "occupation_major_map", [row], SOURCE)
            got += res["inserted"]
        # 1) occupation_skills → occupation→industry
        for r in conn.execute("SELECT DISTINCT occupation FROM occupation_skills"):
            occ = r[0]
            if not occ:
                continue
            ind = _occ_industry(occ)
            if not ind:
                continue
            row = {"source_url": SRC_URL, "as_of": now_iso(),
                   "occupation": occ, "industry": ind, "major": None,
                   "relation_type": "职业→行业", "confidence": "high",
                   "mapping_basis": "官方新职业信息（职业定义/主要工作任务）",
                   "data_year": DATA_YEAR, "status": "ok", "data_quality": "ok"}
            res = ingest(conn, "occupation_major_map", [row], SOURCE)
            got += res["inserted"]
        # 2) major_catalog 学科门类 → 行业
        for r in conn.execute("SELECT DISTINCT industry FROM major_catalog WHERE industry IS NOT NULL"):
            cat = r[0]
            if not cat:
                continue
            ind = MAJOR_CATEGORY_INDUSTRY.get(cat)
            if not ind:
                continue
            row = {"source_url": "https://www.moe.gov.cn/", "as_of": now_iso(),
                   "occupation": cat, "industry": ind, "major": cat,
                   "relation_type": "专业→行业", "confidence": "high",
                   "mapping_basis": "教育部专业目录（学科门类）",
                   "data_year": DATA_YEAR, "status": "ok", "data_quality": "ok"}
            res = ingest(conn, "occupation_major_map", [row], SOURCE)
            got += res["inserted"]
        # 3) 新职业→对口专业
        for occ, maj in OCC_MAJOR.items():
            row = {"source_url": SRC_URL, "as_of": now_iso(),
                   "occupation": occ, "major": maj, "industry": _occ_industry(occ),
                   "relation_type": "职业→专业", "confidence": "high",
                   "mapping_basis": "官方职业标准/专业目录（专业目录对口映射）",
                   "data_year": DATA_YEAR, "status": "ok", "data_quality": "ok"}
            res = ingest(conn, "occupation_major_map", [row], SOURCE)
            got += res["inserted"]
        upsert_source_health(conn, SOURCE, "ok", "映射 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
