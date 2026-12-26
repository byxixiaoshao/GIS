"""HTTP 客户端：UA + 超时 + 重试 + 编码容错（官方源反爬/GBK 兼容）。"""
import re
import time

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
DEFAULT_TIMEOUT = 20


def get(url, headers=None, timeout=DEFAULT_TIMEOUT, retries=2, sleep=1.0, **kw):
    """GET 返回 requests.Response；失败返回 None（不抛，调用方判 blocked）。"""
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    for i in range(retries + 1):
        try:
            r = requests.get(url, headers=h, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            if r.status_code in (403, 429):
                time.sleep(sleep * (i + 1))
                continue
            return r
        except Exception:
            time.sleep(sleep * (i + 1))
    return None


def text_of(resp):
    """响应体转文本（编码容错：声明编码或 GBK 回退）。"""
    if resp is None:
        return ""
    try:
        if resp.encoding and resp.encoding.lower() not in ("iso-8859-1",):
            return resp.text
    except Exception:
        pass
    try:
        return resp.content.decode(resp.apparent_encoding or "utf-8", errors="replace")
    except Exception:
        return resp.content.decode("utf-8", errors="replace")


def extract_links(html, base_url, patterns=None):
    """提取 (href, text) 链接；patterns 为 href 正则过滤列表。"""
    out = []
    for m in re.finditer(r'href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.S):
        href, text = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        if href.startswith("/"):
            from urllib.parse import urljoin
            href = urljoin(base_url, href)
        if patterns and not any(re.search(p, href) for p in patterns):
            continue
        if text:
            out.append((href, text))
    return out
