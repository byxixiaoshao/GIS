"""quant_calc — 精确计算引擎（纯函数层）。

定位：所有数值必须由本模块的类型化代码算出，LLM/Agent 只解释、绝不计算。
- 零 I/O、零 LLM、无新依赖（仅标准库 Fraction/logging）。
- 统一返回契约：
    ok      -> {"status": "ok", "value": <精确值>, "detail": {...}}
    blocked -> {"status": "blocked", "reason": <机器可读原因>}
  数据不足 / 零方差 / 全 NaN / 除零 一律 fail-closed 返回 blocked，绝不估算。
- 精确性：内部用 Fraction 运算；需要无理/浮点结果时额外给 float 近似字段。
- 可追溯：每次调用 log.info 结构化输入与结果，blocked 用 log.warning，
  供报告层引用真实工具调用记录，杜绝编造数字。
"""

import logging
import math
from fractions import Fraction

log = logging.getLogger("quant_calc")

RSI_PERIOD = 14
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
CORR_WINDOW = 30


def _frac(x):
    """把数字转成精确 Fraction。float 按“十进制字面量”解释，避免二进制噪声。"""
    if isinstance(x, Fraction):
        return x
    if isinstance(x, int):
        return Fraction(x)
    return Fraction(str(x))


def _blocked(func, reason, **inputs):
    """fail-closed：返回 blocked 结构并记录 warning，绝不给出估算值。"""
    log.warning("[quant:%s] blocked reason=%s inputs=%s", func, reason, inputs)
    return {"status": "blocked", "reason": reason}


def _ok(func, value, detail, **inputs):
    log.info("[quant:%s] ok value=%s detail=%s inputs=%s",
             func, value, detail, inputs)
    return {"status": "ok", "value": value, "detail": detail}


def real_rate(nominal, cpi):
    """费雪方程实际利率：(1+nominal)/(1+cpi) - 1，Fraction 精确。

    nominal/cpi 为小数形式（如 4.25% 传 0.0425）。
    """
    try:
        n, c = _frac(nominal), _frac(cpi)
    except (ValueError, ZeroDivisionError, TypeError) as e:
        return _blocked("real_rate", "非法输入: %s" % e,
                        nominal=nominal, cpi=cpi)
    if c == -1:
        return _blocked("real_rate", "1+cpi=0 除零", nominal=nominal, cpi=cpi)
    exact = (1 + n) / (1 + c) - 1
    return _ok("real_rate", {"exact": str(exact), "float": float(exact)},
               {"formula": "(1+nominal)/(1+cpi)-1"},
               nominal=str(n), cpi=str(c))


def rolling_corr_30d(series_a, series_b):
    """末 CORR_WINDOW 对样本的 Pearson 相关系数（Fraction 分子分母，float 结果）。

    长度不一致时对齐到短序列（各截尾部，T6：跨资产交易日历不同常导致长度略异，
    不再因此全 blocked），并标注 aligned/truncated_to；样本 < CORR_WINDOW 或零方差 -> blocked。
    """
    name = "rolling_corr_30d"
    a, b = list(series_a), list(series_b)
    aligned = False
    truncated_to = None
    if len(a) != len(b):
        m = min(len(a), len(b))
        a, b = a[-m:], b[-m:]
        aligned = True
        truncated_to = m
    if len(a) < CORR_WINDOW:
        return _blocked(name, "样本不足 %d < %d" % (len(a), CORR_WINDOW),
                        len_a=len(a), len_b=len(b))
    try:
        fa = [_frac(v) for v in a][-CORR_WINDOW:]
        fb = [_frac(v) for v in b][-CORR_WINDOW:]
    except (ValueError, TypeError, ZeroDivisionError) as e:
        return _blocked(name, "非法输入: %s" % e, len_a=len(a))
    n = len(fa)
    mean_a = sum(fa) / n
    mean_b = sum(fb) / n
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(fa, fb))
    var_a = sum((x - mean_a) ** 2 for x in fa)
    var_b = sum((y - mean_b) ** 2 for y in fb)
    if var_a == 0 or var_b == 0:
        return _blocked(name, "零方差", len_a=n)
    denom = (var_a * var_b)
    # r = cov / sqrt(var_a*var_b)
    r = float(cov) / math.sqrt(float(denom))
    r = max(-1.0, min(1.0, r))
    meta = {"window": n,
            "cov": str(cov), "var_a": str(var_a), "var_b": str(var_b),
            "mean_a": str(mean_a), "mean_b": str(mean_b)}
    if aligned:
        meta["aligned"] = True
        meta["truncated_to"] = truncated_to
        meta["length_note"] = "两序列长度不一，已各截尾部 %d 对齐（跨资产交易日历差异）" % truncated_to
    return _ok(name, {"float": r}, meta, len_a=n)


def rsi(prices, period=RSI_PERIOD):
    """Wilder RSI。需 >= period+1 个价格；avg_loss=0（无下跌）时 RS 除零 -> blocked。"""
    name = "rsi"
    p = list(prices)
    if len(p) < period + 1:
        return _blocked(name, "样本不足 %d < %d" % (len(p), period + 1),
                        len=len(p), period=period)
    try:
        fp = [_frac(v) for v in p]
    except (ValueError, TypeError, ZeroDivisionError) as e:
        return _blocked(name, "非法输入: %s" % e, len=len(p))
    gains, losses = [], []
    for i in range(1, len(fp)):
        d = fp[i] - fp[i - 1]
        gains.append(d if d > 0 else Fraction(0))
        losses.append(-d if d < 0 else Fraction(0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return _blocked(name, "avg_loss=0 RS 除零", len=len(p))
    rs = avg_gain / avg_loss
    exact = 100 - 100 / (1 + rs)
    return _ok(name, {"exact": str(exact), "float": float(exact)},
               {"period": period, "avg_gain": str(avg_gain),
                "avg_loss": str(avg_loss)},
               len=len(p))


def macd(prices, fast=MACD_FAST, slow=MACD_SLOW, signal=MACD_SIGNAL):
    """MACD(12,26,9)：DIF=EMA12-EMA26，DEA=EMA9(DIF)，HIST=2*(DIF-DEA)。

    需 >= slow+signal-1 个价格；全部 NaN/样本不足 -> blocked。
    """
    name = "macd"
    p = list(prices)
    need = slow + signal - 1
    if len(p) < need:
        return _blocked(name, "样本不足 %d < %d" % (len(p), need),
                        len=len(p))
    if any(isinstance(v, float) and math.isnan(v) for v in p):
        return _blocked(name, "含 NaN", len=len(p))
    try:
        fp = [float(_frac(v)) for v in p]
    except (ValueError, TypeError, ZeroDivisionError) as e:
        return _blocked(name, "非法输入: %s" % e, len=len(p))

    def ema(vals, n):
        k = 2 / (n + 1)
        e = vals[0]
        for v in vals[1:]:
            e = v * k + e * (1 - k)
        return e

    # 用全部数据递推 EMA 序列，取末值，保证信号线有足够 DIF 序列
    def ema_series(vals, n):
        k = 2 / (n + 1)
        out = [vals[0]]
        for v in vals[1:]:
            out.append(v * k + out[-1] * (1 - k))
        return out

    dif_series = []
    ef, es = ema_series(fp, fast), ema_series(fp, slow)
    for a, b in zip(ef, es):
        dif_series.append(a - b)
    dif = dif_series[-1]
    dea = ema(dif_series, signal)
    hist = 2 * (dif - dea)
    return _ok(name, {"dif": dif, "dea": dea, "hist": hist},
               {"fast": fast, "slow": slow, "signal": signal},
               len=len(p))


def vix_percentile(series, window=None):
    """当前值在近 window 个历史值中的百分位（恐慌程度）。

    series: 按时间升序的数值列表（含最新）。取最后 1 个为当前值，
    前面最多 window-1 个为历史基准。返回分位 0~100（值越高越恐慌）。
    历史样本过少（<2）或全 NaN -> blocked，绝不估算。
    """
    name = "vix_percentile"
    try:
        vals = [_frac(v) for v in series]
    except (ValueError, TypeError) as e:
        return _blocked(name, "非法输入: %s" % e, n=len(series))
    vals = [v for v in vals if v is not None]
    if window:
        vals = vals[-int(window):]
    if len(vals) < 2:
        return _blocked(name, "历史样本不足(%d)" % len(vals), n=len(vals))
    cur = vals[-1]
    hist = vals[:-1]
    lo, hi = min(hist), max(hist)
    if lo == hi:
        # 零方差：历史区间无波动，无法定分位
        return _blocked(name, "历史零方差(区间无波动)", lo=str(lo), hi=str(hi))
    pct = (cur - lo) / (hi - lo) * 100
    # 分位可能略超出 0~100（当前值高于/低于历史区间），夹到 [0,100] 并标注
    clamped = max(Fraction(0), min(Fraction(100), pct))
    return _ok(name, {"exact": str(clamped), "float": float(clamped),
                      "current": str(cur), "range": [str(lo), str(hi)]},
               {"formula": "(cur-min)/(max-min)*100", "n": len(vals)},
               n=len(vals))


def npv(rate, cashflows):
    """净现值：sum(cf_t/(1+rate)^t)，t 从 0 起。rate=-1 除零 -> blocked。"""
    name = "npv"
    cfs = list(cashflows)
    if not cfs:
        return _blocked(name, "现金流为空", n=0)
    try:
        r = _frac(rate)
        fc = [_frac(v) for v in cfs]
    except (ValueError, TypeError, ZeroDivisionError) as e:
        return _blocked(name, "非法输入: %s" % e, n=len(cfs))
    if r == -1:
        return _blocked(name, "1+rate=0 除零", n=len(cfs))
    total = Fraction(0)
    terms = []
    for t, cf in enumerate(fc):
        disc = (1 + r) ** t
        term = cf / disc
        terms.append(str(term))
        total += term
    return _ok(name, {"exact": str(total), "float": float(total)},
               {"terms": terms, "rate": str(r), "n": len(cfs)},
               n=len(cfs))
