CATEGORIES = ("金融", "科技", "战争", "资源", "其他")

# 新闻/政策的地域标签（全球宏观监控网络用；ME=中东 MiddleEast）
REGIONS = ("CN", "US", "EU", "JP", "HK", "ME", "OT")


def detect_region(title, summary=""):
    """按标题/摘要内容推断地域标签，返回 REGIONS 之一（无命中归 OT）。

    单一事实源：复用 finance_macro.core_engine.detect_region（确定性关键词，
    含 US/CN/EU/JP/HK/ME/OT），保证新闻与政策打标口径一致、不写死中美。
    """
    try:
        import body.core.data_engine.core_engine as _ce
        return _ce.detect_region(title, summary)
    except Exception:
        return "OT"

# ---------------- 分类关键词（按优先级，越靠前越优先） ----------------
# 一条新闻可能命中多类，按命中数取最多；同分时按下面顺序取优先级高者。
CATEGORY_KEYWORDS = {
    "战争": ["战争", "军事", "导弹", "无人机", "俄乌", "乌克兰", "以色列", "哈马斯",
             "加沙", "北约", "军演", "冲突", "袭击", "武器", "地缘", "制裁", "停火",
             " Pentagon", "军队", "空袭", "核"],
    "科技": ["芯片", "半导体", "人工智能", " AI ", "AI(", "英伟达", "苹果", "微软",
             "谷歌", "科技", "软件", "算法", "机器人", "电动车", "电池", "数据中心",
             "台积电", "特斯拉", "Nvidia", "Apple", "Microsoft", "Google", "OpenAI",
             "chatgpt", "大模型", "算力", "云计算", "互联网", "5G", "光刻"],
    "资源": ["黄金", "原油", "石油", "天然气", "铜", "铁矿", "煤炭", "大宗", "商品",
             "OPEC", "能源", "现货", "期货", "金价", "油价", "白银", "锂", "稀土",
             "gold", "oil", "crude"],
    "金融": ["美联储", "央行", "利率", "通胀", "CPI", "GDP", "股市", "股指", "债券",
             "汇率", "美元", "银行", "基金", "货币", "降息", "加息", "财报", "营收",
             "并购", "IPO", "评级", "交易", "市场", "投资", "资本", "股", "指数",
             "Fed", " ECB ", "earnings", "revenue"],
}
CATEGORY_PRIORITY = ["战争", "科技", "资源", "金融"]


def classify_news(title, summary=""):
    """按关键词命中数给新闻分类；无命中归"其他"。返回 CATEGORIES 之一。"""
    text = ("%s %s" % (title or "", summary or "")).lower()
    scores = {}
    for cat, kws in CATEGORY_KEYWORDS.items():
        hit = sum(1 for k in kws if k.lower() in text)
        if hit:
            scores[cat] = hit
    if not scores:
        return "其他"
    max_hit = max(scores.values())
    for cat in CATEGORY_PRIORITY:
        if scores.get(cat) == max_hit:
            return cat
    return "其他"


# ================= 建表 =================
