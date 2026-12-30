#!/usr/bin/env python3
# loaders.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
import datetime
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
import feedparser
from curl_cffi import requests as creq
log = logging.getLogger("core_engine")
from .config import log
from .config import ROOT


_TOOLS_API_CACHE = {"mod": None, "tried": False}

_MACRO_DATA_CACHE = {"mod": None, "tried": False}

_AGRI_DATA_CACHE = {"mod": None, "tried": False}

_MACRO_CAL_LAST = {"ts": 0.0}

def _load_tools_api():
    """惰性加载 tools_api（现为包 tools_api/，旧单文件 tools_api.py 回退兼容）；失败返回 None。"""
    if _TOOLS_API_CACHE["mod"] is not None:
        return _TOOLS_API_CACHE["mod"]
    if _TOOLS_API_CACHE["tried"]:
        return None
    _TOOLS_API_CACHE["tried"] = True
    try:
        import sys as _sys
        _mon = os.path.join(ROOT, "body")
        if _mon not in _sys.path:
            _sys.path.insert(0, _mon)  # tools_api 内部 plain import（activity/monte_carlo）
        _pkg = os.path.join(ROOT, "body", "core", "data_engine", "tools_api", "__init__.py")
        if os.path.exists(_pkg):
            # S7 超大文件拆分：tools_api 已是包（tools_api/ 目录），直接导入
            import body.core.data_engine.tools_api as _mod
            _TOOLS_API_CACHE["mod"] = _mod
            return _mod
        import importlib.util as _ilu
        _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
        if not os.path.exists(_tp):
            log.warning("tools_api.py 不存在: %s", _tp)
            return None
        _spec = _ilu.spec_from_file_location("_tools_api_comm", _tp)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _TOOLS_API_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("tools_api 加载失败: %s", e)
        return None

def _load_macro_data():
    """惰性加载 macro_data（现为包 macro_data/，旧单文件 macro_data.py 回退兼容）；失败返回 None。"""
    if _MACRO_DATA_CACHE["mod"] is not None:
        return _MACRO_DATA_CACHE["mod"]
    if _MACRO_DATA_CACHE["tried"]:
        return None
    _MACRO_DATA_CACHE["tried"] = True
    try:
        import sys as _sys
        _mon = os.path.join(ROOT, "body")
        if _mon not in _sys.path:
            _sys.path.insert(0, _mon)
        _pkg = os.path.join(ROOT, "body", "core", "data_engine", "macro_data", "__init__.py")
        if os.path.exists(_pkg):
            # S7 超大文件拆分：macro_data 已是包（macro_data/ 目录），直接导入
            import body.core.data_engine.macro_data as _mod
            _MACRO_DATA_CACHE["mod"] = _mod
            return _mod
        import importlib.util as _ilu
        _mp = os.path.join(ROOT, "body", "core", "data_engine", "macro_data.py")
        if not os.path.exists(_mp):
            log.warning("macro_data.py 不存在: %s", _mp)
            return None
        _spec = _ilu.spec_from_file_location("_macro_data_comm", _mp)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _MACRO_DATA_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("macro_data 加载失败: %s", e)
        return None

def _load_agri_data():
    """惰性加载 monitor/agriculture_data.py；失败返回 None。"""
    if _AGRI_DATA_CACHE["mod"] is not None:
        return _AGRI_DATA_CACHE["mod"]
    if _AGRI_DATA_CACHE["tried"]:
        return None
    _AGRI_DATA_CACHE["tried"] = True
    try:
        import importlib.util as _ilu
        import sys as _sys
        _ap = os.path.join(ROOT, "body", "core", "crawler", "agriculture_data.py")
        if not os.path.exists(_ap):
            log.warning("agriculture_data.py 不存在: %s", _ap)
            return None
        _mon = os.path.join(ROOT, "body")
        if _mon not in _sys.path:
            _sys.path.insert(0, _mon)
        _spec = _ilu.spec_from_file_location("_agri_data_comm", _ap)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        # 门面 agriculture_data.py 在模块级用 sys.modules[__name__] = _e 替换为域 engine
        # （S5 域拆分），_mod 仍是原门面桩（无 nass_releases 等属性）。
        # 重新读取 sys.modules 拿到替换后的域 engine（含全部采集函数）。
        _real = _sys.modules.get("_agri_data_comm")
        if _real is not None and _real is not _mod:
            _mod = _real
        _AGRI_DATA_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("agriculture_data 加载失败: %s", e)
        return None
