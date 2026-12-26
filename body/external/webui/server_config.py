"""服务端运行时参数（根目录 config.yml）：保存即热生效，无需重启进程。

与 api.yml 分工：api.yml 管「连哪里」（数据源地址 / 认证密钥 / 模型名），
本模块管「怎么跑」（轮询间隔 / 重试 / 缓存 TTL / 预算上限）。

热加载：按 mtime 缓存解析结果，进程每轮循环调 get() 时自动检查文件是否变更，
变更即重新解析。os.stat 开销微秒级，可在热路径上调用。

SCHEMA 是设置页的唯一来源：定义每个参数的分组 / 标签 / 单位 / 范围 / 默认值，
既用于渲染 /settings 表单，也用于写回时校验与白名单过滤（防任意键注入）。
"""
import os
import re
import yaml

CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "config.yml")

# (分组, 路径, 标签, 单位, 说明, 默认值, 下限, 上限)
SCHEMA = [
    ("告警", "alerts.dedup_window_sec", "告警去重窗口", "秒",
     "同来源同消息在此窗口内只报一次，防止守护进程按轮重复上报刷屏", 600, 60, 86400),
    ("告警", "alerts.stale_sec", "陈旧判定阈值", "秒",
     "数据源失败记录超过该时长视为陈旧，看板淡化显示且不计入异常数", 86400, 3600, 604800),
    ("告警", "alerts.toast_ttl_sec", "通知自动消失", "秒",
     "WebUI 通知弹出后自动隐藏（topbar 计数保留，点确认才真正清除）", 10, 3, 300),
    ("告警", "alerts.alert_poll_ms", "通知轮询间隔", "毫秒",
     "前端轮询 /api/alerts 的间隔，越小越及时、请求越密", 4000, 1000, 60000),
    ("告警", "alerts.sources_poll_ms", "健康看板轮询", "毫秒",
     "数据源健康页 /sources 的局部刷新间隔", 5000, 2000, 60000),
    ("守护进程", "news_engine.interval_sec", "新闻采集间隔", "秒",
     "news_engine 轮询所有新闻源的周期", 300, 30, 86400),
    ("守护进程", "news_engine.feed_max", "单源采集上限", "条",
     "单个新闻源每轮最多采集的条数", 40, 5, 200),
    ("请求节奏", "detail_fetcher.call_gap_sec", "详情抓取间隔", "秒",
     "详情页历史走势懒抓取时相邻请求的停顿，防触发数据源限流", 0.15, 0, 10),
    ("守护进程", "stock_engine.interval_sec", "行情采集间隔", "秒",
     "stock_engine 采集实时行情与日K 的周期", 300, 30, 86400),
    ("守护进程", "stock_engine.hk_keep", "港股日K 保留", "根",
     "腾讯 ifzq 港股日K 每次拉取的根数", 500, 50, 3000),
    ("守护进程", "fund_engine.interval_sec", "基金采集间隔", "秒",
     "fund_engine 采集 ETF 实时价与场外净值的周期", 300, 30, 86400),
    ("LLM 分析", "analyzer.interval_sec", "分析轮询间隔", "秒",
     "analyzer 扫描待分析新闻的周期", 120, 20, 86400),
    ("LLM 分析", "analyzer.max_items_per_cycle", "每轮分析预算", "条",
     "每轮最多交给 LLM 的新闻条数，控制调用量与耗时", 10, 1, 100),
    ("LLM 分析", "analyzer.call_gap_sec", "调用间隔", "秒",
     "相邻 LLM 调用之间的停顿，避免触发上游限流", 1.5, 0, 60),
    ("LLM 分析", "analyzer.max_retry", "重试上限", "次",
     "单条新闻连续失败多少次后放弃，防坏新闻吃光每轮预算", 3, 1, 20),
    ("LLM 分析", "analyzer.max_threads", "并发解析线程", "线程",
     "LLM 任务并发解析数；0=关闭 LLM 解析（新闻仅入库不分析）；应≤API限流，过大反而触发 429", 3, 0, 32),
    ("LLM 分析", "analyzer.max_tokens_per_item", "单条输出上限", "token",
     "单条新闻 LLM 分析的最大输出 token（推理模型需大额度）", 6144, 512, 32768),
    ("LLM 分析", "analyzer.retry_backoff", "429重试退避", "秒",
     "429/5xx 首次重试等待秒数（指数退避 ×2^n），初始值可改", 1.0, 0, 60),
    ("LLM 分析", "analyzer.retention_days", "新闻保留", "天",
     "原始新闻超过该天数后清理（分析结果永久保留）", 7, 1, 365),
    ("缓存 TTL", "cache.commodity_ttl_sec", "大宗商品", "秒",
     "过期立即返回旧值并后台刷新，页面永不阻塞网络", 180, 10, 3600),
    ("缓存 TTL", "cache.liquidity_ttl_sec", "全球流动性", "秒",
     "DXY / 美债 / BTC / 黄金的缓存时长", 180, 10, 3600),
    ("缓存 TTL", "cache.slow_ttl_sec", "宏观·地缘慢源", "秒",
     "宏观与地缘页慢数据源的缓存时长", 600, 30, 7200),
    ("缓存 TTL", "cache.relationship_ttl_sec", "关系矩阵", "秒",
     "跨资产关系与传导矩阵的缓存时长", 300, 30, 3600),
    ("缓存 TTL", "cache.watched_quote_ttl_sec", "监控标行情", "秒",
     "监控列表内标的实时行情的缓存时长", 60, 10, 1800),
    ("缓存 TTL", "cache.corr_ttl_sec", "黄金-纳指相关性", "秒",
     "30 日相关性缓存时长（yfinance 被墙时 fail-closed）", 300, 30, 3600),
]

DEFAULTS = {p[1]: p[5] for p in SCHEMA}
_CACHE = {"mtime": -1.0, "data": {}}


def _read():
    """返回解析后的配置字典；文件缺失或解析失败返回 {}（get 用默认值兜底）。"""
    try:
        mt = os.path.getmtime(CONFIG_PATH)
    except OSError:
        return {}
    if mt == _CACHE["mtime"]:
        return _CACHE["data"]
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        return _CACHE["data"] or {}
    _CACHE["mtime"] = mt
    _CACHE["data"] = data if isinstance(data, dict) else {}
    return _CACHE["data"]


def get(path, default=None):
    """点路径取值：get('alerts.dedup_window_sec', 600)。

    未配置或段不存在时返回 default；default 为 None 时回退 SCHEMA 默认值。
    """
    cur = _read()
    for seg in str(path).split("."):
        if not isinstance(cur, dict) or seg not in cur:
            cur = None
            break
        cur = cur[seg]
    if cur is None:
        return DEFAULTS.get(path, default)
    return cur


def all_values():
    """返回 {路径: 当前生效值}（config.yml 覆盖 + SCHEMA 默认值）。"""
    return {p: get(p) for p in DEFAULTS}


def _fmt(value):
    """把 Python 值格式化为 YAML 标量文本。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    text = str(value)
    return '"%s"' % text.replace('"', "'")


def set_value(path, value):
    """按两段路径写回单个参数，保留文件其余内容与注释。返回新值。"""
    parts = str(path).split(".")
    if len(parts) != 2:
        raise ValueError("配置路径需为两段（分组.参数）：%s" % path)
    parent, leaf = parts
    if path not in DEFAULTS:
        raise KeyError("未知参数：%s" % path)
    with open(CONFIG_PATH, encoding="utf-8") as f:
        lines = f.readlines()
    row_pat = re.compile(r"^(\s+)%s\s*:(.*)$" % re.escape(leaf))
    out, in_block, done = [], False, False
    for line in lines:
        body = line.rstrip("\n")
        if not body.startswith((" ", "\t")) and body.endswith(":") and not body.startswith("#"):
            in_block = body[:-1].strip() == parent
        elif in_block and not done:
            m = row_pat.match(body)
            if m:
                tail = m.group(2)
                cm = re.search(r"\s+#.*$", tail)
                comment = cm.group(0) if cm else ""
                out.append("%s%s: %s%s\n" % (m.group(1), leaf, _fmt(value), comment))
                done = True
                continue
        out.append(line)
    if not done:
        raise KeyError("config.yml 缺少该参数：%s" % path)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.writelines(out)
    _CACHE["mtime"] = -1.0          # 强制下次 _read 重新解析
    _CACHE["data"] = {}
    return value


def reload():
    """强制重新读取（写回后调用）。"""
    _CACHE["mtime"] = -1.0
    _CACHE["data"] = {}
    return _read()