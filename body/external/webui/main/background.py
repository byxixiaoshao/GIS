import asyncio
import html
import json
import logging
import hashlib
import os
import signal
import sys
import threading
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from body.external.webui import chart, deps, server_config
from body._shared.logger import get_logger
log = get_logger("main_server")

_stop = threading.Event()
_bg_thread = None
_gold_minute_thread = None


def _run_bg_cycle(full):
    """后台一次数据初始化/刷新。full=True 含全市场宇宙全量，否则仅刷新报价。"""
    lg = log
    from body.core.data_engine import tools_api  # noqa: E402  惰性导入，避免拖慢 app 启动
    from body.core.data_engine import universe_engine  # noqa: E402
    try:
        if full:
            lg.info("启动初始化：全市场宇宙入库 …")
            lg.info("宇宙入库 %s", universe_engine.ingest_all_universe())
        else:
            lg.info("周期增量：刷新全市场报价 …")
            universe_engine.refresh_universe_quotes()
    except Exception as e:  # 线程永不因单次失败退出
        lg.error("宇宙入库失败: %s", e)
    # 全球数据落运行时库：tools.db 的港/日/欧等标的进 stock.db、全球新闻进 news.db，
    # 使 /stocks /news 页可见；启动即算，不等到访问。随后为有日K源的全球标的算技术指标。
    try:
        lg.info("全球数据同步到运行时库 %s", universe_engine.sync_global_to_runtime())
        if full:
            lg.info("全球标的指标 %s", universe_engine.compute_global_indicators())
    except Exception as e:
        lg.error("全球同步失败: %s", e)
    try:
        lg.info("ingest_all（自选K线+新闻+政策）…")
        lg.info("ingest_all %s", tools_api.ingest_all())
    except Exception as e:
        lg.error("ingest_all 失败: %s", e)
    # 宏观结构化数据：轻量（FRED/VIX/日历）每轮入库；重接口（中国宏观/资金流/
    # 估值/贵金属）自带 24h 节流，启动全量时 force 执行，周期轮按节流自动跳过。
    try:
        from body.core.data_engine import macro_data  # noqa: E402
        lg.info("宏观轻量 %s", macro_data.ingest_macro_light())
        # OECD 季度GDP：自带限流感知节流（补齐期 30min / 维护期 24h，失败也记尝试→等待重试），
        # 每轮检查、到期才真抓，单次限 3 国（缺失优先，其次落后当前季的国）。
        lg.info("OECD 季度GDP %s", macro_data.ingest_oecd_gdp())
        lg.info("宏观全量 %s", macro_data.ingest_macro_heavy(force=full))
        # 民生域（中国失业率/CPI/收入/社零/食品价格）：自带 24h 节流（仿 macro_heavy），
        # 启动全量 force，周期轮按节流自动跳过；源失败 fail-closed 不影响主库。
        try:
            from body.core.data_engine import livelihood as _lv
            lg.info("民生全量 %s", _lv.ingest_livelihood(force=full))
        except Exception as e:
            lg.error("民生入库失败: %s", e)
    except Exception as e:
        lg.error("宏观入库失败: %s", e)
    # 官方政策原件（政府网公文/海外央行RSS）：低频 12h 节流，与每轮 ingest_policies
    # （官方快讯）互补写同一 policies 表。启动即抓不靠手动 CLI，源不可达时安全跳过。
    try:
        from body.core.crawler import fetch_policies  # noqa: E402
        lg.info("官方政策原件 %s", fetch_policies.ingest_policy_docs())
    except Exception as e:
        lg.error("官方政策抓取失败: %s", e)

def _background_refresh_loop():
    """后台刷新守护线程：首轮全量宇宙入库，随后按 UNIVERSE_REFRESH_SEC 周期增量刷新报价。"""
    lg = log
    interval = int(os.environ.get("UNIVERSE_REFRESH_SEC", "600"))
    first = True
    while not _stop.is_set():
        try:
            _run_bg_cycle(full=first)
        except Exception as e:  # 兜底，绝不让线程崩
            lg.error("后台周期异常: %s", e)
        first = False
        if _stop.wait(timeout=interval):
            break
    lg.info("后台刷新线程退出")

def _gold_minute_loop():
    """黄金自建分时采集守护（实现迁 monitor/domains/gold/engine.py，S3 黄金域）。"""
    from body.intel.gold.engine import gold_minute_loop as _f
    _f(_stop)
