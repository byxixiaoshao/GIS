"""中央任务调度器：统一管理 periodic / cron / conditional / one-shot 任务。

背景（⑦ 任务调度重构）：
- 原 `deps.py _capture_loop` 手工 ``while + sleep(max(300, interval))`` 跑 6 个慢源
  + 高压轨债务结算，循环散落、魔数多、重启不补跑、无失败重试、无 wake 服务端化。
- 本模块收敛为一个主循环 + 任务注册表，提供：

  1. 任务类型：periodic（间隔）/ cron（cron 表达式）/ conditional（条件）/ one-shot（一次性）。
  2. 生命周期状态机：created → queued → running → done / failed / cancelled。
  3. 不重复跑（running 锁 + 同 id 去重）；重启补跑（last_run 落盘）；失败重试 + 告警；
     jitter 防雷群（多任务同刻触发时随机错开）。

向后兼容：调用方把现有任务注册为对应类型（interval 用现值），行为不突变。
只做任务调度，不关心任务内部逻辑（任务 fn 由调用方提供）。
"""
from __future__ import annotations

import json
import logging
import os
import random
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

log = logging.getLogger(__name__)

# ---- 任务类型 / 状态（魔数收敛为常量） ----
TASK_PERIODIC = "periodic"        # 按固定间隔
TASK_CRON = "cron"                # 按 cron 表达式（简化：每分钟分位判断，不引第三方库）
TASK_CONDITIONAL = "conditional"  # 条件满足才跑
TASK_ONE_SHOT = "one-shot"        # 一次性（跑完即 done）

STATE_CREATED = "created"        # 已注册未到触发
STATE_QUEUED = "queued"          # 已入队待跑
STATE_RUNNING = "running"        # 执行中
STATE_DONE = "done"              # 成功完成（one-shot）
STATE_FAILED = "failed"          # 失败（重试后仍失败）
STATE_CANCELLED = "cancelled"    # 取消

# 失败重试退避：base 30s * 2^fail_count，cap 600s（防雷群，不无限加速）
RETRY_BASE_SEC = 30
RETRY_MAX_SEC = 600
# jitter 窗口：±15% 间隔（防多任务同刻触发）
JITTER_RATIO = 0.15
# 补跑落盘：data/scheduler_state.db（重启后 last_run 恢复，避免重复补跑）
_STATE_DB_ENV = "SCHEDULER_STATE_DB"


def _state_db_path() -> str:
    """补跑状态库路径（可被测试覆盖）。"""
    env = os.environ.get(_STATE_DB_ENV)
    if env:
        return env
    # 模块上级（monitor/webapp/scheduler.py → workspace 根）+ data/
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
        "data", "scheduler_state.db",
    )


@dataclass
class Task:
    """调度任务描述。

    id：唯一键（同 id 去重，重复注册报错）。
    name：人类可读名（日志/告警用）。
    type：TASK_PERIODIC / TASK_CRON / TASK_CONDITIONAL / TASK_ONE_SHOT。
    config：类型相关配置（periodic: interval_sec；cron: minute/…；conditional: 无）。
    fn：执行体（同步，返回 dict 可含 ok/error；异常视为失败）。
    jitter：本任务是否启用 jitter（默认 True，periodic 防雷群）。
    initial_delay：首次触发前最小等待秒数（默认 0）。兼容旧 _capture_loop
    的 ``sleep(90)`` 首轮预热：注册后先等 warmall 完成首轮，避免同源重复抓取。
    """
    id: str
    name: str
    type: str
    fn: Callable[[], Any]
    config: Dict[str, Any] = field(default_factory=dict)
    state: str = STATE_CREATED
    last_run: float = 0.0
    retry_at: float = 0.0
    run_count: int = 0
    fail_count: int = 0
    initial_delay: float = 0.0
    created_at: float = field(default_factory=time.time)


class Scheduler:
    """中央调度器：一个主循环 + 任务注册表。

    用法::

        sched = Scheduler()
        sched.register(Task(id="ai_models", name="AI模型榜",
                            type=TASK_PERIODIC, fn=fetch, config={"interval_sec": 1800}))
        sched.start()   # 阻塞主循环（daemon 线程可自行包）

    线程安全：register / cancel / tick 均加锁；running 集合防止同 id 并发重跑。
    """

    def __init__(self, state_db: Optional[str] = None) -> None:
        self._tasks: Dict[str, Task] = {}
        self._lock = threading.RLock()
        self._running: set = set()          # 执行中任务 id（不重复跑）
        self._stop = threading.Event()
        self._state_db = state_db or _state_db_path()
        self._state_lock = threading.Lock()
        self._load_state()

    # ---- 注册 / 取消 ----

    def register(self, task: Task) -> None:
        """注册任务（同 id 去重：重复注册抛 ValueError，防误配覆盖）。"""
        with self._lock:
            if task.id in self._tasks:
                raise ValueError("scheduler task duplicate: %s" % task.id)
            self._tasks[task.id] = task

    def cancel(self, task_id: str) -> bool:
        """取消任务（one-shot 待跑/periodic 停止）；返回是否取消成功。"""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.state in (STATE_DONE, STATE_CANCELLED):
                return False
            task.state = STATE_CANCELLED
            return True

    def get(self, task_id: str) -> Optional[Task]:
        """按 id 取任务（只读快照引用，勿直接改字段）。"""
        with self._lock:
            return self._tasks.get(task_id)

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """任务注册表快照（WebUI/日志用）。"""
        with self._lock:
            return {
                tid: {
                    "name": t.name, "type": t.type, "state": t.state,
                    "last_run": t.last_run, "retry_at": t.retry_at,
                    "run_count": t.run_count, "fail_count": t.fail_count,
                }
                for tid, t in self._tasks.items()
            }

    # ---- 主循环 ----

    def start(self) -> None:
        """阻塞主循环：每轮 tick 检查到期任务；间隔 1s（可调小精度）。"""
        log.info("中央调度器启动: %d 个任务", len(self._tasks))
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # 主循环不因单轮异常退出（fail-open 保护）
                log.warning("调度器 tick 异常: %s", exc)
            self._stop.wait(1)

    def stop(self) -> None:
        """停止主循环（daemon 线程场景由调用方管理）。"""
        self._stop.set()

    def tick(self) -> int:
        """单轮：收集到期任务并按序执行；返回本轮执行数（测试可直调）。"""
        now = time.time()
        due = self._due_tasks(now)
        ran = 0
        for task in due:
            if self._run_task(task.id, now):
                ran += 1
        return ran

    # ---- 到期判断 ----

    def _due_tasks(self, now: float) -> list:
        """到期任务列表（含重试 backoff 判断；不含已取消/已完成）。"""
        with self._lock:
            due = []
            for t in self._tasks.values():
                if t.state in (STATE_DONE, STATE_CANCELLED):
                    continue
                if t.id in self._running:          # running 锁：不重复跑
                    continue
                if now < t.retry_at:               # 失败重试退避窗口内
                    continue
                if self._is_due(t, now):
                    due.append(t)
            return due

    @staticmethod
    def _is_due(task: Task, now: float) -> bool:
        """按类型判到期（jitter 只影响 periodic，防同刻雷群）。"""
        if task.type == TASK_PERIODIC:
            interval = float(task.config.get("interval_sec", 0))
            if interval <= 0:
                return False
            if task.last_run <= 0:
                # 首次到期：initial_delay 未到不触发（兼容 warmall 首轮预热）
                if now - task.created_at < task.initial_delay:
                    return False
                return True                        # 首次到期（含重启补跑）
            jitter = 1.0 + random.uniform(-JITTER_RATIO, JITTER_RATIO) if task.config.get("jitter", True) else 1.0
            return now - task.last_run >= interval * jitter
        if task.type == TASK_ONE_SHOT:
            return task.last_run <= 0              # 未跑过才触发
        if task.type == TASK_CRON:
            return _cron_match(task.config, now)   # 简化 cron：每分钟分位
        if task.type == TASK_CONDITIONAL:
            return bool(task.config.get("ready", True))
        return False

    # ---- 执行 ----

    def _run_task(self, task_id: str, now: float) -> bool:
        """执行单个任务（状态机 + running 锁 + 失败重试 + last_run 落盘）。

        返回是否真正执行（running 锁竞争时跳过返回 False）。
        """
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.id in self._running:
                return False
            task.state = STATE_RUNNING
            self._running.add(task.id)
        try:
            result = task.fn()
            with self._lock:
                task.state = STATE_DONE if task.type == TASK_ONE_SHOT else STATE_QUEUED
                task.last_run = time.time()
                task.run_count += 1
                task.fail_count = 0
                task.retry_at = 0
            self._store_state(task_id, task.last_run)
            return True
        except Exception as exc:
            task.fail_count += 1
            backoff = min(RETRY_BASE_SEC * (2 ** task.fail_count), RETRY_MAX_SEC)
            with self._lock:
                task.state = STATE_FAILED
                task.retry_at = now + backoff
                task.last_run = now              # 失败也记 last_run，防立即重跑
            log.warning("调度任务失败 %s(%s): %s，%ds 后重试", task_id, task.name, exc, backoff)
            return True
        finally:
            with self._lock:
                self._running.discard(task_id)

    # ---- 状态落盘（重启补跑：last_run 持久化，避免重复补跑） ----

    def _load_state(self) -> None:
        """启动恢复 last_run（若状态库存在）。fail-open：库异常仅告警。"""
        if not os.path.exists(self._state_db):
            return
        try:
            with self._state_lock:
                con = sqlite3.connect(self._state_db, timeout=5)
                cur = con.cursor()
                cur.execute("SELECT task_id, last_run FROM scheduler_state")
                for tid, last_run in cur.fetchall():
                    if tid in self._tasks:
                        self._tasks[tid].last_run = float(last_run or 0)
                con.close()
        except Exception as exc:
            log.warning("调度器状态恢复失败: %s", exc)

    def _store_state(self, task_id: str, last_run: float) -> None:
        """写 last_run（WAL，静默失败：补跑状态非关键路径）。"""
        try:
            with self._state_lock:
                con = sqlite3.connect(self._state_db, timeout=5)
                con.execute("PRAGMA journal_mode=WAL")
                con.execute(
                    "CREATE TABLE IF NOT EXISTS scheduler_state("
                    "task_id TEXT PRIMARY KEY, last_run REAL)")
                con.execute(
                    "INSERT INTO scheduler_state(task_id, last_run) VALUES(?, ?) "
                    "ON CONFLICT(task_id) DO UPDATE SET last_run=excluded.last_run",
                    (task_id, last_run))
                con.commit()
                con.close()
        except Exception as exc:
            log.warning("调度器状态落盘失败 %s: %s", task_id, exc)


def _cron_match(config: Dict[str, Any], now: float) -> bool:
    """简化 cron：支持 ``minute``（0-59，逗号/星号）与 ``hour``（0-23）。

    不引第三方库；每分钟 tick 判断当前分钟是否命中。cron 语义简化（不处理
    秒级/日/月），满足"定时任务"常见需求；复杂场景建议用 periodic + 条件。
    """
    t = time.localtime(now)
    minute = int(config.get("minute", "*"))
    hour = config.get("hour", "*")
    if isinstance(minute, str) and minute.strip() != "*":
        allowed = {int(x) for x in minute.split(",") if x.strip().isdigit()}
        if t.tm_min not in allowed:
            return False
    if isinstance(hour, str) and hour.strip() != "*":
        allowed = {int(x) for x in hour.split(",") if x.strip().isdigit()}
        if t.tm_hour not in allowed:
            return False
    return True
