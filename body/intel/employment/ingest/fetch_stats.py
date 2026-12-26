"""统计局（stats.gov.cn）：就业/行业/经济指标发布采集。

来源：stats.gov.cn/sj/zxfb/（数据发布列表）。标题含指标口径（如
"规模以上工业增加值增长4.6%"），确定性提取 → industry_trends。
日期从 href（t20261215 → 2026-12-15）解析；缺失 → degraded。
"""
import re
import sys
from urllib.parse import urljoin

from . import db as dbm
from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso, valid_date

BASE = "https://www.stats.gov.cn/sj/zxfb/"
SOURCE = "stats"

# 标题指标模式：regex → (industry, metric, 单位)
METRIC_PATTERNS = [
    (r"规模以上工业增加值增长([\d.]+)%", ("规模以上工业", "增加值增速", "%")),
    (r"工业生产者出厂价格同比(上涨|下降|持平)([\d.]+)%", ("工业生产者", "PPI同比", "%")),
    (r"社会消费品零售总额增长([\d.]+)%", ("社会消费品", "零售总额增速", "%")),
    (r"规模以上工业增加值(?:累计)?同比(?:增长|下降)([\d.]+)%", ("规模以上工业", "增加值同比", "%")),
    (r"固定资产投资(?:增长|下降)([\d.]+)%", ("固定资产投资", "投资增速", "%")),
    (r"全国城镇调查失业率(?:为)?([\d.]+)%", ("就业", "城镇调查失业率", "%")),
    (r"服务业生产指数增长([\d.]+)%", ("服务业", "生产指数增速", "%")),
]

# 相关关键词（过滤非就业/产业条目）
KEYWORDS = ("就业", "失业", "工业", "服务业", "消费", "投资", "经济", "产业", "制造业",
            "高技术", "战略性新兴", "能源", "房地产", "进出口", "GDP")


def _extract_date(href):
    """从 href 提取 tYYYYMMDD → YYYY-MM-DD；无 → None。"""
    m = re.search(r"t(\d{8})", href or "")
    if m:
        d = m.group(1)
        return "%s-%s-%s" % (d[:4], d[4:6], d[6:8])
    return None


def _parse_title(title):
    """标题 → (industry, metric, value, unit, summary) 或 None。"""
    t = re.sub(r"\s+", " ", title or "").strip()
    for pat, (ind, metric, unit) in METRIC_PATTERNS:
        m = re.search(pat, t)
        if m:
            # 处理"上涨/下降/持平"符号
            if "PPI" in metric and len(m.groups()) >= 2:
                sign = {"上涨": "+", "下降": "-", "持平": ""}.get(m.group(1), "")
                val = float(m.group(2)) if m.group(2).replace(".", "").isdigit() else None
                if sign == "-":
                    val = -val if val is not None else None
                return (ind, metric, val, unit, t)
            val = float(m.group(1)) if m.group(1).replace(".", "").isdigit() else None
            return (ind, metric, val, unit, t)
    return None


def _relevant(title):
    """标题是否含相关关键词。"""
    return any(k in (title or "") for k in KEYWORDS)


def _fetch_econ_detail(conn, href, date, got_counter):
    """深入经济运行发布详情，提取就业指标（城镇调查失业率/31城失业率/周工时）→ industry_trends。"""
    from urllib.parse import urljoin
    url = urljoin(BASE, href)
    r = get(url, timeout=20, retries=1)
    if r is None:
        return got_counter
    html = text_of(r)
    txt = re.sub(r"<[^>]+>", " ", html)
    txt = re.sub(r"\\s+", " ", txt)
    # 失业率/工时指标（确定性提取，避免与列表口径混用）
    pats = [
        (r"全国城镇调查失业率为\s*([\d.]+)%", "全国城镇调查失业率", "%"),
        (r"城镇调查失业率为\s*([\d.]+)%", "全国城镇调查失业率", "%"),
        (r"31个大城市城镇调查失业率(?:为|是)\s*([\d.]+)%", "31个大城市失业率", "%"),
        (r"就业人员周平均工作时间(?:为|是)\s*([\d.]+)\s*小时", "周平均工作时间", "小时"),
    ]
    seen = set()
    for pat, metric, unit in pats:
        for m in re.findall(pat, txt):
            key = (metric, m)
            if key in seen:
                continue
            seen.add(key)
            row = {"source_url": url, "publish_date": date, "as_of": now_iso(),
                   "industry": "就业", "metric": metric, "unit": unit,
                   "value": float(m), "period": "", "statistic_scope": "全国（统计局发布口径）",
                   "region": "全国", "summary": "城镇调查失业率（统计局经济运行发布）",
                   "data_quality": ("ok" if date else "degraded")}
            ingest(conn, "industry_trends", [row], SOURCE)
            got_counter += 1
    return got_counter


def _fetch_energy_detail(conn, href, date, got_counter):
    """深入能源生产发布详情，提取新能源指标（太阳能/风电/发电量）→ industry_trends。"""
    from urllib.parse import urljoin
    url = urljoin(BASE, href)
    r = get(url, timeout=20, retries=1)
    if r is None:
        return got_counter
    txt = re.sub(r"<[^>]+>", " ", text_of(r))
    txt = re.sub(r"\\s+", " ", txt)
    pats = [
        (r"太阳能发电增长\s*([\d.]+)%", "新能源", "太阳能发电增速", "%"),
        (r"风电增长\s*([\d.]+)%", "新能源", "风电增速", "%"),
        (r"发电量\s*([\d.]+)\s*亿千瓦时", "能源", "发电量", "亿千瓦时"),
    ]
    seen = set()
    for pat, ind, metric, unit in pats:
        for m in re.findall(pat, txt):
            key = (metric, m)
            if key in seen:
                continue
            seen.add(key)
            row = {"source_url": url, "publish_date": date, "as_of": now_iso(),
                   "industry": ind, "metric": metric, "unit": unit,
                   "value": float(m), "period": "", "statistic_scope": "全国（统计局发布口径）",
                   "region": "全国", "summary": "能源生产（统计局发布）",
                   "data_quality": ("ok" if date else "degraded")}
            ingest(conn, "industry_trends", [row], SOURCE)
            got_counter += 1
    return got_counter


def fetch(conn, pages=1):
    """采集统计局最新发布，入库 industry_trends。"""
    got = 0
    try:
        for pi in range(pages):
            url = BASE if pi == 0 else "%sindex_%d.html" % (BASE, pi)
            r = get(url, timeout=20, retries=1)
            if r is None:
                continue
            html = text_of(r)
            # 条目：<a href>标题</a>（日期在 href tYYYYMMDD）
            for m in re.finditer(r'href=["\']([^"\']+t\d{8}[^"\']*\.html)["\'][^>]*>\s*([^<]{8,90}?)\s*</a>', html):
                href, title = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
                if not _relevant(title):
                    continue
                date = _extract_date(href)
                # 能源生产 → 深入详情提取新能源指标
                if "能源生产" in title:
                    got = _fetch_energy_detail(conn, href, date, got)
                    continue
                # 经济运行发布 → 深入详情提取就业指标（不依赖列表指标匹配）
                if "经济运行" in title:
                    got = _fetch_econ_detail(conn, href, date, got)
                    continue
                parsed = _parse_title(title)
                if not parsed:
                    continue
                ind, metric, val, unit, summary = parsed
                row = {"source_url": urljoin(BASE, href), "publish_date": date, "as_of": now_iso(), "industry": ind,
                       "metric": metric, "unit": unit, "value": val, "period": title[:12],
                       "statistic_scope": "全国（统计局发布口径）", "region": "全国",
                       "summary": summary, "data_quality": ("ok" if date else "degraded")}
                ingest(conn, "industry_trends", [row], SOURCE)
                got += 1
                # 经济运行发布 → 深入详情提取就业指标（失业率/工时）
                if "经济运行" in title:
                    got = _fetch_econ_detail(conn, href, date, got)
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
