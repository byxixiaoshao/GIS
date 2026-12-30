"""macro_data 包（原 macro_data.py 单文件拆分，S7 超大文件重构）。

兼容策略（同 tools_api）：
- 本包 re-export 全部符号（公共 + 下划线），保证
  `from body.core.data_engine import macro_data` 后 `macro_data.get_macro_series()`
  等用法不变，以及 `from body.core.data_engine.macro_data import get_conn` 直接导入可用。
- 模块间互调走直接模块导入（from .X import Y），不走本 __init__，避免循环导入。
"""

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
_MON = _os.path.join(_ROOT, "body")
if _MON not in _sys.path:
    _sys.path.insert(0, _MON)

from . import db as _db, ingest_fred as _ingest_fred, ingest_cn as _ingest_cn, \
    ingest_other as _ingest_other, ingest_employment as _ingest_employment, \
    ingest_oecd as _ingest_oecd, ingest_macro as _ingest_macro, \
    ingest_cn_domestic as _ingest_cn_domestic, query as _query

# 全量 re-export（公共 + 下划线，去掉 dunder）
for _m in (_db, _ingest_fred, _ingest_cn, _ingest_other, _ingest_employment,
           _ingest_oecd, _ingest_macro, _ingest_cn_domestic, _query):
    for _n in dir(_m):
        if not _n.startswith("__"):
            globals()[_n] = getattr(_m, _n)
