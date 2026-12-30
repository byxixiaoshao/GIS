#!/usr/bin/env python3
# config.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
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
from body._shared import review_framework as _rf  # noqa: E402


_REVIEW_TASKS = _rf._REVIEW_TASKS

_REVIEW_POOL = _rf._REVIEW_POOL

_fire_review_wake = _rf._fire_review_wake

_submit_correction_review = _rf.submit_review

_get_correction_review = _rf.get_review

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

NEWS_DB = os.path.join(ROOT, "data", "news.db")

def _record_health(source, ok, reason=""):
    """登记源健康（尽力而为，失败不影响抓取）；monitor/ 未在 sys.path 则按路径惰性加载。"""
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "body", "external", "webui", "source_health.py")
        if not os.path.exists(_p):
            return
        _spec = _ilu.spec_from_file_location("_source_health", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _mod.record(source, ok, reason)
    except Exception:
        pass

def _apiconfig():
    """惰性加载 monitor/apiconfig（接口 URL 统一走 api.yml，MCP 子进程只把 finance_macro/ 加入 sys.path）。"""
    import sys
    mon = os.path.join(ROOT, "body")
    if mon not in sys.path:
        sys.path.insert(0, mon)
    from body.utils import apiconfig
    return apiconfig

def _cfg_get(source, field, default=""):
    """读 api.yml [source].field（惰性加载 monitor/apiconfig.py）。

    core_engine 在 finance_macro/ 下，monitor/ 未必在 sys.path，按路径加载。
    api.yml 缺失/字段空时回落默认；仅用于源 URL 等可配置项。
    """
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "body", "utils", "apiconfig.py")
        if not os.path.exists(_p):
            return default
        _spec = _ilu.spec_from_file_location("_apiconfig", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        return _mod.get(source, field, default)
    except Exception:
        return default

def _cfg_feeds(source, field):
    """读 api.yml [source].field 为 list[dict]（源清单覆盖）；非 list 返回 None。"""
    try:
        import importlib.util as _ilu
        _p = os.path.join(ROOT, "body", "utils", "apiconfig.py")
        if not os.path.exists(_p):
            return None
        _spec = _ilu.spec_from_file_location("_apiconfig", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        cfg = _mod._load().get(source)
        v = cfg.get(field) if isinstance(cfg, dict) else None
        return v if isinstance(v, list) else None
    except Exception:
        return None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

HDR = {"User-Agent": UA, "Referer": _cfg_get("sina", "referer", "https://finance.sina.com.cn/")}

TIMEOUT = 20

DEFAULT_QUERIES = {
    # 新闻：关键词 + 单源上限（空格分隔多词，任一命中即可；不要用 OR——
    # 旧写法按分隔符切词后会产生字面量 "or" 词，导致含 or 的标题全放行）
    "news": {
        "keywords": ("gold Fed inflation Nvidia Powell tariff war China"),
        "max_per_source": 8,
    },
    # 股市：美股 + A股 + 港股代码（美股用新浪 gb_，A股用新浪 sh/sz，港股用新浪 rt_hk）
    "stock": {
        "us": ["nvda", "aapl", "msft", "tsla", "amzn", "googl", "meta", "amd"],
        "cn": ["sh600519", "sz300750", "sh601318"],
        "hk": ["00700", "09988", "HSI"],
    },
    # 黄金：现货 + 国内黄金ETF 代理
    "gold": {"spot_symbol": "XAU", "etf": "sh518880"},
    # 基金：ETF(场内) + 场外代码
    "fund": {
        "etf": ["sh510300", "sh513100", "sh518880"],
        "offsite": ["000001", "110011", "161725"],
    },
    # 政策：关键词 + 回溯小时数 + 单源上限
    "policy": {
        "keywords_en": ["rate", "tax", "tariff", "stimulus", "regulation",
                        "ban", "subsidy", "hike", "cut", "inflation", "policy",
                        "statement", "decision", "fomc", "fiscal", "monetary",
                        "trade", "sanction", "guidance", "powell"],
        "keywords_cn": ["降准", "降息", "加息", "利率", "LPR", "关税", "税率",
                        "补贴", "监管", "禁令", "刺激", "国务院", "央行",
                        "证监会", "货币政策", "财政", "准备金", "公开市场",
                        "政策", "发改委", "财政部",
                        # 中国国家会议词（政治局/中央经济工作/两会/国常会等）
                        "会议", "政治局", "中央经济工作会议", "中央经济工作",
                        "两会", "国常会", "国务院常务", "中央农村工作会议",
                        "中央农村工作", "全会", "中共中央", "全国人大", "全国政协"],
        "hours": 24,
        "max_per_source": 12,
    },
}

FUND_NAMES = {
    "000001": "华夏成长混合",
    "110011": "易方达优质精选",
    "161725": "招商中证白酒",
}

REGION_KEYWORDS = {
    "HK": ["香港", "港股", "恒生", "港交所", "hong kong", "hang seng", "hkex"],
    "KR": ["韩国", "韩元", "首尔", "韩国央行", "bank of korea", "korea", "korean",
           "seoul"],
    "UK": ["英国", "英格兰", "英国央行", "英格兰银行", "bank of england", "britain",
           "london", "british", "sterling", "英镑", "uk "],
    "ME": ["以色列", "加沙", "哈马斯", "伊朗", "中东", "沙特", "迪拜", "黎巴嫩",
           "耶路撒冷", "巴勒斯坦", "海湾", "真主党", "israel", "gaza", "hamas",
           "iran", "tehran", "middle east", "saudi", "riyadh", "dubai", "uae",
           "hezbollah", "lebanon", "jerusalem", "tel aviv", "palestin",
           "persian gulf", "opec"],
    "JP": ["日本", "日经", "日元", "日本央行", "植田", "东京", "boj", "bank of japan",
           "japan", "japanese", "tokyo", "yen", "ueda"],
    "EU": ["欧洲央行", "欧央行", "ecb", "拉加德", "lagarde", "欧元", "欧元区", "德国",
           "法国", "富时", "dax", "europe", "european", "euro ",
           "germany", "german", "france", "french",
           "frankfurt", "paris", "bundestag", "brussels"],
    "US": ["美联储", "fomc", "鲍威尔", "powell", "美股", "纳斯达克", "道琼斯", "标普",
           "美国", "华尔街", "白宫", "财政部", "united states", "u.s.", "us ",
           "washington", "federal reserve", "fed ", "wall street", "congress"],
    "CN": ["中国", "央行", "国务院", "证监会", "人民币", "沪深", "a股", "上证", "深圳",
           "北京", "lpr", "mlf", "上海", "china", "chinese", "beijing", "shanghai",
           "yuan", "renminbi", "pboc"],
}

_AGRI_KEYS = ("soybean", "corn", "wheat", "soymeal", "soyoil", "cotton", "rapeseed")

_SNAP_TTL = 7 * 86400  # 情报快照最长可用 7 天（服务重启后 DB 加载兜底，不伪造）
