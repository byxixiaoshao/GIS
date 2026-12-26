#!/usr/bin/env python3
"""mc_backtest.py — Monte Carlo 推演的历史回测与概率校准（T32）。

对历史时点 t，用「截止 t 的收盘序列」重算未来 days 天的 5/50/95 分位 + prob_up，
与 t+days 的真实价格比对，评估推演可信度：
  - 区间覆盖率（p5≤actual≤p95，目标≈90%）
  - prob_up 的 Brier 分数（方向校准）
  - 校准曲线（prob_up 分箱 → 实际上涨频率 vs 平均预测概率）
  - PIT 直方图（对数正态 F，模型校准好时应近似均匀）

纯函数、typed code、确定性；样本不足 → blocked（fail-closed，绝不估算）。
"""
import math

import numpy as np

try:
    from body.core.crawler import monte_carlo as mc
except Exception:  # pragma: no cover - 模块加载失败让调用方捕获
    mc = None


def _blocked(reason, **inputs):
    return {"status": "blocked", "reason": reason, **inputs}


def _norm_cdf(x):
    """标准正态 CDF（无 scipy 依赖，erf 近似）。"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _calib_curve(calib):
    """校准曲线：prob_up 分箱（0-0.2/0.2-0.4/0.4-0.6/0.6-0.8/0.8-1.0）。"""
    bins = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]
    calib_curve = []
    for lo, hi in zip(bins[:-1], bins[1:]):
        grp = [(pu, up) for pu, up in calib if lo <= pu < hi or (hi == 1.0 and pu == 1.0)]
        if not grp:
            calib_curve.append({"bin": "%.1f-%.1f" % (lo, hi), "count": 0,
                                "avg_prob": None, "actual_freq": None})
            continue
        avg_prob = round(sum(x[0] for x in grp) / len(grp), 3)
        actual_freq = round(sum(x[1] for x in grp) / len(grp), 3)
        calib_curve.append({"bin": "%.1f-%.1f" % (lo, hi), "count": len(grp),
                            "avg_prob": avg_prob, "actual_freq": actual_freq})
    return calib_curve


def _pit_hist(pits):
    """PIT 直方图（10 箱，校准好时应近似均匀）。"""
    pit_hist = []
    for k in range(10):
        lo, hi = k / 10.0, (k + 1) / 10.0
        cnt = sum(1 for x in pits if lo <= x < hi)
        pit_hist.append({"bin": "%.1f-%.1f" % (lo, hi), "count": cnt})
    return pit_hist


def run_mc_backtest(closes, days=7, window=120, step=5, simulations=2000):
    """滚动 MC 回测（确定性）。样本不足 -> blocked。

    closes: 按时间升序的收盘价列表（需 >= window+1+days）。
    step: 回测采样步长（天）；simulations: 每个时点的模拟次数（越小越快）。
    返回 {status, n, coverage_pct, coverage_90_pct, brier, calib_curve, pit_hist, vol_used}。
    """
    if mc is None:
        return _blocked("monte_carlo 模块不可用")
    try:
        a = np.asarray(closes, dtype=float)
    except (ValueError, TypeError) as e:
        return _blocked("非法输入: %s" % e, n=len(closes))
    if a.size < window + 1 + days:
        return _blocked("样本不足 %d < %d" % (a.size, window + 1 + days),
                        n=a.size, window=window, days=days)
    if not np.all(np.isfinite(a)):
        return _blocked("含 NaN/Inf", n=a.size)
    days = max(1, int(days))
    window = max(20, int(window))
    step = max(1, int(step))
    simulations = max(1000, int(simulations))

    # 回测起点：从 window 开始，到 len-days 为止，步长 step
    starts = list(range(window, a.size - days, step))
    n = len(starts)
    if n == 0:
        return _blocked("无可回测时点", n=0)

    covered = 0
    brier_sum = 0.0
    calib = []  # (prob_up, actual_up)
    pits = []
    vol_used = []
    for i in starts:
        tail = a[:i + 1]
        cur = float(tail[-1])
        vol = mc.daily_volatility(tail.tolist(), window=window)
        if vol.get("status") != "ok" or not vol.get("volatility"):
            continue
        v = float(vol["volatility"])
        vol_used.append(v)
        p = mc.monte_carlo_price_paths(cur, v, days=days, simulations=simulations)
        p5, p50, p95 = (p.get("worst_case_5pct"), p.get("median_50pct"),
                        p.get("best_case_95pct"))
        prob_up = p.get("probability_up")
        if p5 is None or p95 is None or p50 is None or prob_up is None:
            continue
        actual = float(a[i + days])
        if p5 <= actual <= p95:
            covered += 1
        # Brier：prob_up vs 实际方向（actual > cur）
        actual_up = 1.0 if actual > cur else 0.0
        brier_sum += (float(prob_up) - actual_up) ** 2
        calib.append((float(prob_up), actual_up))
        # PIT：对数正态累积 F(actual)（漂移用 MC 路径的 p50 隐含漂移近似）
        if cur > 0 and actual > 0:
            # 隐含日漂移 μ 由 p50 反推：p50 = cur * exp(μ*days) → μ = ln(p50/cur)/days
            mu = math.log(p50 / cur) / days if p50 > 0 and cur > 0 else 0.0
            z = (math.log(actual / cur) - mu * days) / (v * math.sqrt(days)) if v > 0 else 0.0
            pits.append(_norm_cdf(z))

    n_eval = len(calib)
    if n_eval == 0:
        return _blocked("所有时点均无法计算（波动率/模拟失败）", n=0)
    coverage_pct = round(covered / n_eval * 100, 2)
    brier = round(brier_sum / n_eval, 4)

    # 校准曲线：prob_up 分箱（0-0.2/0.2-0.4/0.4-0.6/0.6-0.8/0.8-1.0）
    calib_curve = _calib_curve(calib)

    # PIT 直方图（10 箱，校准好时应近似均匀）
    pit_hist = _pit_hist(pits)

    return {"status": "ok", "n": n_eval, "coverage_pct": coverage_pct,
            "brier": brier, "calib_curve": calib_curve, "pit_hist": pit_hist,
            "vol_mean": round(float(np.mean(vol_used)), 6) if vol_used else None}
