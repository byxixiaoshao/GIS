"""守护进程 watchdog（#5 监控自恢复）：监测主 daemon 存活，崩溃→自动重启。

谨慎设计：
- 不破坏现有守护进程：仅监测并重启**已死**进程，绝不 kill 存活进程。
- 幂等：`_start_watchdog_thread()` 仅启动一个监测线程（已运行则不重复）。
- fail-open：监测/重启异常仅记录，不阻塞调用方（main server 启动）。
- 重启命令与 start_all.sh 一致（setsid nohup python3 -u <script> >> logs/<name>.log），
  不改变守护进程日志位置/行为。
"""
from __future__ import annotations

import logging
import os
import subprocess
import time

log = logging.getLogger("watchdog")

# body/core/watchdog.py -> workspace 根（上三级）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 守护进程 Python：优先容器 venv，回退当前解释器（sys.executable）。
import sys as _sys
_PY = "/root/monitor-venv/bin/python3"
PY = _PY if os.path.exists(_PY) else _sys.executable
LOGS_DIR = os.path.join(ROOT, "logs")

# 守护进程定义（与 start_all.sh / daemons-persist 一致）：(name, script_rel)
DAEMONS = [
    ("news_engine", "body/intel/news/engine.py"),
    ("analyzer", "body/analysis/analyzer.py"),
    ("stock_engine", "body/core/data_engine/stock_engine.py"),
    ("fund_engine", "body/core/data_engine/fund_engine.py"),
]


def _is_alive(script: str) -> bool:
    """检测 <script> 是否有存活进程（ps 扫描，proot 下比 pgrep 更可靠）。

    ps 不可用/异常 → 保守返回 True（不误杀存活进程；但也不触发重启，fail-safe）。
    """
    try:
        r = subprocess.run(
            ["ps", "-eo", "pid,args"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5,
        )
        text = r.stdout.decode("utf-8", "replace")
        for line in text.splitlines():
            if script in line and "grep" not in line and "watchdog" not in line:
                return True
        return False
    except Exception:
        return True  # ps 不可用 → 保守视为存活（fail-safe，不误杀）


def _restart(name: str, script: str) -> bool:
    """重启单个 daemon（setsid nohup 后台，日志 append logs/<name>.log）。"""
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        logf = open(os.path.join(LOGS_DIR, "%s.log" % name), "a", encoding="utf-8")
        subprocess.Popen(
            [PY, "-u", script],
            stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
            start_new_session=True,  # setsid 等效：脱离终端会话
        )
        log.info("watchdog 已重启 daemon %s（%s）", name, script)
        return True
    except Exception as e:
        log.warning("watchdog 重启 %s 失败（fail-open）: %s", name, e)
        return False


def _watch_once() -> dict:
    """单轮检查：重启已死 daemon；返回 {name: status}。"""
    status = {}
    for name, script in DAEMONS:
        if _is_alive(script):
            status[name] = "alive"
        else:
            ok = _restart(name, script)
            status[name] = "restarted" if ok else "restart_failed"
    return status


def _watch_loop(interval: int = 60) -> None:
    """后台守护循环：每 interval 秒检查一次（fail-open）。"""
    while True:
        try:
            st = _watch_once()
            dead = {k: v for k, v in st.items() if v != "alive"}
            if dead:
                log.info("watchdog 状态: %s", dead)
        except Exception as e:
            log.warning("watchdog 检查失败（fail-open）: %s", e)
        time.sleep(interval)


def _start_watchdog_thread(interval: int = 60) -> None:
    """启动后台 watchdog 线程（幂等：已运行则不重复启动）。"""
    import threading
    if any(t.name == "daemon-watchdog" and t.is_alive() for t in threading.enumerate()):
        return
    t = threading.Thread(target=_watch_loop, args=(interval,),
                         name="daemon-watchdog", daemon=True)
    t.start()
    log.info("守护进程 watchdog 线程已启动（监测 %d 个 daemon，间隔 %ds）",
             len(DAEMONS), interval)
