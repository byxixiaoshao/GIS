"""wake_guard 守护测试（optimization D-2/B-6）。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "external", "webui"))


def test_ps_running_excludes_self():
    import wake_guard as wg
    # 自身（wake_guard）应排除（守护脚本不含 wake_guard 自身）。
    assert wg._ps_running("wake_guard.py") is False


def test_note_stall_records_and_clears():
    import wake_guard as wg
    wg._STALLS.clear()
    wg._note_stall(999, {"actual": True})
    assert 999 in wg._STALLS
    wg._clear_stall(999)
    assert 999 not in wg._STALLS


def test_note_stall_alert_after_timeout():
    import time
    import wake_guard as wg
    wg._STALLS.clear()
    wg._note_stall(998, {"actual": True})
    # 人为把首现时间提前到超时阈值之外 → 再调应打告警（不抛异常）
    wg._STALLS[998] = time.time() - wg._STALL_ALERT_SEC - 1
    wg._note_stall(998, {"actual": True})
    assert 998 in wg._STALLS


def test_check_wakes_skips_time_tasks():
    import wake_guard as wg
    # 无 pending（真实环境可能有），仅验证不抛异常
    try:
        wg._check_wakes()
    except Exception as e:
        assert False, "check_wakes 不应抛异常: %s" % e
