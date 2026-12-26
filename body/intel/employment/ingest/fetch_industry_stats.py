"""关键行业运行数值（industry_trends 数值，统计局官方口径）。

统计局规模以上工业增加值月度发布（分行业增速，官方口径）→ industry_trends
（value 数值 + trend 增长/下降），替代标题级/degraded。
确定性提取，非 LLM，不估算。
"""
import re

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "industry-stats"
# 统计局规模以上工业增加值月度发布（2026-11）
URL = "https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966083.html"
PERIOD = "2026年11月"

# 关注行业（industry_trends.industry → 统计局行业名）
INDUSTRIES = [
    ("电子信息", "计算机、通信和其他电子设备制造业"),
    ("汽车", "汽车制造业"),
    ("电气机械", "电气机械和器材制造业"),
    ("铁路船舶航空航天", "铁路、船舶、航空航天和其他运输设备制造业"),
    ("电力", "电力、热力生产和供应业"),
    ("通用设备", "通用设备制造业"),
    ("专用设备", "专用设备制造业"),
    ("化学原料", "化学原料和化学制品制造业"),
    ("有色金属", "有色金属冶炼和压延加工业"),
    ("黑色金属", "黑色金属冶炼和压延加工业"),
]


def fetch(conn, limit=60):
    """抓取统计局规模以上工业增加值，入库 industry_trends；健康登记；返回条数。"""
    got = 0
    try:
        r = get(URL, timeout=18, retries=1)
        if not r:
            upsert_source_health(conn, SOURCE, "degraded", "统计局页不可达")
            return 0
        h = re.sub(r"<[^>]+>", "", text_of(r))
        for ind, stat_ind in INDUSTRIES:
            m = re.search(re.escape(stat_ind) + r"[^。]{0,16}?(增长|下降)[^。]{0,12}?([\d.]+)%", h)
            if not m:
                continue
            direction, val = m.group(1), float(m.group(2))
            value = val if direction == "增长" else -val
            row = {"source_url": URL, "as_of": now_iso(), "industry": ind,
                   "metric": "规模以上工业增加值同比增速",
                   "period": PERIOD, "value": value,
                   "unit": "%",
                   "value_text": "%s%s%%" % ("增长" if value >= 0 else "下降", abs(value)),
                   "statistic_scope": "全国规模以上工业 %s（分行业，官方口径）" % PERIOD,
                   "summary": "%s 增加值同比%s%s%%（%s）" % (
                       ind, "增长" if value >= 0 else "下降", abs(value), PERIOD),
                   "publish_date": "2026-12-15", "status": "ok",
                   "data_quality": "ok", "data_year": "2026"}
            res = ingest(conn, "industry_trends", [row], SOURCE)
            got += res["inserted"]
        upsert_source_health(conn, SOURCE, "ok", "行业数值 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
