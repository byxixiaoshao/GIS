"""区域产业（regional_industry）：各省统计局经济运行数据（重点省份）。

来源：各省统计局（tjj.*.gov.cn，可达）。经济运行详情 → 地区生产总值/规上工业增加值/
三次产业（确定性数值）。region + industry + metric + value；缺失标 degraded。
"""
import re

from .http_client import get, text_of, extract_links
from .ingest_common import ingest, upsert_source_health, now_iso, valid_date

SOURCE = "regional"
PROVS = [
    ("广东", "https://stats.gd.gov.cn/"), ("上海", "https://tjj.sh.gov.cn/"),
    ("江苏", "https://tj.jiangsu.gov.cn/"), ("浙江", "https://tjj.zj.gov.cn/"),
    ("山东", "http://tjj.shandong.gov.cn/"), ("湖北", "https://tjj.hubei.gov.cn/"),
    ("湖南", "https://tjj.hunan.gov.cn/"), ("福建", "https://tjj.fujian.gov.cn/"),
    ("安徽", "https://tjj.ah.gov.cn/"), ("江西", "https://tjj.jiangxi.gov.cn/"),
    ("北京", "https://tjj.beijing.gov.cn/"), ("四川", "https://tjj.sc.gov.cn/"),
    ("河南", "https://tjj.henan.gov.cn/"), ("河北", "https://tjj.hebei.gov.cn/"),
    ("天津", "https://stats.tj.gov.cn/"), ("重庆", "https://tjj.cq.gov.cn/"),
    ("陕西", "https://tjj.shaanxi.gov.cn/"), ("山西", "https://tjj.shanxi.gov.cn/"),
    ("广西", "https://tjj.gxzf.gov.cn/"), ("云南", "https://stats.yn.gov.cn/"),
]

# 指标模式：regex → (industry, metric, unit)
METRICS = [
    (r"地区生产总值[^0-9]{0,10}([\d.]+)\s*万亿元", "地区生产总值", "GDP", "万亿元"),
    (r"地区生产总值[^0-9]{0,10}([\d.]+)\s*亿元", "地区生产总值", "GDP", "亿元"),
    (r"规模以上工业增加值[^0-9]{0,6}(?:同比增长|增长|下降)?\s*([\d.]+)%", "工业", "规上工业增加值增速", "%"),
    (r"第一产业[^0-9]{0,10}([\d.]+)%", "第一产业", "增加值增速", "%"),
    (r"第二产业[^0-9]{0,10}([\d.]+)%", "第二产业", "增加值增速", "%"),
    (r"第三产业[^0-9]{0,10}([\d.]+)%", "第三产业", "增加值增速", "%"),
]


def _extract_metrics(text):
    """从文本提取区域指标（三次产业等）。"""
    txt = re.sub(r"\s+", " ", text)
    out = []
    for pat, ind, metric, unit in METRICS:
        for m in re.findall(pat, txt):
            try:
                out.append((ind, metric, float(m), unit))
            except Exception:
                pass
            break  # 每指标取 1 个
    return out


def fetch(conn, per_prov=3):
    """抓取省统计局经济运行数据，入库 regional_industry；健康登记；返回条数。"""
    got = 0
    try:
        for region, home in PROVS:
            r = get(home, timeout=15, retries=1)
            if r is None:
                continue
            n = 0
            for href, text in extract_links(text_of(r), home):
                title = re.sub(r"\s+", " ", text).strip()
                if "经济运行" not in title and "经济" not in title:
                    continue
                if len(title) < 10:
                    continue
                dr = get(href, timeout=12, retries=0)
                if dr is None:
                    continue
                body = re.sub(r"<[^>]+>", " ", text_of(dr))
                for ind, metric, val, unit in _extract_metrics(body):
                    row = {"source_url": href, "as_of": now_iso(), "region": region,
                           "industry": ind, "metric": metric, "unit": unit,
                           "value": val, "period": title[:16],
                           "statistic_scope": "%s统计局口径" % region,
                           "summary": title[:120], "publish_date": valid_date(title) or "",
                           "status": "ok", "data_quality": "ok"}
                    res = ingest(conn, "regional_industry", [row], SOURCE)
                    got += res["inserted"]
                    n += res["inserted"]
                if n >= per_prov:
                    break
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
