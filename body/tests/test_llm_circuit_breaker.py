"""LLM 熔断（后端不可用时不反复提）测试。

覆盖 body._shared.agent_base._chat（S1 共享层下沉后统一入口）：
- 后端不可用类失败（429/tpm/超时/连接）耗尽重试 → 设置熔断冷却；
- 冷却期内再次调用 → 直接返回 None（不调、不重试、不反复提）；
- 成功调用 → 解除熔断；
- 非重试性失败（400/401）→ 不熔断（请求/鉴权问题，非后端不可用）。
"""

import time

from body.scheduler import agent_tree as at  # noqa: E402  先导入触发 sys.path（finance_macro 可解析）
from body._shared import agent_base as ab  # noqa: E402


class _Msg:
    def __init__(self, content):
        self.content = content


class _Choice:
    def __init__(self, content):
        self.message = _Msg(content)


class _Resp:
    def __init__(self, content="ok"):
        self.choices = [_Choice(content)]


class _Completions:
    def __init__(self, exc=None, content="ok"):
        self.exc = exc
        self.content = content

    def create(self, **kw):
        if self.exc:
            raise self.exc
        return _Resp(self.content)


class _Chat:
    def __init__(self, completions):
        self.completions = completions


class _FakeClient:
    def __init__(self, completions):
        self.chat = _Chat(completions)


def _reset():
    ab._LLM_BLOCKED_UNTIL = 0.0


# ---------- agent_base._chat ----------
def test_retry_after_headers_seconds_and_http_date(monkeypatch):
    import datetime
    from email.utils import format_datetime

    class _Response:
        headers = {"Retry-After": "42"}

    class _RateLimit(Exception):
        response = _Response()

    assert ab._retry_after_seconds(_RateLimit("429")) == 42.0
    class _DateRateLimit(Exception):
        class response:
            headers = {"Retry-After": format_datetime(
                datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30),
                usegmt=True)}
    delay = ab._retry_after_seconds(_DateRateLimit("429"))
    assert 0 <= delay <= 30


def test_chat_retry_after_obeys_wait_budget(monkeypatch):
    _reset()
    calls = []
    class _Response:
        headers = {"Retry-After": "45"}
    class _RateLimit(Exception):
        response = _Response()
    class _AlwaysLimited:
        def create(self, **kw):
            calls.append(1)
            raise _RateLimit("429 rate limit")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: _FakeClient(_AlwaysLimited()))
    monkeypatch.setattr(ab, "_load_env",
                        lambda: {"API_KEY": "k", "BASE_URL": "https://x", "MODEL": "m"})
    sleeps = []
    monkeypatch.setattr(ab.random, "uniform", lambda *args: 0.0)
    monkeypatch.setattr(ab.time, "sleep", lambda seconds: sleeps.append(seconds))
    assert ab._chat("s", "u", retries=3) is None
    assert len(calls) == 1 and sleeps == []  # Retry-After 超出同步等待预算，不提前重试
    assert ab._last_llm_failure()["kind"] == "rate_limit"
    assert ab._last_llm_failure()["retry_after_sec"] >= 45


def test_chat_backend_fail_sets_breaker(monkeypatch):
    _reset()
    comp = _Completions(exc=Exception("429 instance tpm exhausted"))
    monkeypatch.setattr("openai.OpenAI", lambda **kw: _FakeClient(comp))
    monkeypatch.setattr(ab, "_load_env",
                        lambda: {"API_KEY": "k", "BASE_URL": "https://x", "MODEL": "m"})
    assert ab._chat("s", "u", retries=1) is None
    assert ab._LLM_BLOCKED_UNTIL > time.time()


def test_chat_cooldown_skips_without_calling(monkeypatch):
    _reset()
    ab._LLM_BLOCKED_UNTIL = time.time() + 60
    comp = _Completions(content="ok")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: _FakeClient(comp))
    monkeypatch.setattr(ab, "_load_env",
                        lambda: {"API_KEY": "k", "BASE_URL": "https://x", "MODEL": "m"})
    # 冷却期内：直接 None，不调 OpenAI（completions 不会被触发）
    assert ab._chat("s", "u") is None
    assert ab._LLM_BLOCKED_UNTIL > time.time()


def test_chat_success_resets_breaker(monkeypatch):
    _reset()
    ab._LLM_BLOCKED_UNTIL = time.time() - 1   # 已过冷却期，可调
    comp = _Completions(content="ok")
    monkeypatch.setattr("openai.OpenAI", lambda **kw: _FakeClient(comp))
    monkeypatch.setattr(ab, "_load_env",
                        lambda: {"API_KEY": "k", "BASE_URL": "https://x", "MODEL": "m"})
    assert ab._chat("s", "u") == "ok"
    assert ab._LLM_BLOCKED_UNTIL == 0.0


def test_chat_non_retryable_no_breaker(monkeypatch):
    _reset()
    comp = _Completions(exc=Exception("400 bad request"))
    monkeypatch.setattr("openai.OpenAI", lambda **kw: _FakeClient(comp))
    monkeypatch.setattr(ab, "_load_env",
                        lambda: {"API_KEY": "k", "BASE_URL": "https://x", "MODEL": "m"})
    assert ab._chat("s", "u", retries=1) is None
    # 400 是请求/内容问题，非后端不可用 → 不熔断
    assert ab._LLM_BLOCKED_UNTIL == 0.0
