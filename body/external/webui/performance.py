#!/usr/bin/env python3
"""服务端性能监控（纯本地）：抓取速度 / DB写入速度 / 系统资源 / 守护进程。

供 webapp 性能页（/perf）展示。设计原则：轻量、只读、不干扰被监控进程——
所有采集用 psutil（一次 syscall 级查询）+ SQLite COUNT（短查询），
不轮询日志、不扫描大表、不写任何全局状态。
"""
import os
import sqlite3
import time

try:
    import psutil
except ImportError:  # 缺 psutil 时系统/进程维度降级为空（抓取/DB 维度仍可用）
    psutil = None

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
STOCK_DB = os.path.join(_ROOT, "data", "stock.db")
NEWS_DB = os.path.join(_ROOT, "data", "news.db")
TOOLS_DB = os.path.join(_ROOT, "data", "tools.db")
# S7+ 拆库：macro_series 迁至 macro.db
MACRO_DB = os.path.join(_ROOT, "data", "macro.db")

# 守护进程匹配：脚本名 → 展示名
_DAEMONS = [
    ("news_engine.py", "news_engine"),
    ("analyzer.py", "analyzer"),
    ("stock_engine.py", "stock_engine"),
    ("fund_engine.py", "fund_engine"),
    ("webapp.main", "webapp(uvicorn)"),
    ("detail_fetcher", "detail_fetcher"),
    ("mcp_server.py", "mcp_server"),
]

# DB 写入速度采样：上次 (count, time) 按进程内缓存（避免每次调用都连库）
_db_prev = {}


def _count(table, db_path):
    """表行数（短查询）。表不存在返回 None。"""
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            return conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return None


def _db_speed(key, db_path, table):
    """两次采样间表行数增量 → 条/秒。首次调用返回 0（无基线）。"""
    global _db_prev
    now = time.time()
    count = _count(table, db_path)
    if count is None:
        return {"count": None, "rate": 0.0}
    prev = _db_prev.get(key)
    _db_prev[key] = (count, now)
    if not prev:
        return {"count": count, "rate": 0.0}
    pc, pt = prev
    dt = max(now - pt, 1e-6)
    rate = (count - pc) / dt if (count - pc) >= 0 else 0.0
    return {"count": count, "rate": rate}


def detail_fetcher_stats():
    """detail_fetcher 抓取状态（若在 uvicorn 进程内则取单例，否则读 DB 推断）。"""
    try:
        from body.core.crawler import detail_fetcher
        return detail_fetcher.fetcher.status()
    except Exception:
        return {}


def db_stats():
    """各库写入速度（stock_daily / news / macro_series 表行数变化）。"""
    return {
        "stock_daily": _db_speed("stock_daily", STOCK_DB, "stock_daily"),
        "stock_latest": _db_speed("stock_latest", STOCK_DB, "stock_latest"),
        "news": _db_speed("news", NEWS_DB, "news"),
        "macro_series": _db_speed("macro_series", MACRO_DB, "macro_series"),
    }


def system_stats():
    """CPU / 内存 / 磁盘 / 运行时长（psutil；缺 psutil 降级为空）。

    容器内 /proc/stat 不可读（Permission denied），cpu_percent 不可用；
    用 getloadavg()（psutil 内部走可用 syscall）归一化表征 CPU 负载。
    """
    if psutil is None:
        return {"available": False}
    try:
        cpu_count = psutil.cpu_count() or 1
        # loadavg 归一化：load / 核数 → 0~N（>1 表示超载）
        load = psutil.getloadavg()[0]
        cpu_norm = round(load / cpu_count, 2)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage("/root")
        try:
            boot = time.time() - psutil.boot_time()
        except Exception:
            boot = None  # /proc/stat 不可读（容器限制），uptime 置空
        try:
            cpu_percent = psutil.cpu_percent(interval=None)
        except Exception:
            cpu_percent = None
        return {
            "available": True,
            "cpu_percent": cpu_percent,
            "cpu_count": cpu_count,
            "loadavg": round(load, 2),
            "cpu_norm": cpu_norm,
            "mem_percent": mem.percent,
            "mem_used_gb": round(mem.used / 1024**3, 2),
            "mem_total_gb": round(mem.total / 1024**3, 2),
            "disk_percent": disk.percent,
            "disk_used_gb": round(disk.used / 1024**3, 2),
            "disk_total_gb": round(disk.total / 1024**3, 2),
            "uptime_h": round(boot / 3600, 1) if boot else None,
        }
    except Exception as e:
        return {"available": False, "error": str(e)}


def process_stats():
    """守护进程 CPU / 内存 / 状态（psutil 按脚本名匹配，取真身）。

    坑：PRoot 容器里 libproot.so 包装进程的 cmdline 也含脚本名（"/bin/bash -c ..."），
    会误匹配；优先取 /monitor-venv/bin/python 直跑的进程（真身），排除包装。
    """
    if psutil is None:
        return []
    out = []
    try:
        procs = psutil.process_iter(["pid", "name", "cmdline", "memory_info",
                                     "cpu_percent", "create_time"])
        by_label = {}
        for p in procs:
            try:
                cmd = " ".join(p.info["cmdline"] or [])
            except Exception:
                cmd = ""
            # 排除 libproot 包装进程（cmdline 以 /bin/bash 或 libproot 开头）
            if "libproot" in cmd or cmd.lstrip().startswith("/bin/bash"):
                continue
            for script, label in _DAEMONS:
                if script in cmd:
                    score = 0 if "monitor-venv/bin/python" in cmd else 1
                    # 同 label 取更高分（score 小=真身），score 相同取 pid 小
                    cur = by_label.get(label)
                    if cur is None or (score, p.pid) < (cur[0], cur[1]):
                        by_label[label] = (score, p.pid, p)
                    break
        for label, (score, pid, p) in by_label.items():
            mem_mb = (p.info["memory_info"].rss / 1024**2
                      if p.info.get("memory_info") else 0.0)
            ct = p.info.get("create_time") or 0
            uptime = int(time.time() - ct) if ct and 0 < ct < time.time() else None
            out.append({
                "label": label, "pid": pid,
                "cpu": round(p.info["cpu_percent"] or 0.0, 1),
                "mem_mb": round(mem_mb, 1),
                "uptime_s": uptime,
            })
        out.sort(key=lambda x: x["label"])
    except Exception:
        pass
    return out


def snapshot():
    """一次采集：抓取 + DB 写入 + 系统 + 进程。"""
    return {
        "fetcher": detail_fetcher_stats(),
        "db": db_stats(),
        "system": system_stats(),
        "processes": process_stats(),
    }
