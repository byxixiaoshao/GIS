#!/usr/bin/env python3
"""net.py — 统一 HTTP 层（T36②）。

curl_cffi(impersonate=chrome) + HTTP/HTTPS 双等级调用 + 429 退避 + 健康登记。

- dual(url, https_first)：生成 [https, http]（或反向）变体，供「https 不通回退 http /
  http 快而 https 被 reset」的源做兼容性兜底；
- get(url_or_urls, ...)：按序尝试 URL 列表，每 URL 指数退避重试，429 尊重 Retry-After；
  成功登记 source_health ok，失败登记原因并抛最后一次异常（429 抛 HttpTooManyRequests）。

纯 typed code、确定性；source_key 缺省则不登记健康（尽力而为，不影响结果）。

数据流：URL → dual 双等级变体（https/http 按 https_first 排序）→ 按序尝试、
  每 URL 指数退避（0.5s×attempt）→ 429 尊重 Retry-After（封顶 5s）→
  成功登记 source_key ok 并返回响应；全失败抛最后一次异常（429 抛 HttpTooManyRequests）。
"""
import logging
import time

log = logging.getLogger(__name__)

try:
    from curl_cffi import requests as creq
    _CURL = True
except Exception:  # pragma: no cover - 缺依赖时让调用方捕获 RuntimeError
    creq = None
    _CURL = False


class HttpTooManyRequests(Exception):
    """HTTP 429 限流（带可选的 Retry-After 秒数）。"""

    def __init__(self, retry_after=None):
        self.retry_after = retry_after
        super().__init__("HTTP 429 限流")


def _source_health():
    """懒加载 source_health 模块（失败返回 None，调用方按无健康登记处理）。"""
    try:
        from body.external.webui import source_health as sh
        return sh
    except Exception:
        return None


def dual(url, https_first=True):
    """给定 URL（可带或不带协议），返回去重保序的 [https, http] 双等级变体。

    https_first=True：https 优先、http 回退（默认，适配 https 强依赖源）；
    https_first=False：http 优先、https 回退（适配 http 快、https 被 reset 的源）。
    无协议前缀的 URL 按 https 优先补全。空 URL 返回 []。
    """
    u = str(url or "").strip()
    if not u:
        return []
    if u.startswith("http://"):
        https, http = "https://" + u[len("http://"):], u
    elif u.startswith("https://"):
        https, http = u, "http://" + u[len("https://"):]
    else:
        https, http = "https://" + u, "http://" + u
    return [https, http] if https_first else [http, https]


def _parse_retry_after(r):
    """解析 429 响应头 Retry-After（秒数）；无/非法返回 None（按默认 1.0s 退避）。"""
    try:
        ra = r.headers.get("Retry-After") if hasattr(r, "headers") else None
        if ra:
            return float(ra)
    except Exception:
        pass
    return None


def get(url_or_urls, headers=None, timeout=10, source_key=None,
        retries=2, https_first=True):
    """按序尝试 URL（或 URL 列表），返回 curl_cffi 响应对象。

    - 传入单个带协议的 URL 时自动补双等级变体（兼容性兜底）；
    - 每个 URL 最多尝试 retries+1 次，429 指数退避（尊重 Retry-After），
      非 429 的 4xx/5xx 记失败后换下一 URL；
    - 成功登记 source_key ok 并返回响应；全失败抛最后一次异常
      （429 抛 HttpTooManyRequests；无可用 URL 抛 RuntimeError）。
    """
    if not _CURL:
        raise RuntimeError("curl_cffi 不可用")
    if isinstance(url_or_urls, str):
        urls = dual(url_or_urls, https_first=https_first)
    else:
        urls = list(url_or_urls or [])
        if len(urls) == 1 and "://" in str(urls[0]):
            urls = dual(urls[0], https_first=https_first)
    sh = _source_health()
    last = None
    for url in urls:
        attempt = 0
        while attempt <= retries:
            attempt += 1
            try:
                r = creq.get(url, headers=headers, impersonate="chrome", timeout=timeout)
            except Exception as e:
                last = e
                if sh and source_key:
                    sh.record(source_key, False, "HTTP 请求失败: %s" % type(e).__name__)
                if attempt > retries:
                    break
                time.sleep(0.5 * attempt)
                continue
            sc = getattr(r, "status_code", None)
            if sc == 429:
                retry_after = _parse_retry_after(r)
                last = HttpTooManyRequests(retry_after)
                if sh and source_key:
                    sh.record(source_key, False, "HTTP 429 限流")
                if attempt > retries:
                    break
                time.sleep(min((retry_after or 1.0), 5.0))
                continue
            if sc and sc >= 400:
                last = RuntimeError("HTTP %s" % sc)
                if sh and source_key:
                    sh.record(source_key, False, "HTTP %s" % sc)
                # 4xx 不会因重试变化，直接换下一协议等级（https↔http）
                break
            if sh and source_key:
                sh.record(source_key, True, "")
            return r
    if isinstance(last, HttpTooManyRequests):
        raise last
    raise last or RuntimeError("无可用 URL")
