"""livelihood/ingest_food.py — 食品批发价采集器（模块化叠加，不碰 ingest_stats/ingest_agri/ingest_mofcom）。

数据源设计（模块化）：
- 价格表（维护/定期更新）：黑芝麻/花生/红枣/木糖醇/麦芽糖醇/麦芽糖浆 + 大米/小麦——
  无标准接口的小众品（黑芝麻/木糖醇/麦芽糖浆）以价格表为基线；大宗品 best-effort 实时抓取。
- 大宗实时抓取（best-effort，fail-closed）：花生/红枣/大米/小麦 从 mysteel/农业农村部等
  （200 可达）尝试；抓不到回退价格表（不伪造、不影响主库）。
初始价（测试部 2026-12）：黑芝麻 20-26/花生 7.5-10/红枣 4.5-6/木糖醇 22-30/麦芽糖醇 11-18/麦芽糖浆 2.2-2.45 元/kg。
"""
import logging
from body.external.webui import source_health
from .db import _upsert_series, log


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


# 食品批发价价格表（维护/定期更新）：sid -> (中文名, 元/kg, 说明)
# 初始价来自测试部 2026-12 实地询价；大宗品（花生/红枣/大米/小麦）best-effort 实时抓取覆盖。
FOOD_PRICE_TABLE = {
    "CN_FOOD_BLACK_SESAME": ("黑芝麻", 23.0, "价格表基期 20-26 元/kg"),
    "CN_FOOD_PEANUT": ("花生", 8.75, "价格表基期 7.5-10 元/kg；大宗实时抓取覆盖"),
    "CN_FOOD_RED_DATE": ("红枣", 5.25, "价格表基期 4.5-6 元/kg；大宗实时抓取覆盖"),
    "CN_FOOD_XYLITOL": ("木糖醇", 26.0, "价格表基期 22-30 元/kg"),
    "CN_FOOD_MALTITOL": ("麦芽糖醇", 14.5, "价格表基期 11-18 元/kg"),
    "CN_FOOD_MALTOSE": ("麦芽糖浆", 2.325, "价格表基期 2.2-2.45 元/kg"),
    "CN_FOOD_RICE": ("大米", 4.5, "价格表基期（批发）；大宗实时抓取覆盖"),
    "CN_FOOD_WHEAT": ("小麦", 2.75, "价格表基期（批发）；大宗实时抓取覆盖"),
}

# 大宗品实时抓取尝试（best-effort，源不可达回退价格表）：sid -> 抓取函数名
BULK_FETCH_CANDIDATES = ["CN_FOOD_PEANUT", "CN_FOOD_RED_DATE", "CN_FOOD_RICE", "CN_FOOD_WHEAT"]


def _fetch_bulk_live():
    """大宗（花生/红枣/大米/小麦）实时批发价 best-effort 抓取。

    尝试 mysteel/农业农村部等 200 可达源（模块化，独立容错）；返回 {sid: (price, source)}。
    当前无稳定单品批发价端点（农产品指数非单品价），返回空 → 回退价格表（fail-closed）。
    """
    live = {}
    # TODO(模块化扩展)：接入 mysteel/农业农村部 单品批发价端点后在此覆盖；
    # 现无稳定单品端点，保持空（回退价格表），不伪造。
    return live


def _ingest_price_table(conn):
    """入库价格表（保底基线，始终可查）。返回入库点数。"""
    from body.utils import timeutil
    now = timeutil.now_local()
    pts = []
    for sid, (name, price, note) in FOOD_PRICE_TABLE.items():
        # 价格表无日期序列，用当前日 + 0 序列（快照口径，date 为入库日）
        pts.append((sid, now[:10], float(price), name, "元/kg"))
    return _upsert_series(conn, pts, "TABLE:food_price")


def ingest_food():
    """食品批发价入库（价格表保底 + 大宗 best-effort 实时覆盖）。fail-closed。"""
    conn = _pkg().get_conn()
    try:
        live = _fetch_bulk_live()
        n_table = _ingest_price_table(conn)
        n_live = 0
        for sid, (price, src) in live.items():
            if sid in FOOD_PRICE_TABLE:
                name = FOOD_PRICE_TABLE[sid][0]
                from body.utils import timeutil
                pts = [(sid, timeutil.now_local()[:10], float(price), name, "元/kg")]
                n_live += _upsert_series(conn, pts, src)
        source_health.record("TABLE:food_price", True)
        return {"price_table": n_table, "bulk_live": n_live}
    except Exception as e:
        source_health.record("TABLE:food_price", False, str(e))
        raise
