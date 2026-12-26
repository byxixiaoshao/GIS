"""农业域门面（原 agriculture_data.py，S5 农业域拆分）。

实现整体迁 monitor/domains/agriculture/engine.py；本模块保留为兼容门面，
import agriculture_data 即得 domains.agriculture.engine（模块替换，行为不变）。
"""
import sys
from body.intel.agriculture import engine as _e
sys.modules[__name__] = _e
