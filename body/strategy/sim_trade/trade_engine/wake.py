"""模拟交易引擎 · wake 模块（trade_engine/ 包拆分，行为零改动）。"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta


log = logging.getLogger("trade_engine")

def _pkg():
    """经包查找：测试 monkeypatch te.X 时调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.trade_engine as _t
    return _t


def _parse_trigger(trigger_at=None, in_seconds=None):
    """归一化触发时间为 %Y-%m-%d %H:%M:%S；返回 (ts_str, sleep_seconds)。"""
    now = datetime.now()
    if in_seconds is not None:
        try:
            n = float(in_seconds)
        except (TypeError, ValueError):
            n = 0.0
        n = max(1, min(n, 30 * 86400))
        return ((now + timedelta(seconds=n)).strftime('%Y-%m-%d %H:%M:%S'), round(n, 1))
    if trigger_at:
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                t = datetime.strptime(trigger_at, fmt)
                delta = (t - now).total_seconds()
                return (t.strftime('%Y-%m-%d %H:%M:%S'), max(0.0, round(delta, 1)))
            except ValueError:
                continue
    return (None, None)

def register_wake(instruction, in_seconds=None, trigger_at=None, condition=None, title=None, trigger_type='time', poll_interval=60, timeout_sec=0, timeout_action='silent'):
    """注册一次性唤醒任务。

    trigger_type="time"：到点/给定秒数后由 AiCode 侧后台任务（terminal notify=true 起 sleep）通知 AI；
    trigger_type="condition"：监控条件满足时由后台轮询命令（wake_engine.wake_poll_script 生成）触发。
    poll_interval/timeout_sec/timeout_action 用于 condition 任务：轮询间隔、超时秒（0=不超时）、
    超时行为（silent=不唤醒 / notify=超时也唤醒），并落库供 relaunch_wake 恢复。
    处理完调用 fire_wake 标记已触发（一次性）。
    """
    if not instruction or not str(instruction).strip():
        return {'status': 'blocked', 'reason': 'missing_instruction'}
    trigger_type = trigger_type or 'time'
    sleep_sec = None
    if trigger_type == 'condition':
        if not condition or not str(condition).strip():
            return {'status': 'blocked', 'reason': 'missing_condition', 'detail': 'trigger_type=condition 需给 condition（JSON 描述监控条件）'}
        ts = ''
    else:
        ts, sleep_sec = _parse_trigger(trigger_at=trigger_at, in_seconds=in_seconds)
        if ts is None:
            return {'status': 'blocked', 'reason': 'invalid_trigger', 'detail': '需给 in_seconds 或合法 trigger_at（如 2026-12-11 22:00:00）'}
    now = _pkg()._now()
    conn = _pkg()._conn()
    try:
        cur = conn.execute("INSERT INTO wake_tasks(title, instruction, trigger_at, trigger_type, condition, poll_interval, timeout_sec, timeout_action, status, created_at) VALUES(?,?,?,?,?,?,?,?, 'pending', ?)", (title, str(instruction).strip(), ts, trigger_type, condition, int(poll_interval or 60), int(timeout_sec or 0), str(timeout_action or 'silent'), now))
        task_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    if trigger_type == 'condition':
        launch = '条件轮询命令（AI 用 terminal notify=true 起后台任务；条件满足 exit 1 / 超时 exit 0[silent] 或 exit 1[notify]）'
    elif sleep_sec and sleep_sec > 0:
        launch = f'sleep {int(sleep_sec)}'
    else:
        launch = 'now'
    return {'status': 'ok', 'task_id': task_id, 'title': title, 'instruction': str(instruction).strip(), 'trigger_type': trigger_type, 'trigger_at': ts, 'condition': condition, 'poll_interval': int(poll_interval or 60), 'timeout_sec': int(timeout_sec or 0), 'timeout_action': str(timeout_action or 'silent'), 'sleep_seconds': sleep_sec, 'launch_hint': launch, 'one_shot': True}

def get_wake(task_id):
    """按 id 读唤醒任务；不存在返回 None。"""
    conn = _pkg()._conn()
    try:
        r = conn.execute('SELECT * FROM wake_tasks WHERE id=?', (task_id,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()

def list_wakes(status='pending', limit=50):
    """列唤醒任务（status 过滤 + limit，时间倒序）；status 空=全部。"""
    conn = _pkg()._conn()
    try:
        if status:
            rows = conn.execute('SELECT * FROM wake_tasks WHERE status=? ORDER BY id DESC LIMIT ?', (status, limit)).fetchall()
        else:
            rows = conn.execute('SELECT * FROM wake_tasks ORDER BY id DESC LIMIT ?', (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

def due_wakes():
    """已到触发时间且仍 pending 的一次性任务（AI 启动/轮询时补触发用）。

    每个任务附 launch_hint：可直接照做的恢复动作（time 任务已到期 → 直接 fire；未到期的走 relaunch_wake）。
    """
    now = _pkg()._now()
    conn = _pkg()._conn()
    try:
        rows = conn.execute("SELECT * FROM wake_tasks WHERE status='pending' AND trigger_type='time' AND trigger_at<=? ORDER BY id", (now,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['launch_hint'] = "已到期：直接 fire（sim_trade(action='wake_fire', task_id=%d)）" % d['id']
            out.append(d)
        return out
    finally:
        conn.close()

def relaunch_wake(task_id):
    """为 pending 任务重新生成后台恢复命令（服务端/进程重启后 AI 一键恢复，T23）。

    time 任务：返回剩余 sleep 秒数 + 可粘贴命令（已到点 → sleep 0，AI 直接 fire）；
    condition 任务：按落库的 poll_interval/timeout_sec/timeout_action 重新生成轮询脚本 + python 命令。
    """
    r = get_wake(task_id)
    if not r:
        return {'status': 'blocked', 'reason': 'task_not_found'}
    if r['status'] != 'pending':
        return {'status': 'ok', 'task_id': task_id, 'already': r['status'], 'launch_command': None, 'detail': '非 pending，无需恢复'}
    if r['trigger_type'] == 'condition':
        try:
            cond = json.loads(r['condition']) if isinstance(r['condition'], str) else r['condition']
        except Exception as e:
            return {'status': 'blocked', 'reason': 'invalid_condition', 'detail': str(e)[:120]}
        try:
            from body.external.webui.wake_engine import wake_poll_script
        except Exception:
            from body.external.webui.wake_engine import wake_poll_script
        script = wake_poll_script(task_id, cond, poll_interval=int(r.get('poll_interval') or 60), timeout_sec=float(r.get('timeout_sec') or 0), timeout_action=str(r.get('timeout_action') or 'silent'))
        launch = '/root/monitor-venv/bin/python3 %s' % script
        return {'status': 'ok', 'task_id': task_id, 'trigger_type': 'condition', 'launch_command': launch, 'script_path': script, 'poll_interval': int(r.get('poll_interval') or 60), 'timeout_sec': int(r.get('timeout_sec') or 0), 'timeout_action': str(r.get('timeout_action') or 'silent'), 'condition': r['condition'], 'launch_hint': "terminal action=start、notify=true、command='%s'、title='wake-%d'（条件满足 exit 1→fire；TIMEOUT exit 0[silent] 不 fire）" % (launch, task_id)}
    try:
        t = datetime.strptime(r['trigger_at'], '%Y-%m-%d %H:%M:%S')
        delta = (t - datetime.now()).total_seconds()
    except Exception:
        delta = 0.0
    sleep_sec = max(0.0, round(delta, 1))
    if sleep_sec <= 0:
        hint = "已到点（sleep 0）→ 直接 sim_trade(action='wake_fire', task_id=%d)" % task_id
    else:
        hint = "terminal action=start、notify=true、command='sleep %d'、title='wake-%d'" % (int(sleep_sec), task_id)
    return {'status': 'ok', 'task_id': task_id, 'trigger_type': 'time', 'launch_command': 'sleep %d' % int(sleep_sec), 'sleep_seconds': sleep_sec, 'trigger_at': r['trigger_at'], 'launch_hint': hint}

def _remove_script(task_id):
    """用完销毁：删除 cache/wake/wake_<id>.py 脚本（触发/取消后无残留）。"""
    try:
        from body.external.webui.wake_engine import WAKE_CACHE_DIR
        path = os.path.join(WAKE_CACHE_DIR, "wake_%d.py" % int(task_id))
        if os.path.exists(path):
            os.remove(path)
            log.info("用完销毁 wake_%d 脚本", task_id)
    except Exception:
        pass


def fire_wake(task_id):
    """标记已触发（一次性；幂等：已 fired/cancelled 不再重复触发）。"""
    conn = _pkg()._conn()
    try:
        r = conn.execute('SELECT * FROM wake_tasks WHERE id=?', (task_id,)).fetchone()
        if not r:
            return {'status': 'blocked', 'reason': 'task_not_found'}
        if r['status'] != 'pending':
            return {'status': 'ok', 'task_id': task_id, 'already': r['status']}
        conn.execute("UPDATE wake_tasks SET status='fired', fired_at=? WHERE id=?", (_pkg()._now(), task_id))
        conn.commit()
        # A：AI ack 清滞留——fire 后清 wake_guard 的 _STALLS（条件仍满足不重启的标记），
        # 防「已 fired 但 wake_guard 仍视为滞留」链路卡住。
        try:
            from body.external.webui.wake_guard import _clear_stall
            _clear_stall(task_id)
        except Exception:
            pass
        _remove_script(task_id)  # 用完销毁脚本
        return {'status': 'ok', 'task_id': task_id, 'fired': True}
    finally:
        conn.close()

def cancel_wake(task_id):
    """取消未触发唤醒任务；不存在 blocked(task_not_found)，已非 pending 返回 already。"""
    conn = _pkg()._conn()
    try:
        r = conn.execute('SELECT * FROM wake_tasks WHERE id=?', (task_id,)).fetchone()
        if not r:
            return {'status': 'blocked', 'reason': 'task_not_found'}
        if r['status'] != 'pending':
            return {'status': 'ok', 'task_id': task_id, 'already': r['status']}
        conn.execute("UPDATE wake_tasks SET status='cancelled' WHERE id=?", (task_id,))
        conn.commit()
        _remove_script(task_id)  # 用完销毁脚本
        return {'status': 'ok', 'task_id': task_id, 'cancelled': True}
    finally:
        conn.close()

__all__ = ['_parse_trigger', 'register_wake', 'get_wake', 'list_wakes', 'due_wakes', 'relaunch_wake', 'fire_wake', 'cancel_wake']
