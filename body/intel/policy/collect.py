"""policy域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_policy_events。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

# 中国国家会议词（政治局/中央经济工作/两会/国常会/中央农村/全会等）——用于 meeting 打标
MEETING_KEYWORDS = ["政治局会议", "中央经济工作会议", "中央经济工作", "两会",
                    "国常会", "国务院常务会议", "中央农村工作会议", "中央农村工作",
                    "全会", "全国人大", "全国政协", "中央政治局", "国务院会议",
                    "中央金融工作会议", "中央财经委员会"]


def _is_meeting(title):
    """命中中国国家会议词（子串匹配，大小写不敏感）。"""
    t = (title or "").lower()
    return any(kw.lower() in t for kw in MEETING_KEYWORDS)

def _collect_policy_source(spec, max_per_source, terms, filter_official):
    """抓取单个政策源并做关键词过滤/地区打标，返回本源贡献条目（≤max_per_source）。

    官方源（rss/govcn/us_treasury）默认全收（央行/部委官网发布本身可信，不按新闻关键词
    过滤，避免漏掉「会见/金融稳定报告」等官方动态）；仅显式传 keywords 时按词过滤。
    单源 try-except，失败仅记日志不中断（返回空列表）。
    """
    import time as _t
    # 官方部委对连续请求限流（尤其 mof.gov.cn 同一批多 govcn 源连发会空列表），
    # 故每个源抓取前串行节流。ingest 是后台慢任务，额外开销可接受。
    _t.sleep(1.2)
    try:
        kind = spec["kind"]
        if kind == "rss":
            raw = ce._rss_items(spec["url"], max_per_source * 2)
            # _rss_items 的 source 取 feed.title（如 "FRB: Press Release - ..."），
            # 统一改回配置里的中文名，保证政策页来源筛选/展示口径一致
            for i in raw:
                i["source"] = spec["name"]
        elif kind == "govcn":
            raw = _govcn_items(spec["url"], spec["name"],
                               referer=spec.get("referer"),
                               limit=max_per_source * 2)
        elif kind == "sina724":
            raw = _sina724_items(max_per_source * 2)
        elif kind == "jin10":
            raw = _jin10_items(None, max_per_source * 2)
        elif kind == "us_treasury":
            raw = ce._us_treasury_items(max_per_source * 2)
        else:
            raw = []
        # 官方源（rss/govcn/us_treasury）默认全收：央行/部委/央行官网发布本身可信，
        # 不按新闻关键词过滤（会漏掉「会见/金融稳定报告」等官方动态）；
        # 仅去重 + 时间过滤。显式传 keywords 时官方源也按词过滤。
        # 非官方聚合源（sina724/jin10 已不在 policy）才按关键词。
        if kind in ("rss", "govcn", "us_treasury") and not filter_official:
            kept = raw
        else:
            kept = [i for i in raw if ce._hit(i["title"], terms)]
        for i in kept:
            # 先按内容自动打标，无命中再用源站 home 兑底（央行源 home 可信）
            r = detect_region(i["title"])
            i["region"] = r if r != "OT" else spec.get("home", "OT")
            # 中国国家会议打标（政治局/中央经济工作/两会/国常会等）
            if _is_meeting(i.get("title", "")):
                i["meeting"] = True
                i["policy_type"] = "会议"
        log.info("policy %s: 取 %d 命中 %d", spec["name"], len(raw), len(kept))
        _record_health(spec["name"], True)
        return kept[:max_per_source]
    except Exception as e:
        log.warning("policy %s 失败: %s", spec["name"], e)
        _record_health(spec["name"], False, e)
        return []


def _dedupe_policy_items(items, hours, cutoff):
    """跨源标题去重 + 按发布时间过滤到过去 N 小时，返回 recent + no_date。

    标题去空白/标点后归一比对（同一事件多源转载会以略不同标题重复出现，F6），保留首见源。
    无有效日期的条目保留并标注（不丢弃）。
    """
    def _norm_title(t):
        return re.sub(r"[\s\u3000、，。：:：,.\-—\"'「」()（）]+", "", (t or "").lower())
    seen, uniq = set(), []
    for it in items:
        key = _norm_title(it.get("title"))
        if not key or key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    # 按时间过滤到过去 N 小时（无有效日期的保留并标注）
    recent, no_date = [], []
    for it in uniq:
        dt = _parse_dt(it.get("published", ""))
        if dt is None:
            no_date.append(it)
        elif dt >= cutoff:
            recent.append(it)
    log.info("policy: 去重后 %d 条，近 %dh 内 %d 条，无日期保留 %d 条",
             len(uniq), hours, len(recent), len(no_date))
    return recent + no_date


def fetch_policy_events(keywords=None, hours=None, max_per_source=None):
    """客观抓取过去 N 小时的全球宏观政策事件，返回 [{title,url,source,published,region}]。

    覆盖官方政策源：海外央行/官方（Fed/ECB/BOJ/欧委会 Presscorner RSS）
    + 国内部委官网（央行新闻发布/公开市场操作/财政部政策发布，服务端渲染 HTML）。
    不含新闻聚合源（新浪/金十/CNBC 等），确保政策来自官方平台。
    region 不写死 US/CN：先按标题内容 detect_region 打标，无命中再用源站 home 兑底。
    每源 try-except，单个失败仅记日志不中断。
    keywords: 可选，覆盖默认政策关键词（列表或逗号分隔字符串）。
    """
    q = DEFAULT_QUERIES["policy"]
    hours = hours or q["hours"]
    max_per_source = max_per_source or q["max_per_source"]
    # 官方源默认全收（不按新闻关键词过滤）；仅当调用方显式传 keywords 时按词过滤
    filter_official = keywords is not None
    if keywords is None:
        terms = set(q["keywords_en"]) | set(q["keywords_cn"])
    elif isinstance(keywords, str):
        terms = {t.strip().lower() for t in keywords.split(",") if t.strip()}
    else:
        terms = {str(t).strip().lower() for t in keywords}

    cutoff = datetime.datetime.now() - datetime.timedelta(hours=hours)
    items = []
    for spec in POLICY_SOURCES:
        items.extend(_collect_policy_source(spec, max_per_source, terms, filter_official))
    return _dedupe_policy_items(items, hours, cutoff)



