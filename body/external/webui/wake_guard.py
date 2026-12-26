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
ROOT = os.path.dirname(os.path.dirname(HERE))
DATA_DIR = os.path.join(ROOT, "data")

# 条件滞留跟踪（B-6）：脚本退出但条件仍满足（标记滞留，AI 未 ack）→ 不盲目重启，超时告警。
_STALLS = {}
_STALL_ALERT_SEC = 600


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
        script = os.path.join(DATA_DIR, "wake_%d.py" % tid)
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
            print("[wake_guard] 重启 wake_%d: %s" % (tid, str(cmd)[:60]), flush=True)
            _spawn(cmd)


def run_guard(poll_guard=60, max_iter=0):
    """常驻守护循环。max_iter>0 时运行 N 轮后退出（测试用）；默认无限（常驻）。"""
    poll_guard = max(10, int(poll_guard or 60))
    n = 0
    print("[wake_guard] 启动 poll=%ds" % poll_guard, flush=True)
    while True:
        n += 1
        try:
            _check_event_listener()
            _check_wakes()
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
