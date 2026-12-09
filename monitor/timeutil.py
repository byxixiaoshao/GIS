"""时间规范化工具：全项目统一「本地时区 naive 'YYYY-MM-DD HH:MM:SS'」口径。

背景：各引擎此前混写三种口径——
  1) 写入端 datetime.now().isoformat()（本地 + 'T' 分隔）
  2) RSS/接口原始时间串（RFC2822 GMT / ISO-Z / 毫秒时间戳，多为 UTC）
  3) SQLite 过滤端 datetime('now')（UTC + 空格分隔）
三者直接字符串比较导致时间窗过滤漂移 8 小时、排序错乱、清理失效。
约定：写入端统一走 norm_local()，SQL 过滤统一用 datetime('now','localtime',…)。
"""
import datetime
import re
from email.utils import parsedate_to_datetime

_FMT = "%Y-%m-%d %H:%M:%S"


def now_local():
    """当前本地时间，目标口径字符串。"""
    return datetime.datetime.now().strftime(_FMT)


def norm_local(s, default=None):
    """把任意常见时间串转成 naive 本地 'YYYY-MM-DD HH:MM:SS'；失败返回 default。

    支持：目标格式（原样归一）、RFC2822（含 GMT/EST 等时区，转本地）、
    ISO8601（含 Z / +08:00，转本地）、'%Y年%m月%d日 %H:%M'、10/13 位时间戳。
    """
    s = str(s or "").strip()
    if not s:
        return default
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?", s):
        return s if len(s) == 19 else s + ":00"
    try:  # RFC2822：RSS/邮件头；无时区按 UTC 处理再转本地
        dt = parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.astimezone().strftime(_FMT)
    except (TypeError, ValueError):
        pass
    for f in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S",
              "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
              "%Y-%m-%d", "%Y年%m月%d日 %H:%M"):
        try:
            dt = datetime.datetime.strptime(s, f)
        except ValueError:
            continue
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime(_FMT)
    if re.fullmatch(r"\d{13}", s):  # 毫秒时间戳（政府网 pubtime 等）
        return datetime.datetime.fromtimestamp(int(s) / 1000).strftime(_FMT)
    if re.fullmatch(r"\d{10}", s):
        return datetime.datetime.fromtimestamp(int(s)).strftime(_FMT)
    return default


def cut_hours(hours):
    """SQLite 时间窗参数，配合 datetime('now','localtime',?) 使用。"""
    return "-%d hours" % int(hours)


def cut_days(days):
    return "-%d days" % int(days)
