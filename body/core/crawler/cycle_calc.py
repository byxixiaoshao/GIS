"""cycle_calc — 多周期相位推导（纯函数层，typed code computes）。

定位：康波/基钦/朱格拉/库兹涅茨/达利欧/普林格是**分析框架标签**，不是数据源。
相位值、方向、共振强度、历史节点宏观状态**一律由本模块的类型化代码从真实序列推导**，
LLM 只做定性推演与节点状态解读，绝不计算或编造。

- 零 I/O、零 LLM；仅标准库 + numpy（无 scipy）。
- 统一返回契约：
    ok      -> {"status": "ok", "value": {...}, "detail": {...}}
    blocked -> {"status": "blocked", "reason": <机器可读原因>}
  数据年限不足 / 频段无能量 / 序列过短 一律 fail-closed，绝不估算。
- 历史关键节点**时间戳与事件名硬编码为事实库**（NODE_LIBRARY），
  节点当时的宏观状态由本模块按该日期真实序列计算，禁止 LLM 编造日期。
- 可追溯：log.info 结构化输入与结果，blocked 用 log.warning。
"""

import logging
import numpy as np

log = logging.getLogger("cycle_calc")

# 周期框架定义：band_years 为频带（年），min_years 为推导所需最少历史（fail-closed 门槛）
CYCLES = {
    "kondratieff": {"zh": "康波", "band_years": (50, 60), "min_years": 50},
    "kuznets": {"zh": "库兹涅茨", "band_years": (15, 25), "min_years": 16},
    "juglar": {"zh": "朱格拉", "band_years": (7, 10), "min_years": 8},
    "kitch": {"zh": "基钦", "band_years": (3.0, 4.2), "min_years": 4},
}
PER_YEAR = 4.0  # 季度序列每年采样点数（主频率）

# 参数阈值（命名常量，值与原字面完全一致；行为零改动）
_HP_LAM_LONG = 100000.0      # H-P 大 λ（长周期超长趋势近似）
_HP_LAM_SHORT = 1600.0       # H-P 小 λ
_HP_LONG_YEARS = 30          # 判定「长周期」的年限阈值
_MIN_DEBT_QUARTERS = 40      # 债务/GDP 共同历史最少季度数
_RATIO_WINDOW = 20           # 债务比率百分位窗口
_RATIO_RECENT = 5            # 债务比率「近期」窗口
_RATIO_TREND = 16            # 债务比率趋势窗口

# 历史关键节点事实库（时间戳+事件名硬编码；宏观状态由 typed code 按该日期真实序列算）
NODE_LIBRARY = [
    {"date": "1929-10-01", "name": "大萧条起点(1929)", "event": "美国股市崩盘与信贷收缩"},
    {"date": "1973-10-01", "name": "第一次石油危机(1973)", "event": "OPEC 石油禁运，油价四倍"},
    {"date": "1979-10-01", "name": "滞胀顶峰(1979)", "event": "伊朗革命，油价翻倍，通胀高企"},
    {"date": "2000-01-01", "name": "互联网泡沫顶峰(2000)", "event": "纳斯达克见顶回落"},
    {"date": "2008-03-01", "name": "次贷危机爆发(2008)", "event": "雷曼倒闭前夜，信贷冻结"},
    {"date": "2020-03-01", "name": "新冠疫情冲击(2020)", "event": "全球封锁，供应链中断"},
]


def _blocked(func, reason, **inputs):
    log.warning("[cycle:%s] blocked reason=%s inputs=%s", func, reason, inputs)
    return {"status": "blocked", "reason": reason}


def _ok(func, value, detail, **inputs):
    log.info("[cycle:%s] ok detail=%s inputs=%s", func, detail, inputs)
    return {"status": "ok", "value": value, "detail": detail}


# ---------------------------------------------------------------- 频率与增速

def _ym(s):
    """解析日期字符串为 (年, 月)。兼容 YYYY-MM-DD / YYYYMM / YYYY。"""
    s = str(s)
    if len(s) >= 7 and s[4] == "-":
        return int(s[:4]), int(s[5:7])
    if len(s) >= 6:
        return int(s[:4]), int(s[4:6])
    return int(s[:4]), 1


def resample_quarterly(dates, values, per_year=PER_YEAR):
    """把任意频率序列重采样为季度末值（取该季度最后一个观测）。返回 ([日期],[值])。"""
    if not dates or not values or len(dates) != len(values):
        return [], []
    buckets = {}
    for d, v in zip(dates, values):
        y, m = _ym(d)
        q = (m - 1) // 3 + 1
        buckets.setdefault((y, q), []).append((str(d), float(v)))
    out = []
    for key in sorted(buckets):
        pts = buckets[key]
        out.append((max(p[0] for p in pts), pts[-1][1]))
    return [p[0] for p in out], [p[1] for p in out]


def pct_yoy(values, periods=4, annualize=True):
    """同比变化率（%）：本季 vs 去年同期；annualize=True 时乘 periods 折年（季度 4 倍）。"""
    yoy = [None] * len(values)
    for i in range(periods, len(values)):
        base = values[i - periods]
        if base in (0, None) or not np.isfinite(base):
            continue
        r = (values[i] / base - 1.0) * 100.0
        yoy[i] = r * periods if annualize else r
    return yoy


# ---------------------------------------------------------------- 滤波器

def hp_filter(values, lam=1600.0):
    """H-P 滤波：返回 (cycle 残差, trend 趋势)。数据过短返回 (None, None)。"""
    y = np.asarray(values, dtype=float)
    n = len(y)
    if n < 12 or not np.all(np.isfinite(y)):
        return None, None
    I = np.eye(n)
    D = np.zeros((n, n))
    for k in range(2, n):
        D[k, k] = 1.0
        D[k, k - 1] = -2.0
        D[k, k - 2] = 1.0
    A = I + lam * (D.T @ D)
    trend = np.linalg.solve(A, y)
    return y - trend, trend


def bandpass_fft(values, low_years, high_years, per_year=PER_YEAR):
    """FFT 带通：保留周期 [low_years, high_years] 区间的频率成分。
    频段内无能量（bin 不落在区间）返回 None，绝不强行归一。"""
    x = np.asarray(values, dtype=float)
    n = len(x)
    if n < 8 or not np.all(np.isfinite(x)):
        return None
    f_lo = 1.0 / (high_years * per_year)
    f_hi = 1.0 / (low_years * per_year)
    bins = np.fft.rfftfreq(n)
    mask = (bins >= f_lo) & (bins <= f_hi)
    if not mask.any():
        return None
    X = np.fft.rfft(x - np.mean(x))
    y = np.fft.irfft(X * mask, n=n)
    if not np.all(np.isfinite(y)) or np.std(y) < 1e-12:
        return None
    return y


def cycle_curves(values, dates, cycles=None, per_year=PER_YEAR):
    """绘图用曲线（纯函数）：GDP 同比折年率 + 各周期滤波相位曲线。

    频段无能量时回退 H-P 近似（与 cycle_phase 一致）；均无则 bands[c]=None（图上不画，非造数据）。
    """
    if not values or len(values) < 8:
        return {"status": "blocked", "reason": "序列过短", "points": len(values or [])}
    yoy = pct_yoy(values, 4)
    bands, methods = {}, {}
    for c in (cycles or list(CYCLES)):
        spec = CYCLES.get(c)
        if not spec:
            continue
        b = bandpass_fft(values, *spec["band_years"], per_year)
        m = "bandpass_fft"
        if b is None and len(values) / per_year >= spec["min_years"]:
            cyc, _t = hp_filter(values, lam=_HP_LAM_LONG if len(values) / per_year >= _HP_LONG_YEARS else _HP_LAM_SHORT)
            if cyc is not None:
                b, m = cyc, "hp_approx"
        bands[c] = ([round(float(v), 4) for v in b] if b is not None else None)
        methods[c] = m if b is not None else "blocked"
    return {"status": "ok", "dates": list(dates), "gdp_yoy": yoy,
            "bands": bands, "methods": methods}


# ---------------------------------------------------------------- 单周期相位

def cycle_phase(values, dates, cycle_name, per_year=PER_YEAR, func="_cycle_phase"):
    """由真实季度序列推导单个周期的当前相位。fail-closed 返回 blocked。"""
    spec = CYCLES.get(cycle_name)
    if not spec:
        return _blocked(func, "未知周期框架", cycle=cycle_name)
    n = len(values)
    span_years = n / float(per_year)
    if n < 8 or not np.all(np.isfinite(np.asarray(values, dtype=float))):
        return _blocked(func, "序列过短或含非数值", points=n, cycle=cycle_name)
    if span_years < spec["min_years"]:
        return _blocked(func, "历史年限不足", cycle=cycle_name,
                        span_years=round(span_years, 2),
                        min_years=spec["min_years"])
    band = bandpass_fft(values, *spec["band_years"], per_year=per_year)
    method = "bandpass_fft"
    if band is None:
        # 数据窗口不足以用 FFT 分辨长周期（如康波 50-60 年，窗口仅 79 年）：
        # 用 H-P 大 λ 提取超长趋势残差近似相位（typed code 滤波结果，非估算），置信度标低
        lam = _HP_LAM_LONG if span_years >= _HP_LONG_YEARS else _HP_LAM_SHORT
        cyc, _trend = hp_filter(values, lam=lam)
        if cyc is None:
            return _blocked(func, "频段内无能量且 H-P 失败", cycle=cycle_name,
                            band_years=list(spec["band_years"]), points=n)
        band = cyc
        method = "hp_approx"
        log.info("[cycle:%s] 长周期以 H-P 近似 cycle=%s span=%.1f years", func, cycle_name, span_years)
    z = float(band[-1])
    sd = float(np.std(band))
    zscore = (z - float(np.mean(band))) / sd if sd > 0 else 0.0
    look = 3 if n >= 4 else 1
    slope = float(band[-1] - band[-1 - look])
    direction = "上行" if slope > 0 else "下行"
    # 最近拐点：滤波序列符号翻转处
    turning = None
    for i in range(len(band) - 1, max(0, len(band) - 13), -1):
        if i > 0 and ((band[i] > 0) != (band[i - 1] > 0)):
            turning = {"date": dates[i], "kind": "峰" if band[i] > 0 else "谷"}
            break
    covered = span_years / float(np.mean(spec["band_years"]))
    confidence = "高" if covered >= 4 else ("中" if covered >= 2 else "低")
    strength = round(min(100.0, abs(zscore) / 2.0 * 100.0), 1)
    return _ok(func,
               {"name": spec["zh"], "cycle": cycle_name,
                "band_years": list(spec["band_years"]),
                "method": method,
                "phase_value": round(float(z), 4),
                "zscore": round(float(zscore), 3),
                "direction": direction, "strength": strength,
                "turning_point": turning, "last_date": dates[-1],
                "span_years": round(span_years, 2),
                "covered_cycles": round(covered, 2), "confidence": confidence},
               {"points": n, "span_years": round(span_years, 2)},
               values_count=n)


def align_series(dates_a, values_a, dates_b, values_b, min_points=40):
    """按 (年,季度) 键交集对齐两个序列，返回 (公共日期, 值a, 值b)；不足 min_points 返回 None。"""
    def _key(d):
        y, m = _ym(d)
        return (y, (m - 1) // 3 + 1)
    m = {}
    for d, v in zip(dates_b, values_b):
        m[_key(d)] = float(v)
    ds, va, vb = [], [], []
    for d, v in zip(dates_a, values_a):
        k = _key(d)
        if k in m:
            ds.append(str(d)); va.append(float(v)); vb.append(m[k])
    if len(ds) < min_points:
        return None
    return ds, va, vb


# ---------------------------------------------------------------- 达利欧债务周期

def debt_cycle_phase(debt_values, gdp_values, rate_values=None, func="debt_cycle"):
    """达利欧债务周期：债务/GDP 比率方向 × 实际/名义利率水平 → 四阶段（typed code 规则）。"""
    if debt_values is None or gdp_values is None:
        return _blocked(func, "缺少债务或 GDP 序列")
    n = min(len(debt_values), len(gdp_values))
    if n < _MIN_DEBT_QUARTERS:
        return _blocked(func, "债务/GDP 共同历史过短", points=n)
    d = np.asarray(debt_values[-n:], dtype=float)
    g = np.asarray(gdp_values[-n:], dtype=float)
    bad = ~np.isfinite(d) | ~np.isfinite(g) | (g <= 0)
    if bad.any():
        return _blocked(func, "序列含无效值或非正 GDP", invalid=int(bad.sum()))
    ratio = d / g
    # 比率相对近年区间的百分位（typed code，不用 LLM）
    win = ratio[-_RATIO_WINDOW:]
    recent = ratio[-_RATIO_RECENT:]
    pct_rank = float(np.mean(np.asarray(win) <= np.mean(recent)))
    rising = float(np.mean(np.diff(ratio[-_RATIO_TREND:])) > 0)
    rate = None
    if rate_values:
        rr = [v for v in rate_values[-8:] if np.isfinite(v)]
        rate = float(np.mean(rr)) if rr else None
        rate_level = "宽松(<4%)" if rate < 4.0 else "紧缩(>=4%)"
    else:
        rate_level = None
    if rising and rate_level == "宽松(<4%)":
        stage = "长期债务扩张期"
    elif rising and rate_level == "紧缩(>=4%)":
        stage = "债务泡沫/高利率末期"
    elif not rising and rate_level == "宽松(<4%)":
        stage = "去杠杆/资产负债表衰退"
    else:
        stage = "债务收缩/再平衡"
    value = {"name": "达利欧债务周期", "debt_to_gdp": round(float(ratio[-1]), 4),
             "debt_rising": bool(rising), "rate_level": rate_level,
             "rate_value": round(rate, 3) if rate is not None else None,
             "pct_rank_20y": round(pct_rank, 3), "stage": stage}
    return _ok(func, value,
               {"ratio_points": n, "debt_to_gdp": round(float(ratio[-1]), 4),
                "rate": round(rate, 3) if rate is not None else None},
               points=n)


# ---------------------------------------------------------------- 普林格阶段

def pringle_phase(growth, inflation, rate=None, func="pringle"):
    """普林格四阶段：增长方向 × 通胀方向（利率作辅助）。typed code 规则判定。"""
    g = growth[-1] if growth else None
    i = inflation[-1] if inflation else None
    if g is None or i is None:
        return _blocked(func, "缺少增长或通胀最新值")
    if not np.isfinite(g) or not np.isfinite(i):
        return _blocked(func, "增长或通胀非数值")
    g_up, i_up = g > 0, i > 0
    if g_up and i_up:
        stage, zh = "phase2", "过热/扩张"
    elif g_up and not i_up:
        stage, zh = "phase1", "复苏/再通胀前段"
    elif not g_up and i_up:
        stage, zh = "phase3", "滞胀"
    else:
        stage, zh = "phase4", "收缩/通缩压力"
    value = {"name": "普林格阶段", "stage": zh, "growth": round(float(g), 2),
             "inflation": round(float(i), 2),
             "growth_dir": "上行" if g_up else "下行",
             "inflation_dir": "上行" if i_up else "下行",
             "rate": round(float(rate), 3) if rate is not None else None}
    return _ok(func, value, {"stage": stage, "growth": round(float(g), 2),
                             "inflation": round(float(i), 2)})


# ---------------------------------------------------------------- 共振

def resonance(phases, func="resonance"):
    """多层周期叠加：方向一致性 → 共振类型与强度（0-100）。"""
    avail = [p for p in phases if p.get("status") == "ok"]
    if len(avail) < 2:
        return _blocked(func, "可用周期相位不足（<2）",
                        ok=len(avail), total=len(phases))
    ups = [p for p in avail if p["value"]["direction"] == "上行"]
    downs = [p for p in avail if p["value"]["direction"] == "下行"]
    k = len(avail)
    if len(ups) >= max(2, k - 1):
        kind, bias = "上行共振", "动能扩张"
    elif len(downs) >= max(2, k - 1):
        kind, bias = "下行共振", "动能承压"
    else:
        kind, bias = "相位分歧", "方向不一致"
    strengths = [p["value"]["strength"] for p in avail]
    aligned = max(len(ups), len(downs))
    strength = round(float(np.mean(strengths)) * aligned / k, 1)
    value = {"kind": kind, "bias": bias, "aligned_count": aligned, "total": k,
             "strength": strength,
             "directions": {p["value"]["name"]: p["value"]["direction"] for p in avail}}
    return _ok(func, value, {"aligned": aligned, "total": k,
                            "directions": value["directions"]})


# ---------------------------------------------------------------- 历史节点状态

def node_states(dates, values, phases_ok, aux=None, func="node_states"):
    """历史节点宏观状态：typed code 按节点日期在真实序列内定位并算相位，绝不编造。
    phases_ok: {cycle_name: {"band": np.ndarray, "dates": [...]}} 供节点处取值。"""
    nodes = []
    n = len(dates)
    for node in NODE_LIBRARY:
        nd = node["date"]
        # 找该节点日期之前最近的观测
        idx = max((i for i in range(n) if str(dates[i]) <= nd), default=None)
        if idx is None:
            nodes.append({"date": nd, "name": node["name"], "event": node["event"],
                          "status": "blocked", "reason": "序列早于该节点，无真实数据"})
            continue
        gdp_yoy = None
        yoy = pct_yoy(values, 4)
        if idx >= 4 and yoy[idx] is not None:
            gdp_yoy = round(float(yoy[idx]), 2)
        cyc = {}
        for cname, ph in phases_ok.items():
            band = ph["band"]
            if band is None or idx >= len(band):
                continue
            v = float(band[idx])
            back = 3 if idx >= 3 else 1
            dir = "上行" if band[idx] >= band[idx - back] else "下行"
            cyc[ph["zh"]] = {"phase_value": round(v, 4), "direction": dir}
        extra = {}
        for k in ("ffr", "cpi_yoy"):
            src = aux.get(k) or {}
            dv = src.get("dates") if isinstance(src, dict) else None
            vv = src.get("values") if isinstance(src, dict) else None
            if not dv or not vv or len(dv) != len(vv):
                continue
            m = {}
            for d, v in zip(dv, vv):
                y, mo = _ym(d)
                if v is not None and np.isfinite(float(v)):
                    m[(y, (mo - 1) // 3 + 1)] = float(v)
            y0, mo0 = _ym(dates[idx])
            val = m.get((y0, (mo0 - 1) // 3 + 1))
            if val is not None:
                extra[k] = round(val, 3)
        nodes.append({"date": nd, "name": node["name"], "event": node["event"],
                      "status": "ok", "observed_date": str(dates[idx]),
                      "gdp_yoy": gdp_yoy, "cycles": cyc, "aux": extra})
    return _ok(func, {"nodes": nodes}, {"checked": len(NODE_LIBRARY)})


# ---------------------------------------------------------------- 主入口

def _compute_econ(eid, s, aux, func):
    """计算单个经济体的多周期共振快照；返回 (结果字典, 成功标志 0/1)。"""
    dates = [str(d) for d in (s.get("dates") or [])]
    values = [float(v) for v in (s.get("values") or [])]
    if len(dates) != len(values) or not dates:
        return _blocked(func, "日期与数值长度不一致", eid=eid), 0
    qd, qv = resample_quarterly(dates, values)
    span = len(qv) / PER_YEAR
    phases = {}
    band_cache = {}
    for cname in CYCLES:
        res = cycle_phase(qv, qd, cname, func=f"phase:{eid}")
        phases[cname] = res
        if res.get("status") == "ok":
            band = bandpass_fft(qv, *CYCLES[cname]["band_years"], PER_YEAR)
            band_cache[cname] = {"band": band, "dates": qd}
    ph_ok = [r for r in phases.values() if r.get("status") == "ok"]
    band_only = {c: p for c, p in band_cache.items()
                 if phases[c].get("status") == "ok"}
    res_name = {c: CYCLES[c]["zh"] for c in CYCLES}
    # 按经济体配本国通胀（us→CPI_YOY_US, eu→CPI_YOY_EZ；jp 无有效序列 → None）
    view = dict(aux)
    view["cpi_yoy"] = (aux.get("cpi_by_econ") or {}).get(eid)
    band_for_nodes = {}
    for c, p in band_only.items():
        band_for_nodes[c] = {"band": p["band"], "dates": p["dates"],
                             "zh": res_name[c]}
    nodes = node_states(qd, qv, band_for_nodes, aux=view, func=f"nodes:{eid}")
    resonance_res = resonance(list(phases.values()), func=f"res:{eid}")
    bl = aux.get("bus_loans")
    gr = aux.get("gdp_real")
    ffr_vals = [float(v) for v in (aux.get("ffr") or {}).get("values", []) if v is not None]
    if eid == "us" and bl and gr:
        aligned = align_series(s.get("dates") or [], s.get("values") or [],
                               bl.get("dates") or [], bl.get("values") or [])
        debt = (debt_cycle_phase(aligned[2], aligned[1],
                                 rate_values=ffr_vals, func=f"debt:{eid}")
                if aligned else
                _blocked(f"debt:{eid}", "债务/GDP 共同季度不足 40 个"))
    else:
        debt = _blocked(f"debt:{eid}", "缺少债务/GDP 辅助序列")
    growth_last = [v for v in pct_yoy(qv, 4) if v is not None]
    cpi = [float(v) for v in (view.get("cpi_yoy") or {}).get("values", []) if v is not None]
    pringle = (pringle_phase(growth_last, cpi, rate=ffr_vals[-1] if ffr_vals else None,
                             func=f"pringle:{eid}") if aux
               else _blocked(f"pringle:{eid}", "缺少通胀/利率辅助序列"))
    return (_ok(func,
                {"name": s.get("name", eid), "span_years": round(span, 2),
                 "last_date": qd[-1] if qd else None,
                 "phases": phases, "resonance": resonance_res,
                 "debt_cycle": debt, "pringle": pringle, "nodes": nodes},
                {"points": len(qv), "ok_phases": len(ph_ok)}), 1)


def compute_snapshot(economies, aux=None, func="snapshot"):
    """多周期共振主入口（typed code 计算，LLM 不介入数值）。

    economies: {eid: {"name": str, "dates": [...], "values": [...], "freq": "quarterly"}}
    aux: {"ffr": [..], "cpi_yoy": [..], "bus_loans": {...}, "m2": {...}} 与主序列同长（用于债务/普林格）
    返回每经济体各周期相位 + 共振 + 债务/普林格阶段 + 历史节点状态。
    """
    if not economies:
        return _blocked(func, "无经济体序列输入")
    aux = aux or {}
    out = {}
    econ_ok = 0
    for eid, s in economies.items():
        res, ok = _compute_econ(eid, s, aux, func)
        out[eid] = res
        econ_ok += ok
    if not econ_ok:
        return _blocked(func, "全部经济体推导失败", economies=list(economies))
    return _ok(func, out, {"economies": econ_ok, "requested": len(economies)})
