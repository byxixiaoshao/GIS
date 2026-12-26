"""黄金域（S3）· Schema/表访问（gold_minute.db）。

从 monitor/market_data.py 迁入 _gold_minute_conn（gold_minute 分时表）。
engine.py 复用；外部如需直连分时库可 import 本模块。

对外：_gold_minute_conn() -> sqlite3.Connection（建表 gold_minute(ts TEXT PK, price REAL)）
"""
from body.intel.gold.engine import _gold_minute_conn

__all__ = ["_gold_minute_conn"]
