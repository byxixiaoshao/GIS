"""livelihood/ — 民生域数据模块（中国民生：失业率/CPI/收入/社零/食品价格）。

与宏观同构：复用 macro_series 表（macro.db）；ingest_stats（统计局失业率+CPI+收入）/
ingest_agri（农业农村部食品价格）/ingest_mofcom（商务部社零）/query（民生查询）；
ingest_livelihood（24h 节流，仿 macro_data.ingest_macro_heavy）。
macro_data 原函数保留（兼容），本域叠加（回退安全）。
"""
from .db import get_conn, _upsert_series, _http_get, _month_to_date, _sh_row
from .ingest_stats import ingest_stats, ingest_cn_unemployment, ingest_cn_cpi, ingest_cn_income
from .ingest_agri import ingest_agri, ingest_food_price
from .ingest_mofcom import ingest_mofcom, ingest_retail_sales
from .ingest_food import ingest_food, FOOD_PRICE_TABLE
from .ingest_cngrain import (ingest_cngrain_agri, fetch_cngrain_agri,
                    AGRI_SERIES)
from .ingest_osm_poi import (ingest_osm_poi, ingest_poi_density, POI_CITIES,
                    geocode_city, query_poi_density)
from .ingest_demo import ingest_demographic, fetch_demographic_data, DEMO_SERIES
from .ingest import ingest_livelihood, HEAVY_INTERVAL_H
from .query import (LIVELIHOOD_IDS, get_livelihood_snapshot,
                    get_livelihood_series, get_livelihood_summary,
                    get_food_price, get_agri_price, get_poi_density,
                    get_demographic, DEMO_IDS)

__all__ = [
    "get_conn", "_upsert_series", "_http_get", "_month_to_date", "_sh_row",
    "ingest_stats", "ingest_cn_unemployment", "ingest_cn_cpi", "ingest_cn_income",
    "ingest_agri", "ingest_food_price",
    "ingest_mofcom", "ingest_retail_sales",
    "ingest_food", "FOOD_PRICE_TABLE",
    "ingest_cngrain_agri", "fetch_cngrain_agri", "AGRI_SERIES",
    "ingest_osm_poi", "ingest_poi_density", "POI_CITIES",
    "geocode_city", "query_poi_density",
    "ingest_demographic", "fetch_demographic_data", "DEMO_SERIES",
    "ingest_livelihood", "HEAVY_INTERVAL_H",
    "LIVELIHOOD_IDS", "get_livelihood_snapshot",
    "get_livelihood_series", "get_livelihood_summary", "get_food_price",
    "get_agri_price", "get_poi_density", "get_demographic", "DEMO_IDS",
]
