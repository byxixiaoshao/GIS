"""livelihood/ingest_agri.py — 农业农村部民生命数据（食品价格/菜篮子）。

源：ak.macro_china_vegetable_basket（菜篮子食品价格指数，日度）。fail-closed。
"""
import logging
from body.external.webui import source_health
from .db import _upsert_series, log


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


def ingest_food_price():
    """菜篮子食品价格指数（日度，akshare）。最新值 + 涨跌幅（同比口径近1年）；date 主键 upsert。"""
    try:
        import akshare as ak
    except Exception:
        return {"error": "akshare 未安装"}
    df = ak.macro_china_vegetable_basket()
    conn = _pkg().get_conn()
    try:
        pts = []
        for _, r in df.iterrows():
            d = r.get("日期")
            d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")[:10]
            v = r.get("最新值")
            if d and v is not None and v == v:
                pts.append(("CN_FOOD_BASKET", d, float(v), "菜篮子食品价格指数(农业农村部)", "点"))
            yoy = r.get("近1年涨跌幅")
            if d and yoy is not None and yoy == yoy:
                pts.append(("CN_FOOD_BASKET_YOY", d, float(yoy), "菜篮子食品价格近1年涨跌幅", "%"))
        n = _upsert_series(conn, pts, "AK:cn_food_basket")
        source_health.record("AK:cn_food_basket", True)
        return n
    except Exception as e:
        source_health.record("AK:cn_food_basket", False, str(e))
        raise


def ingest_agri():
    """农业农村部民生命数据入口（食品价格）。"""
    out = {}
    try:
        out["food_price"] = ingest_food_price()
    except Exception as e:
        out["food_price"] = "error: %s" % e
    return out
