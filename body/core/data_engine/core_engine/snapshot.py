#!/usr/bin/env python3
# snapshot.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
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
from .config import ROOT


def _snap_key(name):
    return "snap_" + name

def _load_snapshot(name, max_age=None):
    """从 tools.db cache 表读情报快照（snap_ 前缀）。返回 {"value","ts"} 或 None。

    重启后内存缓存清空，用最近一次落库快照立即可用（stale-while-revalidate），
    避免预热窗口 fail-closed blocked；无快照返回 None（由调用方决定是否走网络）。
    """
    try:
        db = os.path.join(ROOT, "data", "shared.db")
        conn = sqlite3.connect(db, timeout=5)
        try:
            row = conn.execute("SELECT value, ts FROM cache WHERE key=?",
                               (_snap_key(name),)).fetchone()
            if not row:
                return None
            v = json.loads(row[0])
            ts = float(row[1] or 0)
            if max_age and (time.time() - ts) > max_age:
                return None
            return {"value": v, "ts": ts}
        finally:
            conn.close()
    except Exception:
        return None

def _save_snapshot(name, value):
    """写情报快照到 tools.db cache 表（尽力而为，绝不抛异常）。"""
    try:
        db = os.path.join(ROOT, "data", "shared.db")
        conn = sqlite3.connect(db, timeout=10)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache "
                         "(key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         (_snap_key(name), json.dumps(value, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass

_BG = set()

_BG_LOCK = threading.Lock()

def _bg_once(name, target):
    """后台线程安全启动，同名任务去重（避免每次调用都起线程重复抓网络）。"""
    with _BG_LOCK:
        if name in _BG:
            return
        _BG.add(name)

    def _run():
        try:
            target()
        except Exception:
            pass
        finally:
            with _BG_LOCK:
                _BG.discard(name)

    threading.Thread(target=_run, daemon=True).start()
