"""统一日志模块（S1 共享层）。

决策部需求（2026-12-26 任务②）：
- setup_logging(name, level, log_file, console)：统一格式 + RotatingFileHandler，幂等。
- get_logger(name)：logging.getLogger(f"gis.{name}")（统一命名空间 gis.）。
- config.yml 增加 logging.level / logging.file.max_bytes / logging.file.backup_count。

统一格式（含毫秒）：
    2026-12-26 21:00:00.123 [INFO] gis.news_engine - 消息正文

设计约束：
- 自包含：直接读 config.yml（不 import body.external.webui，避免 _shared→webui 循环，
  符合 _shared/__init__.py「不 import monitor 域」的约定）。
- 幂等：重复 setup_logging 不重复加 handler（以 logger.handlers 是否已存在判断）。
- propagate=False：gis.* 日志不冒泡到 root，避免与各模块残留 basicConfig 冲突。
- 不破坏 start_all.sh 的 nohup 兜底：nohup 仍重定向到 logs/<name>.log（进程级），
  Python logging 亦写 logs/<name>.log；两者并存，格式可区分。
- RotatingFileHandler 与 PRoot 冲突时降级 FileHandler。
"""

import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

# 统一格式：asctime（含毫秒，点分隔） [级别] gis.<name> - 消息
_FMT = "%(asctime)s [%(levelname)s] %(name)s - %(message)s"

# 默认配置（可被 config.yml [logging] 覆盖）
_DEFAULT_LEVEL = logging.INFO
_DEFAULT_MAX_BYTES = 10 * 1024 * 1024   # 10MB
_DEFAULT_BACKUP_COUNT = 5


class _GisFormatter(logging.Formatter):
    """带毫秒的 asctime（YYYY-MM-DD HH:MM:SS.mmm），点分隔（决策部格式）。"""

    def formatTime(self, record, datefmt=None):
        s = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        return "%s.%03d" % (s, record.msecs)


def _workspace():
    """工作区根目录：body/_shared/logger.py → dirname×3 = <workspace>/。"""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _config_path():
    return os.path.join(_workspace(), "config.yml")


def _config_get(path, default):
    """从 config.yml 读取点路径值（轻量、无 server_config 依赖，失败回退 default）。"""
    try:
        import yaml
        with open(_config_path(), encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        cur = data
        for seg in str(path).split("."):
            if not isinstance(cur, dict) or seg not in cur:
                return default
            cur = cur[seg]
        return cur if cur is not None else default
    except Exception:
        return default


def _cfg_level():
    lvl = _config_get("logging.level", "INFO")
    if isinstance(lvl, int):
        return lvl
    return getattr(logging, str(lvl).upper(), _DEFAULT_LEVEL)


def _cfg_max_bytes():
    try:
        return int(_config_get("logging.file.max_bytes", _DEFAULT_MAX_BYTES))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_BYTES


def _cfg_backup_count():
    try:
        return int(_config_get("logging.file.backup_count", _DEFAULT_BACKUP_COUNT))
    except (TypeError, ValueError):
        return _DEFAULT_BACKUP_COUNT


def _log_dir():
    d = os.path.join(_workspace(), "logs")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def setup_logging(name, level=None, log_file=None, console=True):
    """配置统一 logger gis.<name>（幂等）：RotatingFileHandler(logs/<name>.log) + 可选控制台。

    - level：日志级别（默认取 config.yml logging.level，缺省 INFO）。
    - log_file：文件路径（默认 logs/<name>.log）。
    - console：是否同时输出到 stderr（默认 True）。
    重复调用不会重复添加 handler（以 gis.<name> 是否已有 handler 判断）。
    """
    if level is None:
        level = _cfg_level()
    lg = logging.getLogger("gis.%s" % name)
    if lg.handlers:
        # 幂等：已有 handler 视为已配置，不重复加。
        return lg

    lg.setLevel(level)
    formatter = _GisFormatter(_FMT)

    # 文件 handler：RotatingFileHandler（PRoot 冲突时降级 FileHandler）。
    if log_file is None:
        log_file = os.path.join(_log_dir(), "%s.log" % name)
    try:
        fh = RotatingFileHandler(
            log_file,
            maxBytes=_cfg_max_bytes(),
            backupCount=_cfg_backup_count(),
            encoding="utf-8",
        )
    except Exception:
        # PRoot 下 RotatingFileHandler 可能因 rename/统计失败；降级普通 FileHandler。
        fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(level)
    fh.setFormatter(formatter)
    lg.addHandler(fh)

    if console:
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(level)
        ch.setFormatter(formatter)
        lg.addHandler(ch)

    # 不冒泡到 root：避免与其它模块残留 basicConfig 冲突（grep 到的 4 处未改造）。
    lg.propagate = False
    return lg


def get_logger(name):
    """返回 gis.<name> logger（首次调用自动按默认配置 setup，后续幂等）。"""
    lg = logging.getLogger("gis.%s" % name)
    if not lg.handlers:
        setup_logging(name)
    return lg
