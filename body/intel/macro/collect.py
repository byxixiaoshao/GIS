"""macro域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_macro_calendar, fetch_credit_liquidity, fetch_employment, fetch_macro_cycle。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def fetch_macro_calendar(days=7, impact="", limit=60, refresh=False):
    """宏观数据日历（ForexFactory 本周 + macro_events 落库，确定性非 LLM）。

    days: 未来天数（1-31）；impact: 高影响过滤（high/medium/low，空=全部）；
    limit 上限 100。events=[{time,currency,impact,title,forecast,previous}]；
    forecast 在公布后为实际值（FF 惯例）。空/不可达 → blocked（fail-closed）。
    """
    _md = _load_macro_data()
    if _md is None:
        return {"status": "blocked", "reason": "macro_data 加载失败"}
    try:
        # lag_decision 增量：本地水位线新鲜 → SKIP ingest（省网络；与 3600s 节流互补）。
        # decide 用本地已入库最新事件日期作水位线：==today → skip（新鲜不重抓），
        # 落后 ≤max_lag → incremental（正常追加），落后过多 → full（重抓全量）。
        # fail-open：增量决策任何异常（如模块缺失）→ 回退正常 ingest，不塌抓取。
        _skip_ingest = False
        try:
            from body.independent import lag_decision as _ld
            _cal = _md.get_macro_calendar(
                days=max(1, min(int(days or 7), 31)), impact=None, limit=100)
            _ev_dates = []
            for _e in (_cal.get("events") or []):
                try:
                    _ev_dates.append(datetime.datetime.strptime(
                        str(_e.get("time", "")), "%Y-%m-%d %H:%M").date())
                except (ValueError, TypeError):
                    pass  # 非标准时间戳跳过（不影响水位线）
            _local_max = max(_ev_dates) if _ev_dates else None
            _cal_days = [datetime.date.today() - datetime.timedelta(days=_i)
                         for _i in range(max(1, min(int(days or 7), 31)) - 1, -1, -1)]
            _dec = _ld.decide(_local_max, _cal_days, max_lag=7)
            if _dec.mode == "skip":
                _skip_ingest = True
                log.info("宏观日历增量 SKIP: lag=%d", _dec.lag)
        except Exception as _e:
            log.warning("宏观日历增量决策失败（回退 ingest）: %s", _e)
        if refresh or (not _skip_ingest and (time.time() - _MACRO_CAL_LAST["ts"] > 3600)):
            _md.ingest_macro_calendar()  # 只抓 FF 本周日历（FRED/VIX 慢，不在此链）
            _MACRO_CAL_LAST["ts"] = time.time()
    except Exception as e:
        log.warning("宏观日历 ingest 失败: %s", e)
    try:
        _days = max(1, min(int(days or 7), 31))
        d = _md.get_macro_calendar(days=_days,
                                   impact=(str(impact or "").strip() or None),
                                   limit=max(1, min(int(limit or 60), 100)))
        events = d.get("events") or []
        if not events:
            return {"status": "blocked", "reason": "宏观日历为空（FF 不可达/未入库）",
                    "days": _days, "events": []}
        return {"status": "ok", "days": _days, "impact": impact or "all",
                "count": len(events), "events": events,
                "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    except Exception as e:
        return {"status": "blocked", "reason": str(e)[:120]}


_CREDIT_FRED_SIDS = ["BAMLH0A0HYM2", "SOFR", "DGS10", "DGS30", "DGS3MO", "DGS2"]
_CREDIT_CACHE = {"ts": 0.0, "data": None}



def fetch_credit_liquidity():
    """信用/流动性深度（FRED 免 key CSV，确定性非 LLM）。

    HY OAS BAMLH0A0HYM2（20 日变化 / 5 年分位 / state tight|neutral|wide）+ SOFR
    + 美债曲线利差（10Y-3M / 10Y-2Y / 30Y-10Y）。5 分钟 TTL 缓存；
    HY 利差取不到 → blocked（fail-closed，不估算）。
    """
    now = time.time()
    if _CREDIT_CACHE["data"] is not None and (now - _CREDIT_CACHE["ts"]) < 300:
        return _CREDIT_CACHE["data"]
    series = {}
    for sid in _CREDIT_FRED_SIDS:
        series[sid] = _fred_csv_tail(sid)
        time.sleep(0.55)
    hy = series.get("BAMLH0A0HYM2") or []
    if not hy:
        return {"status": "blocked", "reason": "HY 利差取不到（fail-closed）"}
    hy_val = hy[-1][1]
    hy_20d = round(hy_val - hy[-21][1], 2) if len(hy) > 21 else None
    hist = [v for _, v in hy][-1250:]
    pct = round(sum(1 for v in hist if v <= hy_val) / len(hist) * 100, 1) if hist else None
    if hy_val > 4.0 or (hy_20d is not None and hy_20d > 0.4):
        state = "wide"
    elif hy_val < 2.5:
        state = "tight"
    else:
        state = "neutral"

    def _last(s):
        return s[-1][1] if s else None

    d10, d30, d3, d2 = (_last(series.get(k)) for k in ("DGS10", "DGS30", "DGS3MO", "DGS2"))

    def _spread(a, b):
        return round(a - b, 2) if (a is not None and b is not None) else None

    sofr = series.get("SOFR")
    sofr_val = _last(sofr)
    out = {"status": "ok", "as_of": hy[-1][0],
           "hy_oas": {"value": round(hy_val, 2), "change_20d": hy_20d,
                       "pct_5y": pct, "state": state},
           "sofr": {"value": round(sofr_val, 2) if sofr_val is not None else None},
           "curve": {"dgs10": d10, "dgs30": d30, "dgs3mo": d3, "dgs2": d2,
                     "spread_10y_3m": _spread(d10, d3), "spread_10y_2y": _spread(d10, d2),
                     "spread_30y_10y": _spread(d30, d10)},
           "source": "fred_csv"}
    _CREDIT_CACHE.update({"ts": now, "data": out})
    return out


_SNAP_TTL = 7 * 86400  # 情报快照最长可用 7 天（服务重启后 DB 加载兜底，不伪造）



def fetch_employment(country="us", spark_points=40):
    """就业指标快照（11 国/地区，客观抓取非 LLM）。

    复用 monitor/macro_data.get_employment_snapshot（不新建抓取，与 WebUI 就业面板同一来源）。
    country: us/cn/de/fr/eu/jp/gb/kr/au/ca/hk；非法值回退 us。
    返回 {status, country, count, entries}，entries 每项含 sid/name/unit/latest/date/prev/delta/spark；
    无数据 status=blocked，绝不估算。
    """
    try:
        import sys as _sys
        _mon_dir = os.path.join(ROOT, "body")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _pkg = os.path.join(ROOT, "body", "core", "data_engine", "macro_data", "__init__.py")
        if os.path.exists(_pkg):
            import body.core.data_engine.macro_data as _md
        else:
            import importlib.util as _ilu
            _tp = os.path.join(ROOT, "body", "core", "data_engine", "macro_data.py")
            if not os.path.exists(_tp):
                return {"status": "error", "reason": "monitor/macro_data.py 不存在"}
            _spec = _ilu.spec_from_file_location("_macro_data", _tp)
            _md = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_md)
    except Exception as e:
        return {"status": "error", "reason": "macro_data 加载失败: %s" % e}
    try:
        entries = _md.get_employment_snapshot(country=country, spark_points=spark_points)
    except Exception as e:
        return {"status": "blocked", "reason": "就业快照不可得: %s" % e}
    out = {"status": "ok" if entries else "blocked",
           "country": country,
           "count": len(entries),
           "entries": entries}
    # T7 时点不一致标注：各指标参考日不同（月度失业率 vs 周度初请），跨度过大时提示
    # 非同一时点快照，横向/纵向比较需注意时效差（避免误把不同日期当同期）。
    _dates = sorted(str(e.get("date"))[:10] for e in entries if e.get("date"))
    if _dates:
        try:
            from datetime import date as _date
            _span = (_date.fromisoformat(_dates[-1]) - _date.fromisoformat(_dates[0])).days
            out["date_range"] = {"earliest": _dates[0], "latest": _dates[-1],
                                 "span_days": _span, "distinct_dates": len(set(_dates))}
            if _span >= 30:
                out["timepoint_warning"] = ("各指标参考日跨度 %d 天（月度/周度发布节奏不同，共 %d 个不同日期），"
                                            "非同一时点快照，横向比较需注意时效差" % (_span, len(set(_dates))))
        except Exception as e:
            out["date_range"] = {"error": str(e)[:120]}
    # §3 就业分歧（#6/#11）：CCSA vs ICSA 方向分歧（typed code，CCSA 为准）；仅美国有意义
    try:
        out["employment_divergence"] = _md.get_employment_divergence(country=country)
    except Exception as e:
        out["employment_divergence"] = {"divergence": "mixed", "data_insufficient": True,
                                        "direction_note": "就业分歧计算失败: %s" % e}
    return out



def fetch_macro_cycle(economies=None, with_curves=False, render_chart=False):
    """多周期共振相位（宏观周期研究室，客观计算非 LLM）。

    复用 monitor/tools_api.quant_cycle_phase + get_cycle_curves（委托 cycle_calc typed code 计算）：
    康波/基钦/朱格拉/库兹涅茨/达利欧/普林格相位、共振强度、历史节点宏观状态。
    economies: 默认 None→tools_api CYCLE_ECON_CURRENT（含 us/eu/jp/cn）；中国 GDP 已接入东财源。
    with_curves: 附绘图曲线（GDP 同比 + 各周期滤波）。render_chart: 生成 300DPI 大图并返回路径。
    返回 {status, economies, count, phases[, curves][, chart_path]}；数据不足 status=blocked，绝不估算。
    """
    try:
        import importlib.util as _ilu
        import sys as _sys
        _mon_dir = os.path.join(ROOT, "body")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _pkg = os.path.join(ROOT, "body", "core", "data_engine", "tools_api", "__init__.py")
        if os.path.exists(_pkg):
            import body.core.data_engine.tools_api as _ta
        else:
            _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
            if not os.path.exists(_tp):
                return {"status": "error", "reason": "monitor/tools_api.py 不存在"}
            _spec = _ilu.spec_from_file_location("_tools_api", _tp)
            _ta = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_ta)
    except Exception as e:
        return {"status": "error", "reason": "tools_api 加载失败: %s" % e}
    try:
        import json as _json
        snap = _json.loads(_ta.quant_cycle_phase(economies=economies))
        if snap.get("status") != "ok":
            return {"status": "blocked", "reason": snap.get("reason", "周期数据不可得")}
        out = {"status": "ok", "economies": list(snap["value"].keys()),
               "count": len(snap["value"]), "phases": snap}
        if with_curves:
            try:
                out["curves"] = _json.loads(_ta.get_cycle_curves())
            except Exception as e:
                out["curves"] = {"status": "blocked", "reason": str(e)}
        if render_chart:
            try:
                from body.core.crawler import cycle_calc as _cc
                from body.core.crawler import monte_carlo as _mc
                us = (out.get("curves") or {}).get("us") or {}
                if us.get("status") == "ok":
                    out["chart_path"] = _mc.render_macro_cycle_chart(us, nodes=_cc.NODE_LIBRARY)
                else:
                    out["chart_path"] = None
            except Exception as e:
                out["chart_path"] = None
                out["chart_error"] = str(e)
        return out
    except Exception as e:
        return {"status": "blocked", "reason": "周期快照不可得: %s" % e}


