"""慢源失败不覆盖有效缓存（离线、确定性测试）。"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from body.external.webui import deps


def test_prime_blocked_preserves_last_good(monkeypatch):
    deps._slow.clear()
    key = ("test-cache", (), ())
    good = {"status": "ok", "items": [1]}
    deps._prime(key, good)
    old_ts = deps._slow[key]["ts"]
    deps._prime(key, {"status": "blocked", "reason": "upstream"})
    assert deps._slow[key]["data"] == good
    assert deps._slow[key]["ts"] == old_ts
    assert deps._slow[key]["refresh_status"] == "blocked"
    deps._slow.clear()


def test_slow_refresh_blocked_serves_stale_with_metadata(monkeypatch):
    deps._slow.clear()
    key = ("test-cache", (), ())
    deps._slow[key] = {"ts": time.time() - 1000,
                       "data": {"status": "ok", "items": [1]},
                       "refreshing": False}
    monkeypatch.setattr(deps.server_config, "get", lambda *a, **k: 1)
    out = deps.cached_slow("test-cache", lambda: {"status": "blocked", "reason": "403"})
    # First stale read is immediate and an async refresh starts; it must not expose a fabricated success.
    assert out["items"] == [1]
    assert out["cache_meta"]["stale"] is True
    for _ in range(50):
        if not deps._slow[key].get("refreshing"):
            break
        time.sleep(0.01)
    assert deps._slow[key]["data"]["items"] == [1]
    assert deps._slow[key]["refresh_status"] == "blocked"
    deps._slow.clear()
