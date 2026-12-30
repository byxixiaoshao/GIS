"""core_engine 包（原 core_engine.py 单文件拆分，S7 超大文件重构）。

兼容策略：
- 本包 re-export 全部公共符号 + 全部下划线符号（外部可能引用 _rss_items /
  _load_tools_api / _fx_conn 等），保证 `from body.core.data_engine import core_engine`
  后 `core_engine.fetch_news()` 等用法不变，以及
  `from body.core.data_engine.core_engine import fetch_news` 直接导入可用。

模块间互调（news 用 config._cfg_get / trade 用 config._rf / fx 用 config._record_health 等）
走直接模块导入（from .X import Y），不走本 __init__，避免循环导入。
"""

import os as _os
import sys as _sys

# 模块加载期 sys.path 副作用（原 core_engine.py 顶部，保持行为）
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))))
_MON = _os.path.join(_ROOT, "body")
if _MON not in _sys.path:
    _sys.path.insert(0, _MON)

from . import config as _config, news as _news, market as _market, loaders as _loaders, \
    domains as _domains, snapshot as _snapshot, ai_models as _ai_models, trade as _trade, fx as _fx

# 全量 re-export：把每个子模块的符号（公共 + 下划线，去掉 dunder）提升到包命名空间。
for _m in (_config, _news, _market, _loaders, _domains, _snapshot, _ai_models, _trade, _fx):
    for _n in dir(_m):
        if not _n.startswith("__"):
            globals()[_n] = getattr(_m, _n)

# 模块别名注册（原 core_engine.py L2291-2294，保持行为）：
# finance_macro 目录在 sys.path 时顶层 import 与包 import 会各建一份模块对象，
# 导致域模块与测试/调用方各持一份全局状态、monkeypatch 无法命中。
# 无论哪种名字先加载，都把两个名字指向同一模块对象，行为零改动。
_mod = _sys.modules[__name__]
_sys.modules.setdefault("core_engine", _mod)
_sys.modules.setdefault("finance_macro.core_engine", _mod)
