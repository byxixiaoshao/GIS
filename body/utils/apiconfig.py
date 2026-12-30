"""统一数据源 / API 配置加载器。

从工作区根 api.yml 读取所有外部数据源配置，供各引擎模块取用。
- get(source, field, default="")：读某源某字段，取不到返回 default。
- key 类字段为空表示「未配置」，调用方据此跳过需认证的请求（不发网络）。
- 兼容回退：api.yml 缺失或某字段为空时，回落到同名环境变量（便于临时覆盖 / 迁移期过渡）。
- 带进程内缓存：api.yml 只在首次访问时读盘。
"""
import os

import yaml

# 代码位于工作区根下一级子目录 body/utils/，api.yml 在工作区根（dirname×3 → /root/workspace）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(ROOT, "api.yml")

_cache = None
_mtime = None


def _load():
    """读并解析 api.yml（mtime 缓存，改文件即热生效，无需重启进程）。

    文件缺失或非法时返回空 dict。
    """
    global _cache, _mtime
    try:
        mt = os.path.getmtime(CONFIG_PATH)
    except OSError:
        return {}
    if _cache is not None and mt == _mtime:
        return _cache
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except Exception:
        return _cache or {}
    _cache = cfg if isinstance(cfg, dict) else {}
    _mtime = mt
    return _cache


def get(source, field, default=""):
    """读 [source].field；yml 为空/缺失时回落环境变量 <SOURCE>_<FIELD>，再回落 default。"""
    sec = _load().get(source)
    val = sec.get(field) if isinstance(sec, dict) else None
    if val is None or (isinstance(val, str) and not val.strip()):
        val = os.environ.get(f"{source}_{field}".upper(), default)
    if val is None:
        return default
    return val.strip() if isinstance(val, str) else val


def enabled(source, default=True):
    """某源是否启用（[source].enabled，缺省 true）。false 则调用方应整体跳过该源。"""
    return bool(get(source, "enabled", default))


def reload():
    """清缓存，强制下次访问重新读盘（测试 / 热更新用）。"""
    global _cache, _mtime
    _cache = None
    _mtime = None
