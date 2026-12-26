"""WebUI 服务端活动抓取注册表：topbar「服务端正在抓取」状态指示用。

守护进程（news_engine/analyzer/stock_engine/fund_engine）为独立进程，不在此表内；
本表只反映 FastAPI 服务进程内的抓取任务（tools_api 慢源 / 后台采集入库）。
线程安全（Lock），start/finish 成对调用；task 为装饰器，异常也保证 finish。
"""
import threading
import time

_lock = threading.Lock()
_active = {}  # name -> since_ts (float)


def start(name):
    with _lock:
        _active[name] = time.time()


def finish(name):
    with _lock:
        _active.pop(name, None)


def snapshot():
    """返回当前活动抓取任务 [{name, since, age}]，按名称排序。"""
    with _lock:
        now = time.time()
        return [{"name": n, "since": int(s), "age": int(now - s)}
                for n, s in sorted(_active.items())]


def task(name):
    """装饰器：进入函数注册「正在抓取 name」，退出注销（异常也注销）。"""
    import functools

    def deco(fn):
        """装饰器：记录函数开始/结束耗时（name）。"""
        @functools.wraps(fn)
        def wrapper(*a, **k):
            start(name)
            try:
                return fn(*a, **k)
            finally:
                finish(name)
        return wrapper
    return deco
