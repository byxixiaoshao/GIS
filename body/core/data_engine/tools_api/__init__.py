"""tools_api 包（原 tools_api.py 单文件拆分，S7 超大文件重构）。

兼容策略：
- 本包 re-export 全部公共符号 + 全部下划线符号（外部可能引用 _COMMODITY_SINA /
  _sina_us_quote / _store_commodities 等），保证 `from body.core.data_engine import
  tools_api` 后 `tools_api.get_global_markets()` 等用法不变，以及
  `from body.core.data_engine.tools_api import get_conn` 直接导入可用。

模块间互调（markets 用 commodities._sina_request / quant 用 markets._yf_batch 等）
走直接模块导入（from .X import Y），不走本 __init__，避免循环导入。
"""

import os as _os
import sys as _sys

# 模块加载期 sys.path 副作用（原 tools_api.py L32-48，保持行为）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
_MON = _os.path.join(_ROOT, "body")
_FINANCE_MACRO_DIR = _os.path.join(_ROOT, "finance_macro")
if _MON not in _sys.path:
    _sys.path.insert(0, _MON)
if _FINANCE_MACRO_DIR not in _sys.path:
    _sys.path.insert(0, _FINANCE_MACRO_DIR)

from . import text as _text, db as _db, ingest as _ingest, news_query as _news_query, \
    commodities as _commodities, markets as _markets, liquidity as _liquidity, macro as _macro, \
    quant as _quant, consensus as _consensus, fedwatch as _fedwatch, cycle as _cycle, account as _account

# 全量 re-export：把每个子模块的符号（公共 + 下划线，去掉 dunder）提升到包命名空间。
# 用 dir() 而非 `from .X import *`，避免 `*` 漏掉下划线符号（外部引用 _sina_us_quote 等）。
for _m in (_text, _db, _ingest, _news_query, _commodities, _markets, _liquidity,
           _macro, _quant, _consensus, _fedwatch, _cycle, _account):
    for _n in dir(_m):
        if not _n.startswith("__"):
            globals()[_n] = getattr(_m, _n)
