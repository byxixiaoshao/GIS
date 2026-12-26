"""工信部（miit.gov.cn）：产业政策采集。

站点 403/JS 反爬（普通请求被拦截）。记录 blocked（fail-closed，不编造），
后续如可解析再补。产业政策以发改委/统计局为主源。
"""
from .http_client import get, text_of
from .ingest_common import upsert_source_health

SOURCE = "miit"


def fetch(conn):
    """抓取工信部数据，入库对应表；健康登记；返回条数。"""
    r = get("https://www.miit.gov.cn/zwgk/zcwj/index.html", timeout=20, retries=1)
    if r is None:
        upsert_source_health(conn, SOURCE, "blocked", "页面不可达")
        return 0
    html = text_of(r)
    if len(html) < 3000:
        upsert_source_health(conn, SOURCE, "blocked", "JS 反爬（403/challenge）")
    else:
        upsert_source_health(conn, SOURCE, "degraded", "可访问但列表未解析（MVP 未实现）")
    return 0
