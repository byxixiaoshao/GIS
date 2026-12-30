"""livelihood/ingest_mofcom.py — 商务部民生命数据（社会消费品零售总额/社零）。

源：ak.macro_china_consumer_goods_retail（月度，当月 + 同比）。fail-closed。
"""
import logging
from body.external.webui import source_health
from .db import _upsert_series, _month_to_date, log


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


def ingest_retail_sales():
    """社会消费品零售总额（月度，akshare）。当月 + 同比增长；date 主键 upsert。"""
    try:
        import akshare as ak
    except Exception:
        return {"error": "akshare 未安装"}
    df = ak.macro_china_consumer_goods_retail()
    conn = _pkg().get_conn()
    try:
        pts = []
        for _, r in df.iterrows():
            d = _month_to_date(r.get("月份"))
            v = r.get("当月")
            if d and v is not None and v == v:
                pts.append(("CN_RETAIL", d, float(v), "社会消费品零售总额(当月)", "亿元"))
            yoy = r.get("同比增长")
            if d and yoy is not None and yoy == yoy:
                pts.append(("CN_RETAIL_YOY", d, float(yoy), "社会消费品零售总额同比", "%"))
        n = _upsert_series(conn, pts, "AK:cn_retail")
        source_health.record("AK:cn_retail", True)
        return n
    except Exception as e:
        source_health.record("AK:cn_retail", False, str(e))
        raise


def ingest_mofcom():
    """商务部民生命数据入口（社零）。"""
    out = {}
    try:
        out["retail"] = ingest_retail_sales()
    except Exception as e:
        out["retail"] = "error: %s" % e
    return out
