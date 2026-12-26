"""monte_carlo — 概率推演计算引擎（纯函数层，与 quant_calc 平行）。

定位：预测金融资产未来价格区间。Agents propose（event_shock 假设），
typed code computes（本模块确定性完成 GBM 模拟）。零 I/O、零 LLM、无外部 API。
- 全 numpy 向量化，严禁纯 Python for 循环做模拟。
- 统一返回契约：
    ok      -> {"worst_case_5pct", "median_50pct", "best_case_95pct",
                "probability_up", "chart_path", "baseline_pct",
                "event_shock_applied"}
    blocked -> {"status": "blocked", "reason": <机器可读原因>}
  数据不足 / 非法输入 / 参数越界一律 fail-closed 返回 blocked，绝不估算。
- 可追溯：每次调用 log.info 结构化输入摘要与输出，blocked 用 log.warning。
"""

import json
import logging
import math
import os
import time

import numpy as np

log = logging.getLogger("monte_carlo")

# 模拟参数硬上限（防误传超大导致内存/耗时失控）
MAX_SIMULATIONS = 1_000_000
MAX_DAYS = 365
# Bootstrap 历史收益重采样样本门槛（约 3 个月）
MIN_BOOTSTRAP_SAMPLES = 60
# 概率分位（5% / 50% / 95%），用于终点/谷底/首触时点分布
_PCTILES = (5, 50, 95)
# GARCH(1,1) 拟合缓存窗口（约 1 年交易日，尾部收益）
_GARCH_CACHE_WINDOW = 250
# GARCH(1,1) 拟合缓存：key=(returns 尾部哈希, days) -> sigma_path；同日多次调用只拟合一次
_garch_cache = {}


def _blocked(reason, **inputs):
    log.warning("[mc] blocked reason=%s inputs=%s", reason, inputs)
    return {"status": "blocked", "reason": reason}


def daily_volatility(closes, window=120, vol_method="sample", ewma_lambda=0.94):
    """标的自身日收益波动率（日 std，非年化）。数据不足 -> blocked。

    closes: 按时间升序的收盘价列表（>= window+1 个）。
    vol_method: "sample"（默认，固定样本标准差）| "ewma"（EWMA λ≈0.94，纯 numpy）。
    """
    name = "daily_volatility"
    if vol_method not in ("sample", "ewma"):
        return _blocked("vol_method 必须 sample|ewma", vol_method=vol_method)
    try:
        a = np.asarray(closes, dtype=float)
    except (ValueError, TypeError) as e:
        return _blocked("非法输入: %s" % e, n=len(closes))
    if a.size < window + 1:
        return _blocked("样本不足 %d < %d" % (a.size, window + 1),
                        n=a.size, window=window)
    if not np.all(np.isfinite(a)):
        return _blocked("含 NaN/Inf", n=a.size)
    tail = a[-(window + 1):]
    rets = np.diff(tail) / tail[:-1]
    if not np.all(np.isfinite(rets)):
        return _blocked("收益序列含 NaN/Inf", n=a.size)
    lam = float(ewma_lambda or 0.94)
    if vol_method == "ewma":
        if not (0.8 <= lam < 1.0):
            return _blocked("ewma_lambda 必须 [0.8,1)", ewma_lambda=ewma_lambda)
        # EWMA 方差递归 σ²_t = λ·σ²_{t-1} + (1-λ)·r²_t（σ 初始 = 样本方差）
        v = float(np.var(rets, ddof=1))
        for r in rets:
            v = lam * v + (1 - lam) * r * r
        vol = math.sqrt(v)
        vol_method_used = "ewma"
    else:
        vol = float(np.std(rets, ddof=1))
        vol_method_used = "sample"
    if not math.isfinite(vol) or vol <= 0:
        return _blocked("零方差（波动为 0）", n=a.size)
    log.info("[mc:%s] ok vol=%.6f n=%d window=%d method=%s", name, vol, a.size, window, vol_method_used)
    return {"status": "ok", "volatility": vol, "n": int(a.size),
            "vol_method": vol_method_used,
            "ewma_lambda": (lam if vol_method_used == "ewma" else None)}


def _validate_event_shock(event_shock):
    """校验并返回 (prob, drift_shift, vol_multiplier, decay_rate) 元组；非法返回 (None, 原因)。"""
    try:
        prob = float(event_shock.get("prob", 0))
        drift = float(event_shock.get("drift_shift", 0))
        volm = float(event_shock.get("vol_multiplier", 1))
        decay = float(event_shock.get("decay_rate", 0))
    except (ValueError, TypeError) as e:
        return None, "event_shock 非法: %s" % e
    if not (0.0 <= prob <= 1.0):
        return None, "event_shock.prob 必须 0~1"
    if not (volm > 0):
        return None, "event_shock.vol_multiplier 必须 >0"
    if not (decay >= 0):
        return None, "event_shock.decay_rate 必须 >=0"
    if not math.isfinite(prob + drift + volm + decay):
        return None, "event_shock 含非有限值"
    return (prob, drift, volm, decay), None


def _garch_sigma_path(returns, days):
    """GARCH(1,1) 拟合 → 逐日条件波动率数组（长度 days）；失败/无 arch 返回 None。

    拟合成本 0.5~3s，破坏 <0.1s 预算，故按 returns 尾部哈希缓存（同日多次调用只拟合一次）。
    调用方收到 None 后回退固定 std（"hist"），而非让整个推演 blocked（§6.3 降级语义）。
    """
    try:
        import hashlib
        rets = np.asarray(returns, dtype=float)
        key = (hashlib.sha1(rets[-_GARCH_CACHE_WINDOW:].tobytes()).hexdigest()[:12], days)
        if key in _garch_cache:
            return _garch_cache[key]
        from arch import arch_model
        am = arch_model(rets, vol="Garch", p=1, q=1, dist="normal")
        res = am.fit(disp="off")
        var = res.forecast(horizon=days).variance.values[-1]
        sig_path = np.sqrt(np.maximum(var, 1e-12))
        _garch_cache[key] = sig_path
        log.info("[mc] GARCH 拟合成功 days=%d sig_path=[%.6f..%.6f]",
                 days, float(sig_path[0]), float(sig_path[-1]))
        return sig_path
    except Exception as e:
        log.warning("[mc] GARCH 拟合失败/不可用，回退 hist: %s", e)
        return None


def _cjk_font(size):
    """加载中文字体（data/fonts/wqy-microhei.ttc）；缺失回退 None（PIL 默认字体，可能不含 CJK）。"""
    try:
        from PIL import ImageFont
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        p = os.path.join(base, "data", "fonts", "wqy-microhei.ttc")
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    except Exception:
        pass
    return None


def _render_chart(out_path, prices, days, s0, title="", prob_up=None):
    """用 PIL 画价格路径区间图（含图例与标注）。

    灰细线=上百条模拟路径样本（直观显示概率扇形）；浅蓝半透明带=5%~95% 概率区间；
    深蓝粗线=50% 中位路径；橙线=当前价参考线。右侧标注 5/50/95 终点值。
    prices: (simulations, days) 全程价格矩阵（模拟输出）。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        log.warning("[mc] 图表渲染 PIL 不可用: %s", e)
        return None
    font = _cjk_font(12)
    font_title = _cjk_font(15)
    pcts = np.percentile(prices, [5, 50, 95], axis=0)  # 3 x days
    lo, mid, hi = pcts[0], pcts[1], pcts[2]
    W, H = 960, 520
    pad_l, pad_r, pad_t, pad_b = 62, 96, 46, 78
    ymin = float(min(lo.min(), s0) * 0.995)
    ymax = float(max(hi.max(), s0) * 1.005)
    if ymax <= ymin:
        return None
    bg = Image.new("RGBA", (W, H), (248, 249, 251, 255))
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dr = ImageDraw.Draw(ov)

    def xy(i, v):
        x = pad_l + (i / max(days - 1, 1)) * (W - pad_l - pad_r)
        y = pad_t + (1 - (v - ymin) / (ymax - ymin)) * (H - pad_t - pad_b)
        return x, y

    def fmt(v):
        """纵轴/当前价格式化：按价格量级自适应小数位（4 元级显示 4.07，133 显示 133.4）。"""
        if ymax < 10:
            return "%.2f" % v
        if ymax < 100:
            return "%.1f" % v
        return "%.0f" % v

    # 网格与纵轴刻度
    for g in range(6):
        v = ymin + (ymax - ymin) * g / 5
        y = xy(0, v)[1]
        dr.line([(pad_l, y), (W - pad_r, y)], fill=(226, 230, 235, 255), width=1)
        dr.text((6, y - 6), fmt(v), fill=(120, 126, 134, 255), font=font)
    for i in range(days + 1):
        x = pad_l + (i / max(days, 1)) * (W - pad_l - pad_r)
        if i % max(1, days // 8 or 1) == 0:
            dr.text((x - 10, H - pad_b + 8), "D%d" % i, fill=(120, 126, 134, 255), font=font)

    # 模拟路径样本细线（直观显示概率扇形）
    idx = np.linspace(0, len(prices) - 1, min(150, len(prices))).astype(int)
    for i in idx:
        dr.line([xy(j, float(prices[i, j])) for j in range(days)],
                fill=(150, 165, 190, 70), width=1)

    # 5%-95% 概率区间带（半透明）
    band = [xy(i, lo[i]) for i in range(days)] + [xy(i, hi[i]) for i in range(days - 1, -1, -1)]
    dr.polygon(band, fill=(90, 150, 215, 85))
    # 5% / 95% 边界线
    for line in (lo, hi):
        dr.line([xy(i, line[i]) for i in range(days)], fill=(90, 140, 200, 200), width=1)
    # 50% 中位线
    dr.line([xy(i, mid[i]) for i in range(days)], fill=(35, 90, 160, 255), width=3)
    # 当前价参考线
    if ymin <= s0 <= ymax:
        y = xy(0, s0)[1]
        dr.line([(pad_l, y), (W - pad_r, y)], fill=(200, 120, 40, 255), width=2)

    # 右侧终点标注 5/50/95
    for v, col, tag in ((lo[-1], (90, 140, 200), "5%"),
                        (mid[-1], (35, 90, 160), "50%"),
                        (hi[-1], (90, 140, 200), "95%")):
        y = xy(days - 1, v)[1]
        dr.text((W - pad_r + 4, y - 6), "%s %s" % (tag, fmt(v)), fill=col, font=font)

    # 标题与副标题
    dr.text((pad_l + 4, 8), title or "蒙特卡洛价格路径区间（5% / 50% / 95%）",
            fill=(60, 66, 74, 255), font=font_title)
    sub = ["当前 %s" % fmt(s0)]
    if prob_up is not None:
        sub.append("上涨概率 %.1f%%" % (prob_up * 100))
    sub.append("模拟 %d 条 × %d 天" % (len(prices), days))
    dr.text((pad_l + 4, 30), "  ·  ".join(sub), fill=(110, 116, 124, 255), font=font)

    # 图例
    ly = H - 32
    lx = pad_l
    for kind, label in (("sample", "模拟路径样本"), ("band", "5%~95% 概率区间"),
                        ("mid", "50% 中位路径"), ("cur", "当前价")):
        if kind == "sample":
            dr.line([(lx, ly), (lx + 22, ly)], fill=(150, 165, 190, 220), width=2)
        elif kind == "band":
            dr.rectangle([lx, ly - 5, lx + 22, ly + 5], fill=(90, 150, 215, 160))
        elif kind == "mid":
            dr.line([(lx, ly), (lx + 22, ly)], fill=(35, 90, 160, 255), width=3)
        elif kind == "cur":
            dr.line([(lx, ly), (lx + 22, ly)], fill=(200, 120, 40, 255), width=2)
        dr.text((lx + 28, ly - 8), label, fill=(80, 86, 94, 255), font=font)
        lx += 30 + len(label) * 13 + 18

    img = Image.alpha_composite(bg, ov)
    try:
        img.save(out_path)
        return out_path
    except Exception as e:
        log.warning("[mc] 图表保存失败: %s", e)
        return None


def _baseline_probability_up(s0, sig_mat, z, rets, rng, jmp):
    """无事件冲击（prob=0/drift=0/vol_mult=1）同参数纯 GBM 的上涨概率（数学基准，#3）。
    复用主模拟的随机矩阵 z / 波动矩阵 / 跳跃设置，仅剥离事件缩放与漂移，供对照。
    """
    if rets is not None:
        log_step = z                                   # Bootstrap：无缩放无漂移
    else:
        log_step = -0.5 * sig_mat ** 2 + sig_mat * z    # 标准正态：无漂移增量
    if jmp:
        lam, jm, js = jmp
        n_jump = rng.poisson(lam, size=z.shape)
        log_step = log_step + n_jump * rng.normal(jm, js, size=z.shape)
    final = s0 * np.exp(np.cumsum(log_step, axis=1))[:, -1]
    return float((final > s0).mean())


def _parse_mc_inputs(current_price, volatility, days, simulations, returns,
                     vol_model, vol_style, jump, target_price, drift_model,
                     mean_price, reversion_speed, reversion_band, event_shock):
    """参数校验与输入归一化（fail-closed）。

    返回 (params_dict, None) 成功；失败返回 (None, blocked_dict)。
    params_dict 含 s0/sig/d/n/rets/jmp/tgt/mu_log/th/mp/band/prob/drift/volm/decay/shock。
    """
    try:
        s0 = float(current_price)
        sig = float(volatility)
        d = int(days)
        n = int(simulations)
    except (ValueError, TypeError) as e:
        return None, _blocked("非法输入: %s" % e,
                              current_price=current_price, volatility=volatility)
    if not (math.isfinite(s0) and math.isfinite(sig)):
        return None, _blocked("价格/波动率非有限值")
    if not (s0 > 0):
        return None, _blocked("当前价格必须 >0", current_price=s0)
    if not (sig >= 0):
        return None, _blocked("波动率必须 >=0", volatility=sig)
    if not (1 <= d <= MAX_DAYS):
        return None, _blocked("天数越界 1~%d" % MAX_DAYS, days=d)
    if not (1 <= n <= MAX_SIMULATIONS):
        return None, _blocked("模拟数越界 1~%d" % MAX_SIMULATIONS, simulations=n)
    # 增强层参数校验（fail-closed）
    rets = None
    if returns is not None:
        try:
            rets = np.asarray(returns, dtype=float)
        except (ValueError, TypeError) as e:
            return None, _blocked("returns 非法: %s" % e)
        if rets.size < MIN_BOOTSTRAP_SAMPLES:
            return None, _blocked("Bootstrap 样本不足 %d < %d" % (rets.size, MIN_BOOTSTRAP_SAMPLES))
        if not np.all(np.isfinite(rets)):
            return None, _blocked("returns 含 NaN/Inf")
    if vol_model not in ("hist", "garch"):
        return None, _blocked("vol_model 必须 hist|garch", vol_model=vol_model)
    if vol_style not in ("scale", "additive"):
        return None, _blocked("vol_style 必须 scale|additive", vol_style=vol_style)
    jmp = None
    if jump is not None:
        try:
            lam = float(jump.get("lambda", 0.02))
            jm = float(jump.get("jump_mean", -0.03))
            js = float(jump.get("jump_std", 0.02))
        except (ValueError, TypeError) as e:
            return None, _blocked("jump 非法: %s" % e)
        if lam < 0 or js < 0:
            return None, _blocked("jump.lambda/jump_std 必须 >=0")
        if not math.isfinite(lam + jm + js):
            return None, _blocked("jump 含非有限值")
        jmp = (lam, jm, js)
    # T3 目标价 / T4 均值回归参数校验（fail-closed）
    tgt = None
    if target_price is not None:
        try:
            tgt = float(target_price)
        except (ValueError, TypeError) as e:
            return None, _blocked("target_price 非法: %s" % e, target_price=target_price)
        if not (math.isfinite(tgt) and tgt > 0):
            return None, _blocked("target_price 必须 >0", target_price=target_price)
    if drift_model not in ("gbm", "ou"):
        return None, _blocked("drift_model 必须 gbm|ou", drift_model=drift_model)
    mu_log = None
    mp = None
    th = None
    if drift_model == "ou":
        try:
            mp = float(mean_price)
            th = float(reversion_speed)
        except (ValueError, TypeError) as e:
            return None, _blocked("ou 参数非法: %s" % e, mean_price=mean_price)
        if not (math.isfinite(mp) and mp > 0):
            return None, _blocked("mean_price 必须 >0", mean_price=mean_price)
        if not (math.isfinite(th) and 0.0 <= th <= 1.0):
            return None, _blocked("reversion_speed 必须 0~1", reversion_speed=reversion_speed)
        mu_log = math.log(mp)
    band = None
    if reversion_band is not None:
        try:
            band = float(reversion_band)
        except (ValueError, TypeError) as e:
            return None, _blocked("reversion_band 非法: %s" % e, reversion_band=reversion_band)
        if not (math.isfinite(band) and band > 0):
            return None, _blocked("reversion_band 必须 >0", reversion_band=reversion_band)
    shock = None
    prob = drift = 0.0
    volm = 1.0
    decay = 0.0
    if event_shock:
        shock, err = _validate_event_shock(event_shock)
        if err:
            return None, _blocked(err, event_shock=event_shock)
        prob, drift, volm, decay = shock
    return {"s0": s0, "sig": sig, "d": d, "n": n, "rets": rets, "jmp": jmp,
            "tgt": tgt, "mu_log": mu_log, "th": th, "mp": mp, "band": band,
            "prob": prob, "drift": drift, "volm": volm, "decay": decay,
            "shock": shock}, None


def _simulate_prices(rng, s0, sig, d, n, rets, vol_model, vol_style,
                     prob, drift, volm, decay, shock, jmp, drift_model,
                     mu_log, th):
    """随机矩阵与路径生成（GBM / OU / Bootstrap / 跳跃）。

    rng 由调用方单一实例贯穿（含 baseline 复用），保证随机序列与拆分前一致。
    返回 (prices, z, sig_mat, vol_model_used, gp, a)；a 仅 drift_model=ou 时有值。
    """
    # 波动矩阵 (n,d)：hist=固定 sig；garch=动态 sigma_path（需 returns）
    sig_mat = np.full((n, d), sig)
    vol_model_used = "hist"
    gp = None
    if vol_model == "garch":
        if rets is not None:
            gp = _garch_sigma_path(rets, d)
            if gp is not None:
                sig_mat = np.broadcast_to(gp, (n, d))
                vol_model_used = "garch"
            else:
                log.warning("[mc] vol_model=garch 回退 hist（拟合失败/无 arch）")
        else:
            log.warning("[mc] vol_model=garch 但无 returns，回退 hist")
    # 事件冲击：逐日指数衰减（decay_rate），作用于事件增量而非绝对乘数（§6.1）
    decay_vec = np.exp(-decay * np.arange(d))    # (days,)，decay=0 -> 全 1（基线）
    scale_mat = np.ones((n, d))                  # 波动缩放（事件超额波动）
    mu_mat = np.zeros((n, d))                    # 漂移增量
    if shock:
        hit = rng.random(n) < prob               # 每条路径以 prob 触发一次（向量化掩码）
        if vol_style == "additive":
            # 加法式：事件方差与基线 σ² 正交叠加 → √(1+(volm²-1)·decay)
            scale_mat[hit] = np.sqrt(1 + (volm ** 2 - 1) * decay_vec)
        else:
            scale_mat[hit] = (1 + (volm - 1) * decay_vec)
        mu_mat[hit] = drift * decay_vec
    sigv_mat = sig_mat * scale_mat
    # 收益/标准正态：returns 非空走 Bootstrap 历史重采样（含非正态尾部），否则 standard_normal
    if rets is not None:
        z = rng.choice(rets, size=(n, d), replace=True)
        log_step = z * scale_mat + mu_mat        # 历史收益 × 波动缩放 + 漂移
    else:
        z = rng.standard_normal((n, d))
        log_step = (mu_mat - 0.5 * sigv_mat ** 2) + sigv_mat * z
    # 跳跃扩散（§6.4，默认关）：未来极端情景增强，中位数漂移期望近零
    if jmp:
        lam, jm, js = jmp
        n_jump = rng.poisson(lam, size=(n, d))
        jump_mat = n_jump * rng.normal(jm, js, size=(n, d))
        log_step = log_step + jump_mat
    # T4 均值回归（OU）：默认关（gbm）。log-price OU 离散化：
    # x_t = (1-θ)·x_{t-1} + θ·μ_log + σ_t·z_t，按日递推（日内对路径数向量化），
    # 站态中位数锚定 μ_log，克服纯 GBM 单向漂移无法描述回归的局限。
    a = None
    if drift_model == "ou":
        a = 1.0 - th
        ou_shock = sigv_mat * z + mu_mat   # 无 GBM 的 -0.5σ² Ito 项，回归漂移项取代它
        x = np.empty((n, d), dtype=float)
        prev = np.full(n, math.log(s0))
        for t in range(d):
            prev = a * prev + th * mu_log + ou_shock[:, t]
            x[:, t] = prev
        prices = np.exp(x)
    else:
        log_path = np.cumsum(log_step, axis=1)
        prices = s0 * np.exp(log_path)  # (simulations, days)
    return prices, z, sig_mat, vol_model_used, gp, a


def _build_mc_result(prices, z, sig_mat, rets, rng, jmp, prob, drift, volm,
                     tgt, drift_model, mu_log, th, band, mp, gp, vol_model_used,
                     d, s0, render_chart, title, a):
    """模拟结果组装（分位/上涨概率/基准/T3 目标/T4 OU/GARCH 输出）。

    a 仅 drift_model=ou 时有值（_simulate_prices 计算，供 half_life_days 复用）。
    """
    final = prices[:, -1]
    p5, p50, p95 = np.percentile(final, _PCTILES)
    prob_up = float((final > s0).mean())
    chart_path = None
    if render_chart:
        out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))), "data")
        os.makedirs(out_dir, exist_ok=True)
        chart_path = _render_chart(
            os.path.join(out_dir, "monte_carlo_%d.png" % int(time.time() * 1000)),
            prices, d, s0, title=title, prob_up=prob_up)
    out = {"worst_case_5pct": round(float(p5), 4),
           "median_50pct": round(float(p50), 4),
           "best_case_95pct": round(float(p95), 4),
           "probability_up": round(prob_up, 4),
           "chart_path": chart_path}
    # §2 GBM 基准解读铁律（#3）：无漂移/无事件同参数纯 GBM 上涨概率（数学基准，供对照），
    # 并标注本次是否叠加了 event_shock（避免把 ~50% 数学基准误读为「市场无方向」）。
    event_shock_applied = bool(prob > 0 or drift != 0.0 or volm != 1.0)
    if event_shock_applied:
        baseline_pct = _baseline_probability_up(s0, sig_mat, z, rets, rng, jmp)
    else:
        baseline_pct = prob_up   # 无冲击时主模拟即纯 GBM 基准
    out["baseline_pct"] = round(float(baseline_pct), 4)
    out["event_shock_applied"] = event_shock_applied
    # T4 谷底/峰顶时点分布：每条路径最低价出现的天序（1-based）分位数，
    # 回答「何时见谷」而非仅「终点在哪」（纯终点分布无时点信息）。
    argmin_idx = prices.argmin(axis=1) + 1
    out["trough_day"] = {"p5": int(np.percentile(argmin_idx, _PCTILES[0])),
                         "p50": int(np.percentile(argmin_idx, _PCTILES[1])),
                         "p95": int(np.percentile(argmin_idx, _PCTILES[2]))}
    if tgt is not None:
        prob_hit_final = float((final >= tgt).mean())
        path_max = prices.max(axis=1)
        path_min = prices.min(axis=1)
        if tgt >= s0:
            prob_touch = float((path_max >= tgt).mean())
            touch_mask = prices >= tgt
        else:
            prob_touch = float((path_min <= tgt).mean())
            touch_mask = prices <= tgt
        any_touch = touch_mask.any(axis=1)
        first_touch_out = None
        if any_touch.any():
            ft = touch_mask.argmax(axis=1)[any_touch] + 1   # 首触天序（1-based）
            first_touch_out = {"p5": int(np.percentile(ft, _PCTILES[0])),
                               "p50": int(np.percentile(ft, _PCTILES[1])),
                               "p95": int(np.percentile(ft, _PCTILES[2]))}
        out["target"] = {"price": round(tgt, 4),
                         "prob_hit_final": round(prob_hit_final, 4),
                         "prob_touch_anyday": round(prob_touch, 4),
                         "first_touch_day": first_touch_out,
                         "touch_side": "up" if tgt >= s0 else "down"}
    if drift_model == "ou":
        out["ou"] = {"mean_price": round(mp, 4),
                     "reversion_speed": round(th, 4),
                     "median_final": round(float(np.median(final)), 4),
                     "half_life_days": (round(math.log(0.5) / math.log(a), 2) if a > 0 and a < 1 else None)}
        if band is not None:
            out["ou"]["reversion_band_pct"] = round(band, 4)
            out["ou"]["band_low"] = round(mp * (1 - band / 100.0), 4)
            out["ou"]["band_high"] = round(mp * (1 + band / 100.0), 4)
    if vol_model_used == "garch" and gp is not None:
        out["sigma_path"] = [round(float(x), 6) for x in gp]
        out["vol_model"] = "garch"
    return out



def monte_carlo_price_paths(current_price, volatility, days=7, simulations=10000,
                            event_shock=None, render_chart=0, title=None,
                            returns=None, vol_model="hist", jump=None,
                            target_price=None, drift_model="gbm",
                            mean_price=None, reversion_speed=0.1,
                            reversion_band=None, vol_style="scale"):
    """GBM 全向量化模拟未来价格区间（含增强层）。

    current_price : 当前价格（>0）。
    volatility    : 历史日波动率（日收益 std，来自标的自身序列；vol_model=garch 时作为回退值）。
    days          : 模拟天数（1~365）。
    simulations   : 路径数（1~1,000,000）。
    event_shock   : {"prob","drift_shift","vol_multiplier","decay_rate"} 或 None（无事件）。
                    decay_rate>=0：事件影响逐日指数衰减（默认 0=不衰减，保持基线行为）。
    render_chart  : 0=不渲染（仅数值 JSON）；1=生成价格路径区间图并返回路径。
    title         : 图表标题（标的名称，可选）。
    returns       : 历史真实日收益数组（Bootstrap 重采样，非空时替代 standard_normal，
                    含非正态尾部）；样本 <MIN_BOOTSTRAP_SAMPLES 或含 NaN/Inf -> blocked。
    vol_model     : "hist"（默认，固定 std）| "garch"（GARCH(1,1) 动态波动率，需 arch 库 + returns；
                    拟合失败/无 arch 回退 "hist" 并日志，不 blocked）。
    jump          : {"lambda","jump_mean","jump_std"} 或 None（默认关）：泊松跳跃叠加
                    （未来极端情景增强，历史未见的闪崩/暴涨）。
    target_price  : 目标价位（>0，可选）：输出 P(终点达目标) + P(路径内首触目标) + 首触时点分布（T3）。
    drift_model   : "gbm"（默认，纯几何布朗运动）| "ou"（均值回归，T4）。
    mean_price    : OU 均值回归的长跑均值 μ（>0，drift_model=ou 时必填）。
    reversion_speed: OU 回归速度 θ（0~1/天，drift_model=ou 时生效，默认 0.1）。
    reversion_band: OU 回归带 ±%（>0，可选）：仅用于标注 μ±band 区间，不影响模拟。
    vol_style    : "scale"（默认，事件波动按整体缩放 σ×(1+(volm-1)·decay)）|
                   "additive"（事件超额波动按加法式 √(σ²+(volm²-1)·σ²·decay)，
                   与基线 σ 正交叠加，适合「事件贡献独立方差」情景）。

    返回 {"worst_case_5pct","median_50pct","best_case_95pct","probability_up",
          "chart_path","baseline_pct","event_shock_applied"}
          （vol_model=garch 成功时另含 "sigma_path"/"vol_model"；
           target_price 给出时另含 target_*；drift_model=ou 时另含 ou_*）或
          {"status":"blocked","reason":...}。
    """
    name = "monte_carlo_price_paths"
    params, err = _parse_mc_inputs(
        current_price, volatility, days, simulations, returns, vol_model,
        vol_style, jump, target_price, drift_model, mean_price,
        reversion_speed, reversion_band, event_shock)
    if err:
        return err
    s0 = params["s0"]; sig = params["sig"]; d = params["d"]; n = params["n"]
    rets = params["rets"]; jmp = params["jmp"]; tgt = params["tgt"]
    mu_log = params["mu_log"]; th = params["th"]; mp = params["mp"]
    band = params["band"]; prob = params["prob"]; drift = params["drift"]
    volm = params["volm"]; decay = params["decay"]; shock = params["shock"]
    # 路径数 × 天数 随机矩阵（全向量化，无 for 循环模拟）
    rng = np.random.default_rng()
    prices, z, sig_mat, vol_model_used, gp, a = _simulate_prices(
        rng, s0, sig, d, n, rets, vol_model, vol_style, prob, drift, volm,
        decay, shock, jmp, drift_model, mu_log, th)
    out = _build_mc_result(prices, z, sig_mat, rets, rng, jmp, prob, drift,
                           volm, tgt, drift_model, mu_log, th, band, mp, gp,
                           vol_model_used, d, s0, render_chart, title, a)
    log.info("[mc:%s] ok s0=%s vol=%s days=%d n=%d shock=%s render=%d returns=%s vol_model=%s jump=%s -> %s",
             name, s0, sig, d, n, event_shock, render_chart,
             (None if rets is None else len(rets)), vol_model_used, jump,
             json.dumps(out, ensure_ascii=False))
    return out
_CYCLE_COLORS = {
    "kondratieff": (140, 60, 180),
    "kuznets": (60, 130, 200),
    "juglar": (30, 160, 110),
    "kitch": (220, 120, 40),
}
_CYCLE_ZH = {"kondratieff": "康波", "kuznets": "库兹涅茨",
             "juglar": "朱格拉", "kitch": "基钦"}


def _cycle_grid(dr, x, ya, pad_l, pad_r, W, ymin, ymax, f, f_s):
    """上板 GDP 同比网格与纵轴刻度。"""
    # 网格与纵轴（上板 GDP 同比）
    for g in range(6):
        v = ymin + (ymax - ymin) * g / 5
        yy = ya(v)
        dr.line([(pad_l, yy), (W - pad_r, yy)], fill=(226, 230, 235, 255), width=1)
        if f:
            dr.text((8, yy - 12), "%.0f%%" % v, fill=(120, 126, 134, 255), font=f_s)

def _cycle_titles(dr, pad_l, f_t, f, H):
    """上板标题与面板分隔标题。"""
    # 上板标题
    if f_t:
        dr.text((pad_l, 14), "美国实际GDP同比折年率（真实序列）与多周期相位", fill=(30, 40, 60, 255), font=f_t)
    # 面板分隔标题
    if f:
        dr.text((pad_l, int(H * 0.49)), "多周期滤波相位（康波/库兹涅茨/朱格拉/基钦，归一化 ±2σ）",
                fill=(30, 40, 60, 255), font=f)

def _cycle_gdp(dr, yoy, x, ya):
    """上板 GDP 同比折年率曲线。"""
    # GDP 同比折年率曲线（上板）
    pts_a = []
    for i, v in enumerate(yoy):
        if v is None:
            continue
        pts_a.append((x(i), ya(v)))
    if len(pts_a) >= 2:
        dr.line(pts_a, fill=(30, 80, 160, 255), width=4)

def _cycle_bands(dr, bands, n, x_total, x, y0b, y1b):
    """下板各周期归一化相位曲线与未来 ±1σ 区间阴影带（区间推演，非点预测）。"""
    # 下板：各周期归一化曲线
    for c, band in bands.items():
        if not band:
            continue
        arr = [float(v) for v in band if v is not None]
        if len(arr) < 8:
            continue
        sd = float(np.std(arr))
        if sd <= 0:
            continue
        col = _CYCLE_COLORS.get(c, (80, 80, 80))
        pts_b = []
        for i, v in enumerate(band):
            if v is None or i >= n:
                continue
            zz = max(-1.0, min(1.0, float(v) / (2 * sd)))
            yy = y0b + (1 - (zz + 1) / 2) * (y1b - y0b)
            pts_b.append((x(i), yy))
        if len(pts_b) >= 2:
            dr.line(pts_b, fill=(col[0], col[1], col[2], 220), width=3)
            # 未来阴影带（±1σ 区间推演）
            last_v = float(arr[-1])
            hi_v = (last_v + sd) / (2 * sd)
            lo_v = (last_v - sd) / (2 * sd)
            lo_z = max(-1.0, min(1.0, lo_v))
            hi_z = max(-1.0, min(1.0, hi_v))
            y_hi = y0b + (1 - (hi_z + 1) / 2) * (y1b - y0b)
            y_lo = y0b + (1 - (lo_z + 1) / 2) * (y1b - y0b)
            x_start = x(n - 1)
            x_end = x(x_total - 1)
            dr.polygon([(x_start, y_lo), (x_end, y_lo), (x_end, y_hi), (x_start, y_hi)],
                       fill=(col[0], col[1], col[2], 40))

def _cycle_nodes(dr, nodes, dates, yoy, x, ya, y0a, y1b, W, f_s):
    """历史关键节点竖线 + 事件名标签（两行错开，避免长标签重叠）。"""
    # 历史节点竖线 + 标签（两行错开，避免长标签重叠）
    for k, nd in enumerate(nodes or []):
        d = str(nd.get("date", ""))
        # 找最近季度
        idx = max((i for i, dd in enumerate(dates) if str(dd) <= d), default=None)
        if idx is None:
            continue
        xx = x(idx)
        dr.line([(xx, y0a - 8), (xx, y1b)], fill=(200, 40, 40, 200), width=2)
        yy_d = ya(yoy[idx] if yoy[idx] is not None else 0)
        dr.ellipse([xx - 7, yy_d - 7, xx + 7, yy_d + 7], fill=(200, 40, 40, 255))
        if f_s:
            mname = str(nd.get("name", "")).split("(")[0]
            lbl = "%s%s" % (str(nd.get("date", ""))[:4], mname[:4])
            bb = dr.textbbox((0, 0), lbl, font=f_s)
            tw = bb[2] - bb[0]
            lx = xx - tw - 12 if xx > W * 0.78 else xx + 6
            dr.text((lx, y0a + 16 + (k % 2) * 36), lbl, fill=(200, 40, 40, 255), font=f_s)

def _cycle_xlabels(dr, n, x, dates, f_s, H, pad_b, FUTURE_Q, x_total, W):
    """x 轴日期标签与未来区间推演标注。"""
    # x 轴日期标签
    for i in range(0, n, max(1, n // 9)):
        if f_s:
            dr.text((x(i) - 30, H - pad_b + 14), str(dates[i])[:7],
                    fill=(120, 126, 134, 255), font=f_s)
    if f_s:
        f_lbl = "未来%d季度(区间推演)" % FUTURE_Q
        bb = dr.textbbox((0, 0), f_lbl, font=f_s)
        dr.text((x(x_total - 1) - (bb[2] - bb[0]) - 4, H - pad_b + 14), f_lbl,
                fill=(150, 100, 40, 255), font=f_s)

def _cycle_legend(dr, pad_l, f_s, H, pad_b, bands):
    """图例（中文，独立一行，位于日期标签之下）。"""
    # 图例（中文，独立一行，位于日期标签之下）
    leg = [("GDP同比折年率", (30, 80, 160))]
    leg += [("相位：%s" % _CYCLE_ZH[c], _CYCLE_COLORS[c])
            for c in _CYCLE_COLORS if bands.get(c)]
    lx = pad_l
    for name, col in leg:
        if f_s:
            dr.rectangle([lx, H - pad_b + 44, lx + 26, H - pad_b + 68],
                          fill=(col[0], col[1], col[2], 255))
            dr.text((lx + 34, H - pad_b + 42), name, fill=(60, 66, 74, 255), font=f_s)
        lx += 40 + len(name) * 26


def render_macro_cycle_chart(curves, nodes=None, out_path=None, dpi=(300, 300)):
    """多周期共振 300 DPI 复合大图（PIL，纯渲染零 I/O 除写文件）。

    上板：美国实际 GDP 同比折年率（真实序列）；下板：各周期滤波相位曲线（归一化 ±2σ）。
    历史关键节点竖线+事件名标注贯穿两板；右侧未来 8 季度相位区间阴影带（±1σ 区间推演，非点预测）。
    返回图片路径；PIL 缺失或数据不足返回 None。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        log.warning("[cycle] 图片渲染 PIL 不可用: %s", e)
        return None
    if not curves or curves.get("status") != "ok":
        log.warning("[cycle] 无曲线数据，不渲染大图")
        return None
    dates, yoy, bands = curves.get("dates"), curves.get("gdp_yoy"), curves.get("bands") or {}
    n = len(dates or [])
    if n < 40:
        log.warning("[cycle] 序列过短（%d）不渲染", n)
        return None
    FUTURE_Q = 8
    W, H = 2400, 1400
    pad_l, pad_r, pad_t, pad_b = 90, 130, 80, 240
    f_t = _cjk_font(40)
    f = _cjk_font(24)
    f_s = _cjk_font(18)
    bg = Image.new("RGBA", (W, H), (248, 249, 251, 255))
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dr = ImageDraw.Draw(ov)
    x_total = n + FUTURE_Q

    def x(i):
        return pad_l + (i / (x_total - 1)) * (W - pad_l - pad_r)

    # 上板 GDP 同比；下板周期相位
    y0a, y1a = pad_t, int(H * 0.47)      # 上板纵区间
    y0b, y1b = int(H * 0.55), H - pad_b  # 下板纵区间
    valid = [v for v in yoy if v is not None]
    if not valid:
        return None
    ymin, ymax = min(valid), max(valid)
    if ymax <= ymin:
        ymax = ymin + 1
    m = 0.12 * (ymax - ymin)
    ymin, ymax = ymin - m, ymax + m

    def ya(v):
        return y0a + (1 - (v - ymin) / (ymax - ymin)) * (y1a - y0a)

    _cycle_grid(dr, x, ya, pad_l, pad_r, W, ymin, ymax, f, f_s)
    _cycle_titles(dr, pad_l, f_t, f, H)
    _cycle_gdp(dr, yoy, x, ya)
    _cycle_bands(dr, bands, n, x_total, x, y0b, y1b)
    _cycle_nodes(dr, nodes, dates, yoy, x, ya, y0a, y1b, W, f_s)
    _cycle_xlabels(dr, n, x, dates, f_s, H, pad_b, FUTURE_Q, x_total, W)
    _cycle_legend(dr, pad_l, f_s, H, pad_b, bands)

    img = Image.alpha_composite(bg, ov)
    if out_path is None:
        out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))), "data")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "macro_cycle_%d.png" % int(time.time() * 1000))
    try:
        img.save(out_path, dpi=dpi)
    except Exception as e:
        log.warning("[cycle] 大图保存失败: %s", e)
        return None
    log.info("[cycle] 大图生成 %s (%dx%d dpi=%s)", out_path, W, H, dpi)
    return out_path
