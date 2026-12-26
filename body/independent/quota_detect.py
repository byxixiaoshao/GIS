"""HTTP 配额/限流识别（从同花顺 marketdb/quota.py 提取，通用化）。

识别"日配额用尽 / 限流"的响应，暴露给调用方决定——而不是无脑重试。
原项目：429 + code=4001 + message 前缀 "User quota exceeded: daily_limited"。
本模块把"配额错误"判定参数化（错误码/消息前缀可配），去同花顺专属依赖。
"""
from __future__ import annotations

from typing import Any

import requests


def quota_error_code(response: requests.Response, *,
                      error_code: int = 4001,
                      message_prefix: str = "User quota exceeded") -> dict | None:
    """若响应是配额错误（429 + 指定错误码 + 消息前缀），返回 body，否则 None。

    用于调用方识别"今天配额用完"→ 应停止（不是无限重试）。
    """
    if getattr(response, "status_code", None) == 429:
        try:
            body = response.json()
        except ValueError:
            return None
        if (isinstance(body, dict)
                and body.get("code") == error_code
                and isinstance(body.get("message"), str)
                and body["message"].partition(";")[0].startswith(message_prefix)):
            return body
    return None


def daily_limit_reached(body: dict | None) -> bool:
    """body 是否为"日配额用尽"（用于 200 与 429 两种响应）。"""
    if not isinstance(body, dict):
        return False
    msg = body.get("message")
    return (
        body.get("code") == 4001
        and isinstance(msg, str)
        and msg.partition(";")[0] == "User quota exceeded: daily_limited"
    )


def is_rate_limited(response: requests.Response) -> bool:
    """通用限流判断：HTTP 429。"""
    return getattr(response, "status_code", None) == 429
