"""livelihood/db.py — 民生域数据库连接（复用 macro_series 表，与宏观同构）。

民生命数据落 data/macro.db 的 macro_series 表（series_id/date/value/name/unit/source），
与 macro_data 同表同约定；连接/upsert/HTTP 均委托 macro_data.db（行为零改动）。
"""
import os

# 复用 macro_data 的连接/upsert/http/时间工具（同表 macro_series，幂等 upsert）。
from body.core.data_engine.macro_data.db import (  # noqa: F401
    get_conn, _upsert_series, _http_get, _month_to_date, _sh_row,
    ROOT, DB_PATH, UA, HTTP_TIMEOUT, log,
)

# 民生域数据源健康键（source_health 登记用）
LIVELIHOOD_SOURCES = [
    "AK:cn_urban_unemployment",   # 失业率 4 口径
    "AK:cn_cpi",                  # CPI 同比
    "EM:RPT_ECONOMY_INCOME",      # 居民收入（东财）
    "AK:cn_retail",               # 社会消费品零售总额（社零）
    "AK:cn_food_basket",          # 菜篮子食品价格指数
    "STATS:cn_demographic",       # 人口域（统计局 2025 统计公报/1%抽样/解读/老龄公报）
]
