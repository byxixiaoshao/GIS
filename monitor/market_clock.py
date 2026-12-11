# -*- coding: utf-8 -*-
"""市场开闭市时钟（纯计算，供模拟盘判断真实交易时段）。

按标的映射到具体市场（A股/美股/期货·黄金/现货金/外汇），依据该市场的本地
时段、周末与节假日判定当前是否可交易。用于：
  - trade_engine：闭市拒绝开/平仓（reason=market_closed）；
  - webapp：面板显示各市场开闭市状态条；
  - agent_tree：把行情状态喂给决策 LLM，让其像真实市场一样"等开盘/换标的"。

设计要点：
  - 时区优先用 zoneinfo（America/New_York 等，自动处理美股夏令时）；tzdata 缺失
    时回退到固定 UTC 偏移 + 确定性 DST 规则，不依赖容器本地时区。
  - 节假日内置主流休市日（截止 2026）；未覆盖的日期 fail-open（不误杀，仅按
    周末+时段判定），因无实时交易日历源。
  - 未知标的 fail-open 放行，避免误伤真实可交易品种。
"""
from __future__ import annotations

import calendar
import logging
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

# ---------------- 市场标识 ----------------
M_CN_EQUITY = "cn_equity"    # A股 / 场内基金ETF（上交所·深交所）
M_US_EQUITY = "us_equity"    # 美股（纳斯达克/纽交所，含盘前盘后）
M_FUTURES = "futures"        # COMEX/CME 期货（近24h电子盘 + 结算暂停）
M_SPOT = "spot"              # 现货金/伦敦金
M_FX = "fx"                  # 外汇（近24×5）

_MARKET_LABEL = {
    M_CN_EQUITY: "A股", M_US_EQUITY: "美股", M_FUTURES: "期货",
    M_SPOT: "现货金", M_FX: "外汇",
}

_FUTURES = {"GC=F", "CL=F", "BZ=F"}
_SPOT = {"XAUUSD=X"}
_CN_PREFIX = ("SH", "SZ")    # 标的大写后 A股/场内基金 前缀（sh600519→SH600519）


def market_of(symbol):
    """标的 → 市场标识；未知返回 None（调用方 fail-open）。"""
    s = str(symbol or "").strip().upper()
    if not s:
        return None
    if s in _SPOT:
        return M_SPOT
    if s in _FUTURES:
        return M_FUTURES
    if s.endswith("=X"):
        return M_FX
    if s.startswith(_CN_PREFIX):
        return M_CN_EQUITY
    if s.endswith("=F"):
        return M_FUTURES
    # 纯字母代码（AAPL/NVDA/SPY…）视为美股；A股裸数字代码归 A股
    if s.isalpha():
        return M_US_EQUITY
    if s.isdigit():
        return M_CN_EQUITY
    return None


# ---------------- 时区（zoneinfo 优先，固定偏移+DST 规则兜底） ----------------
def _nth_weekday_utc(year, month, weekday, n):
    """某月第 n 个 weekday(0=周一) 的 UTC 日期。"""
    d = datetime(year, month, 1, tzinfo=timezone.utc)
    offset = (weekday - d.weekday()) % 7
    return (d + timedelta(days=offset + 7 * (n - 1))).date()


def _last_weekday_utc(year, month, weekday):
    """某月最后一个 weekday 的 UTC 日期。"""
    last = calendar.monthrange(year, month)[1]
    d = datetime(year, month, last, tzinfo=timezone.utc)
    offset = (d.weekday() - weekday) % 7
    return (d - timedelta(days=offset)).date()


try:
    from zoneinfo import ZoneInfo  # Python 3.9+；依赖系统 tzdata
    _TZ = {
        "cn": ZoneInfo("Asia/Shanghai"),
        "us": ZoneInfo("America/New_York"),
        "uk": ZoneInfo("Europe/London"),
    }
    _TZ_MODE = "zoneinfo"
except Exception as e:  # tzdata 缺失 → 确定性 DST 规则兜底
    log.warning("zoneinfo 不可用（%s），回退固定 UTC 偏移+DST 规则", e)
    _TZ_MODE = "fixed"
    _FIXED = {"cn": 8, "uk": 0}


def _us_dst_active(d_utc):
    """北美夏令时：3月第2个周日 02:00 起，11月第1个周日 02:00 止。"""
    start = _nth_weekday_utc(d_utc.year, 3, 6, 2)   # 6=周日
    end = _nth_weekday_utc(d_utc.year, 11, 6, 1)
    return start <= d_utc.date() < end


def _us_offset_hours(d_utc):
    return -4 if _us_dst_active(d_utc) else -5


def _local_now(tz_key, now_utc):
    if _TZ_MODE == "zoneinfo":
        return now_utc.astimezone(_TZ[tz_key])
    if tz_key == "us":
        off = _us_offset_hours(now_utc)
    else:
        off = _FIXED[tz_key]
    return (now_utc + timedelta(hours=off)).replace(tzinfo=timezone(timedelta(hours=off)))


# ---------------- 节假日（内置主流休市日，截止 2026） ----------------
def _us_holidays(year):
    """美股休市日（固定日遇周末顺延至周一）。"""
    def obs(m, d):
        dt = datetime(year, m, d).date()
        if dt.weekday() == 5:      # 周六 → 周五提前休（近似为当日休）
            return dt
        if dt.weekday() == 6:      # 周日 → 周一补休
            return dt + timedelta(days=1)
        return dt
    days = {obs(1, 1),                                   # 元旦
            _nth_weekday_utc(year, 1, 0, 3),             # MLK 1月第3个周一
            _nth_weekday_utc(year, 2, 0, 3),             # 总统日 2月第3个周一
            _last_weekday_utc(year, 5, 0),               # 阵亡将士 5月最后周一
            obs(6, 19),                                  # 六月节
            obs(7, 4),                                   # 独立日
            _nth_weekday_utc(year, 9, 0, 1),             # 劳动节 9月第1个周一
            _nth_weekday_utc(year, 11, 3, 4),            # 感恩节 11月第4个周四
            obs(12, 25)}                                 # 圣诞节
    # 耶稣受难日 = 复活节前2天（匿名算法求复活节）
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    days.add(datetime(year, month, day).date() - timedelta(days=2))
    return days


def _cn_holidays(year):
    """A股休市日（含调休放假日；国务院次年才公布，未覆盖年份按周末+时段判定）。"""
    d = lambda m, *days: {datetime(year, m, x).date() for x in days}
    days = set()
    days |= d(1, 1, 2, 3)                                   # 元旦
    if year == 2025:
        days |= d(1, 28, 29, 30, 31) | d(2, 1, 2, 3, 4)     # 春节
        days |= d(4, 4)                                      # 清明
        days |= d(5, 1, 2, 5)                                # 劳动节(含调休)
        days |= d(5, 31) | d(6, 2)                           # 端午
        days |= d(10, 1, 2, 3, 6, 7, 8)                      # 中秋+国庆
    if year == 2026:
        days |= d(2, 16, 17, 18, 19, 20)                     # 春节(2/17 除夕前后)
        days |= d(4, 6)                                      # 清明(4/5 周日顺延)
        days |= d(5, 1)                                      # 劳动节
        days |= d(6, 19)                                     # 端午
        days |= d(9, 25)                                     # 中秋
        days |= d(10, 1, 2, 5, 6, 7)                         # 国庆(含调休)
    return days


# ---------------- 时段判定 ----------------
# 各市场每日“开盘/重开”时刻（本地分钟）；A股含下午盘，期货/现货/外汇为每日重开
_SESSION_STARTS = {
    M_CN_EQUITY: [9 * 60 + 30, 13 * 60],
    M_US_EQUITY: [9 * 60 + 30],
    M_FUTURES: [18 * 60],
    M_SPOT: [17 * 60],
    M_FX: [17 * 60],
}


def _fmt_gap(minutes):
    if minutes < 60:
        return "约 %d 分钟后开盘" % minutes
    if minutes < 60 * 24:
        return "约 %.1f 小时后开盘" % (minutes / 60.0)
    return "约 %.1f 天后开盘" % (minutes / 1440.0)


def _is_trading_day(market, d):
    """该本地日是否为交易日（用于 next-open 扫描；24×5 周六全休、周日傍晚开）。"""
    if market in (M_CN_EQUITY, M_US_EQUITY):
        if d.weekday() >= 5:
            return False
        hol = _cn_holidays(d.year) if market == M_CN_EQUITY else _us_holidays(d.year)
        return d.date() not in hol
    # 24×5：周一至周日均为交易日（周六除外，周五收盘后到周日傍晚为周末休）
    return d.weekday() != 5


def _next_open_gap(market, ld):
    """距下次开盘的分钟数；已开市或无法确定返回 None。"""
    cur = ld.hour * 60 + ld.minute
    starts = _SESSION_STARTS[market]
    for day_off in range(0, 8):
        d = ld + timedelta(days=day_off)
        if not _is_trading_day(market, d):
            continue
        # 24×5 周日：仅傍晚开盘，其它时刻(当天)视作未到开盘
        for sm in starts:
            if day_off == 0 and sm <= cur:
                continue
            return day_off * 1440 + (sm - cur)
    return None


def _market_open(market, ld):
    """给定市场本地 datetime，返回 (is_open, session_code, extended)。"""
    wd = ld.weekday()
    minutes = ld.hour * 60 + ld.minute
    if market == M_CN_EQUITY:
        if wd >= 5:
            return False, "weekend", False
        if ld.date() in _cn_holidays(ld.year):
            return False, "holiday", False
        if 9 * 60 + 30 <= minutes < 11 * 60 + 30:
            return True, "open", False
        if 13 * 60 <= minutes < 15 * 60:
            return True, "open", False
        if 11 * 60 + 30 <= minutes < 13 * 60:
            return False, "lunch", False
        return False, "closed", False

    if market == M_US_EQUITY:
        if wd >= 5:
            return False, "weekend", False
        if ld.date() in _us_holidays(ld.year):
            return False, "holiday", False
        if 9 * 60 + 30 <= minutes < 16 * 60:
            return True, "open", False
        if 4 * 60 <= minutes < 9 * 60 + 30:
            return True, "pre_market", True
        if 16 * 60 <= minutes < 20 * 60:
            return True, "after_hours", True
        return False, "closed", False

    # 期货/现货/外汇：近24h连续；周五17:00 ET 收盘→周日傍晚重开；期货工作日17:00-18:00结算暂停
    if market in (M_FUTURES, M_SPOT, M_FX):
        sun_open = 18 * 60 if market == M_FUTURES else 17 * 60
        if (wd == 4 and minutes >= 17 * 60) or wd == 5 or (wd == 6 and minutes < sun_open):
            return False, "weekend", False
        if market == M_FUTURES and wd < 5 and 17 * 60 <= minutes < 18 * 60:
            return False, "break", False
        return True, "open", False
    return True, "open", False


# 状态缓存（30s TTL），避免面板/决策链高频重算
_CACHE = {}
_CACHE_TTL = 30


def get_session(symbol, market=None, now_utc=None):
    """返回当前交易时段状态。

    :returns: dict(market, market_label, session, is_open, allow, label,
                    extended_hours, detail, next_open_minutes, next_open_label)
              allow=False 时交易会被 trade_engine 以 market_closed 拒绝。
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    cache_key = (str(symbol or "").upper(), round(now_utc.timestamp() / _CACHE_TTL))
    hit = _CACHE.get(cache_key)
    if hit:
        return hit

    mk = market or market_of(symbol)
    base = {"market": mk, "market_label": _MARKET_LABEL.get(mk, str(symbol or "")),
            "extended_hours": False, "next_open_minutes": None, "next_open_label": None}
    if mk is None:
        res = dict(base, session="unknown", is_open=True, allow=True,
                   label="未知市场（放行）", detail={"note": "未知标的，fail-open 放行"})
        _CACHE[cache_key] = res
        return res

    ld = _local_now("cn" if mk == M_CN_EQUITY else "us" if mk == M_US_EQUITY else "us", now_utc)
    is_open, sess, ext = _market_open(mk, ld)
    if mk == M_CN_EQUITY and is_open:
        allow, label = True, "交易中"
    elif mk == M_US_EQUITY and sess == "open":
        allow, label = True, "交易中"
    elif mk == M_US_EQUITY and sess == "pre_market":
        allow, label = True, "盘前交易"
    elif mk == M_US_EQUITY and sess == "after_hours":
        allow, label = True, "盘后交易"
    elif sess == "open":
        allow, label = True, "连续交易"
    elif sess == "pre_market":
        allow, label = False, "盘前（未开盘）"
    elif sess == "after_hours":
        allow, label = False, "盘后（已收盘）"
    elif sess == "lunch":
        allow, label = False, "午间休市"
    elif sess == "holiday":
        allow, label = False, "节假日休市"
    elif sess == "weekend":
        allow, label = False, "周末休市"
    elif sess == "break":
        allow, label = False, "结算暂停"
    else:
        allow, label = False, "已收盘"

    res = dict(base, session=sess, is_open=bool(is_open), allow=bool(allow),
               label=label, extended_hours=bool(ext),
               detail={"local_now": ld.strftime("%Y-%m-%d %H:%M:%S %a"),
                       "tz_mode": _TZ_MODE})
    if not allow:
        gap = _next_open_gap(mk, ld)
        if gap is not None:
            res["next_open_minutes"] = int(gap)
            res["next_open_label"] = _fmt_gap(int(gap))
    _CACHE[cache_key] = res
    return res


def market_status(symbols):
    """批量：按 market_of 去重，返回各市场当前状态列表（供面板/AI 上下文）。"""
    out, seen = [], set()
    for s in symbols or []:
        mk = market_of(s)
        if not mk or mk in seen:
            continue
        seen.add(mk)
        out.append(get_session(s, market=mk))
    return out


if __name__ == "__main__":
    now = datetime.now(timezone.utc)
    for sym in ["sh600519", "AAPL", "GC=F", "XAUUSD=X", "USDCNY=X", "sh518880"]:
        st = get_session(sym, now_utc=now)
        print(sym, "->", st["market_label"], "|", st["session"], "|",
              st["label"], "| allow=", st["allow"], "|", st["detail"]["local_now"],
              "|", st["next_open_label"] or "")
