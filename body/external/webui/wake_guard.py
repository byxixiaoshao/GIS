"""wake_guard.py — 唤醒链路守护（D-2，optimization）。

守护对象：`event_listener.py`（常驻聚合）+ 所有 pending `condition` 任务的 `wake_<id>.py` 脚本。
逻辑：每 poll_guard 秒检测进程存活（ps），缺的用 `trade_engine.relaunch_wake` 重新生成脚本并重启。
`time` 任务（sleep）到期由 AI 查 `due_wakes` 补触发（不在本守护范围，避免重复调度）。

解决「wake_tasks 表有任务 ≠ 脚本在跑」（D-1）——进程挂掉自动恢复，系统级兜底。

启动（常驻）：`terminal start "python3 monitor/wake_guard.py"`。
"""

import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# ROOT = workspace
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
# WAKE_CACHE_DIR = cache/wake（body 外独立 cache——wake 脚本/锁不污染 body/data）
WAKE_CACHE_DIR = os.path.join(ROOT, "cache", "wake")
DATA_DIR = os.path.join(ROOT, "body", "data")  # 保留：trade.db 等库目录

# 条件滞留跟踪（B-6）：脚本退出但条件仍满足（标记滞留，AI 未 ack）→ 不盲目重启，超时告警。
_STALLS = {}
_STALL_ALERT_SEC = 600

# B：单实例 pid 锁（wake_guard 只 1 实例，防多实例干扰）
_LOCK_PATH = os.path.join(WAKE_CACHE_DIR, "wake_guard.lock")


def _ps_has_wake_guard():
    """ps 是否有**其他** wake_guard 守护进程在跑（锁缺失时检测活实例——防迁移丢锁双实例）。

    排除：自身 pid（命令行含 wake_guard.py 会匹配自身——防自我拒绝/永不启动）
    + bash 包装进程（`bash -c ... wake_guard.py` 命令行也含 wake_guard，但其可执行是 bash，
      非 python 守护——只认真正的 `python3 ... wake_guard.py` 守护进程）。
    """
    try:
        out = subprocess.check_output(["ps", "aux"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return False
    _me = str(os.getpid())
    for line in out.splitlines():
        if "wake_guard" not in line or "grep" in line or "ps_has_wake_guard" in line:
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        # PID：BusyBox ps 格式 PID 在 parts[0]（纯数字）；GNU ps aux 在 parts[1]
        if parts[0].isdigit():
            pid, exe = parts[0], (parts[3] if len(parts) > 3 else "")
        else:
            pid = parts[1] if len(parts) > 1 and parts[1].isdigit() else None
            exe = parts[10] if len(parts) > 10 else ""
        if pid is None or pid == _me:
            continue                      # 排除自身 pid（防自我拒绝）
        # 只认 python 守护（`python3 ... wake_guard.py`）；bash 包装 / proot 包装不算实例
        if "python" not in exe:
            continue
        return True
    return False


def _acquire_lock():
    """单实例锁：锁有活 pid → False（拒启）；死锁 → 接管；锁缺失 → ps 检测活实例
    （迁移丢锁：有 wake_guard 进程在跑 → 拒，防双实例；无进程 → 重建锁）。锁失败 fail-open。"""
    try:
        if os.path.exists(_LOCK_PATH):
            with open(_LOCK_PATH) as f:
                pid = int(f.read().strip() or 0)
            if pid > 0:
                try:
                    os.kill(pid, 0)  # 检测进程存活
                    return False     # 已有活实例 → 拒启
                except (ProcessLookupError, PermissionError, OSError):
                    pass             # 死锁 → 接管（下面重写）
        else:
            # B 修复：锁缺失（迁移丢锁）——若已有 wake_guard 进程在跑，拒绝启动（防双实例）
            if _ps_has_wake_guard():
                return False
        with open(_LOCK_PATH, "w") as f:
            f.write(str(os.getpid()))
        return True
    except Exception:
        return True  # 锁失败不阻启动（fail-open，保守）


def _release_lock():
    """释放单实例锁（仅自身 pid 时删）。"""
    try:
        if os.path.exists(_LOCK_PATH):
            with open(_LOCK_PATH) as f:
                pid = int(f.read().strip() or 0)
            if pid == os.getpid():
                os.remove(_LOCK_PATH)
    except Exception:
        pass


# C：脚本重启计数/告警（1h 窗口内频繁重启 → 告警，防监控失效）
_RESTARTS = {}
_RESTART_ALERT = 3
_RESTART_WINDOW = 3600


def _note_restart(task_id, reason):
    """记录脚本重启；1h 窗口内达阈值 → 告警（防监控失效）。"""
    now = time.time()
    hist = _RESTARTS.setdefault(int(task_id), [])
    hist.append(now)
    hist[:] = [t for t in hist if now - t < _RESTART_WINDOW]
    if len(hist) >= _RESTART_ALERT:
        print("[wake_guard] ⚠ wake_%d 1h 内重启 %d 次（%s）——脚本频繁退出，可能条件循环/脚本异常，请人工检查"
              % (task_id, len(hist), str(reason)[:50]), flush=True)
    else:
        print("[wake_guard] 重启 wake_%d（1h 内第 %d 次）: %s" % (task_id, len(hist), str(reason)[:50]), flush=True)


def _note_stall(task_id, ev):
    """记录条件滞留；超时告警（一次）。"""
    now = time.time()
    first = _STALLS.get(task_id)
    if first is None:
        _STALLS[task_id] = now
        print("[wake_guard] wake_%d 条件仍满足（标记滞留，AI 未 ack）→ 不重启，等待标记清（ev=%s）"
              % (task_id, str(ev.get("actual"))[:40]), flush=True)
    elif now - first > _STALL_ALERT_SEC:
        print("[wake_guard] ⚠ wake_%d 标记滞留 >%ds（AI 长时间未 ack），链路可能卡住，请人工处理"
              % (task_id, int(_STALL_ALERT_SEC)), flush=True)


def _clear_stall(task_id):
    """清除某唤醒任务的滞留标记。"""
    _STALLS.pop(task_id, None)


def _ps_running(pattern):
    """ps 是否有匹配 pattern 的进程（排除 grep/wake_guard 自身）。"""
    try:
        out = subprocess.check_output(["ps", "aux"], text=True,
                                      stderr=subprocess.DEVNULL)
    except Exception:
        return False
    for line in out.splitlines():
        if pattern in line and "grep" not in line and "wake_guard" not in line:
            return True
    return False


def _spawn(cmd):
    """后台启动命令（脱离会话，防连带退出）。"""
    try:
        subprocess.Popen(cmd, shell=True, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception as e:
        print("[wake_guard] 启动失败 %s: %s" % (cmd, str(e)[:80]), flush=True)
        return False


def _check_event_listener():
    """事件监听守护：文件不存在则不再守护/重启（事件监听已移除，用户 2026-12-19 决定）。"""
    # 事件监听已移除（用户 2026-12-19 决定，交代码部 E-1）：文件不存在则不再守护/重启
    ep = os.path.join(HERE, "event_listener.py")
    if not os.path.exists(ep):
        return True
    if _ps_running("event_listener.py"):
        return True
    print("[wake_guard] event_listener 不在跑，重启", flush=True)
    return _spawn("%s %s" % (sys.executable, ep))


def _check_wakes():
    """检查 condition 型唤醒任务：脚本进程不在跑时评估条件，仍满足则标滞留
    （防反复触发），否则重启脚本等待下次触发。"""
    try:
        import json
        from body.strategy.sim_trade import trade_engine as te
        from body.external.webui.wake_engine import evaluate_condition
        pending = te.list_wakes(status="pending", limit=200)
    except Exception as e:
        print("[wake_guard] 读 wake_tasks 失败: %s" % str(e)[:80], flush=True)
        return
    for r in pending:
        tid = r.get("id")
        if r.get("trigger_type") != "condition":
            continue   # time 任务由 AI 查 due_wakes 补触发
        script = os.path.join(WAKE_CACHE_DIR, "wake_%d.py" % tid)
        if os.path.exists(script) and _ps_running("wake_%d.py" % tid):
            continue   # 脚本存在且进程在跑 → 健康
        # 脚本不在跑：检查条件是否仍满足（B-6：标记滞留，AI 已唤醒但未 ack）
        try:
            cond = json.loads(r["condition"]) if isinstance(r["condition"], str) else r["condition"]
            ev = evaluate_condition(cond)
            still = bool(ev.get("available")) and bool(ev.get("satisfied"))
        except Exception as e:
            still = False
            ev = {}
            print("[wake_guard] wake_%d 条件评估失败: %s" % (tid, str(e)[:60]), flush=True)
        if still:
            _note_stall(tid, ev)   # 条件仍满足 → 不盲目重启（避免反复触发退出）
            continue
        _clear_stall(tid)          # 条件已清 → 重启脚本（等下次触发）
        try:
            rl = te.relaunch_wake(tid)
        except Exception as e:
            print("[wake_guard] relaunch wake_%d 失败: %s" % (tid, str(e)[:80]), flush=True)
            continue
        cmd = rl.get("launch_command")
        if cmd:
            _note_restart(tid, "relaunch")  # C：重启计数/告警
            _spawn(cmd)


def _cleanup_finished_scripts():
    """用完清理销毁：删除已 fired/cancelled 任务的 wake_<id>.py 脚本（cache/wake 无残留）。"""
    try:
        from body.strategy.sim_trade import trade_engine as te
        import glob
        # 所有非 pending 任务（fired/cancelled）的脚本删除
        for f in glob.glob(os.path.join(WAKE_CACHE_DIR, "wake_*.py")):
            try:
                tid = int(os.path.basename(f).replace("wake_", "").replace(".py", ""))
            except Exception:
                continue
            r = te.get_wake(tid)
            if r is None or r.get("status") != "pending":
                try:
                    os.remove(f)
                    print("[wake_guard] 清理已完成任务脚本 %s" % os.path.basename(f), flush=True)
                except Exception:
                    pass
    except Exception as e:
        print("[wake_guard] 清理脚本失败: %s" % str(e)[:80], flush=True)


def run_guard(poll_guard=60, max_iter=0):
    """常驻守护循环。max_iter>0 时运行 N 轮后退出（测试用）；默认无限（常驻）。"""
    poll_guard = max(10, int(poll_guard or 60))
    n = 0
    # B：单实例锁——已有活实例则拒绝启动（只 1 实例）
    if not _acquire_lock():
        print("[wake_guard] 已有活实例（%s），拒绝启动（单实例锁）" % _LOCK_PATH, flush=True)
        return {"status": "blocked", "reason": "already_running"}
    print("[wake_guard] 启动 poll=%ds" % poll_guard, flush=True)
    try:
        _guard_loop(poll_guard, max_iter)
    finally:
        _release_lock()
    return {"status": "ok"}


def _guard_loop(poll_guard, max_iter):
    """守护主循环（锁已获取）。"""
    n = 0
    while True:
        n += 1
        try:
            _check_event_listener()
            _check_wakes()
            _cleanup_finished_scripts()
        except Exception as e:
            print("[wake_guard] 巡检异常: %s" % str(e)[:80], flush=True)
        time.sleep(poll_guard)
        if max_iter and n >= max_iter:
            break
    print("[wake_guard] 退出", flush=True)


if __name__ == "__main__":
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    try:
        run_guard()
    except KeyboardInterrupt:
        print("[wake_guard] 已停止", flush=True)
