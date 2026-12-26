"""⑨ LLM 配置（analyzer）测试。

覆盖 analyzer 的 LLM 配置行为：
- call_llm 429/5xx 指数退避重试、400 立即放弃（fail-fast）、耗尽抛 RuntimeError；
- max_tokens 参数（每次调用独立，不记忆上下文；默认读配置）；
- max_threads=0 → 不解析（关 LLM，返回 0，不调 LLM）；
- token_mode=save → 只保留关键词命中（kw_hit>0）新闻；
- token_mode=quota → 日配额花完当天停，次日重置；
- max_threads=1 → 串行处理（行为同现状）。
"""

import sqlite3

from body.analysis import analyzer  # noqa: E402


class _Resp:
    """伪 LLM 响应（curl_cffi 返回对象）。"""

    def __init__(self, code, content="ok"):
        self.status_code = code
        self._content = content

    @property
    def text(self):
        return self._content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


def _fake_post(monkeypatch, statuses):
    """按序返回 statuses 的伪响应，记录调用次数。返回 (fake, calls)。"""
    calls = []

    def fake(url, json=None, headers=None, impersonate=None, timeout=None):
        calls.append(json)
        code = statuses[min(len(calls) - 1, len(statuses) - 1)]
        return _Resp(code)

    monkeypatch.setattr(analyzer.creq, "post", fake)
    return fake, calls


def _patch_env(monkeypatch, base="https://x", key="k", model="m"):
    monkeypatch.setattr(analyzer, "BASE_URL", base)
    monkeypatch.setattr(analyzer, "API_KEY", key)
    monkeypatch.setattr(analyzer, "MODEL", model)


def _patch_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(analyzer.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


# ---------- call_llm：429 重试 / 永久故障 / 耗尽 ----------

def test_call_llm_429_retry_then_ok(monkeypatch):
    _patch_env(monkeypatch)
    sleeps = _patch_sleep(monkeypatch)
    _, calls = _fake_post(monkeypatch, [429, 200])
    out = analyzer.call_llm("标题", 0.1, "XAU 1d=+1%")
    assert out == "ok"
    assert len(calls) == 2                      # 429 后重试一次成功
    assert sleeps and sleeps[0] > 0             # 指数退避首段 > 0
    assert calls[0]["max_tokens"] > 0


def test_call_llm_400_fail_fast(monkeypatch):
    _patch_env(monkeypatch)
    _patch_sleep(monkeypatch)
    _, calls = _fake_post(monkeypatch, [400])
    try:
        analyzer.call_llm("标题", None, "")
        assert False, "400 应抛 RuntimeError"
    except RuntimeError as e:
        assert "400" in str(e)
    assert len(calls) == 1                      # 永久故障不重试


def test_call_llm_retry_exhausted(monkeypatch):
    _patch_env(monkeypatch)
    sleeps = _patch_sleep(monkeypatch)
    _, calls = _fake_post(monkeypatch, [429, 429, 429, 429])
    try:
        analyzer.call_llm("标题", 0.2, "")
        assert False, "429 耗尽应抛 RuntimeError"
    except RuntimeError as e:
        assert "重试" in str(e)
    assert len(calls) == 4                      # 初始 + max_retry(3) 次重试
    assert len(sleeps) == 3                     # 退避 3 次


def test_call_llm_uses_config_max_tokens(monkeypatch):
    _patch_env(monkeypatch)
    _patch_sleep(monkeypatch)
    _, calls = _fake_post(monkeypatch, [200])
    monkeypatch.setattr(analyzer, "_max_tokens", lambda: 9999)
    analyzer.call_llm("标题", 0.1, "")
    assert calls[0]["max_tokens"] == 9999        # 读配置（每次独立，不记忆上下文）


def test_call_llm_explicit_max_tokens(monkeypatch):
    _patch_env(monkeypatch)
    _patch_sleep(monkeypatch)
    _, calls = _fake_post(monkeypatch, [200])
    analyzer.call_llm("标题", 0.1, "", max_tokens=1234)
    assert calls[0]["max_tokens"] == 1234


# ---------- max_threads=0：不解析 ----------

def test_max_threads_zero_skips_llm(monkeypatch):
    _patch_env(monkeypatch)
    conn = sqlite3.connect(":memory:")
    monkeypatch.setattr(analyzer, "get_conn", lambda db_path=None: conn)
    monkeypatch.setattr(analyzer, "fetch_pending",
                        lambda c, limit=None: [(1, "测试新闻", None)])
    monkeypatch.setattr(analyzer, "_max_threads", lambda: 0)
    calls = []
    monkeypatch.setattr(analyzer, "call_llm",
                        lambda *a, **k: calls.append(a) or "ok")
    assert analyzer.analyze_pending(":memory:") == 0
    assert calls == []                          # 未调 LLM（新闻仅入库不分析）


# ---------- token_mode=save：只保留关键词命中 ----------

def test_token_mode_save_filters_keywords():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE news (id INTEGER PRIMARY KEY, kw_hit INTEGER DEFAULT 0)")
    conn.executemany("INSERT INTO news(id, kw_hit) VALUES (?,?)",
                     [(1, 1), (2, 0), (3, 1)])
    pending = [(1, "a", None), (2, "b", None), (3, "c", None)]
    out = analyzer._filter_save(conn, pending)
    assert [r[0] for r in out] == [1, 3]        # 只保留 kw_hit>0


# ---------- token_mode=quota：日配额花完当天停，次日重置 ----------

def test_quota_add_and_exhaust(monkeypatch):
    monkeypatch.setattr(analyzer, "_quota_state", {"date": None, "used": 0})
    monkeypatch.setattr(analyzer, "_daily_quota", lambda: 100)
    assert analyzer._quota_used() == 0
    analyzer._quota_add(60)
    analyzer._quota_add(60)
    assert analyzer._quota_used() == 120        # 已超配额


def test_quota_resets_next_day(monkeypatch):
    monkeypatch.setattr(analyzer, "_quota_state", {"date": None, "used": 0})
    # 模拟前一天已用满
    monkeypatch.setattr(analyzer, "_quota_state",
                        {"date": "2000-01-01", "used": 999999})
    monkeypatch.setattr(analyzer, "_daily_quota", lambda: 100)
    assert analyzer._quota_used() == 0          # 新的一天重置


# ---------- max_threads=1：串行（行为同现状） ----------

def test_run_parallel_threads_one_serial(monkeypatch):
    """max_threads=1：动态窗口=1，逐条处理（串行），完成计数正确。"""
    monkeypatch.setattr(analyzer, "_call_and_parse",
                        lambda item, mt: ({"magnitude": 0, "core_event": "e", "direction": "neutral",
                                           "affected_assets": ["XAU"], "reasoning": "r"}, 10))
    monkeypatch.setattr(analyzer, "mark_seen", lambda *a, **k: None)
    conn = sqlite3.connect(":memory:")
    items = [(1, "t1", None), (2, "t2", None), (3, "t3", None)]
    done, pushed = analyzer._run_parallel(conn, items, "", 6144, 1, "full")
    assert done == 3 and pushed == 0            # 全部处理，无高影响推送
