"""共享量化层 · Monte Carlo 引擎（S5 拆分）。

从 finance_macro/core_engine.py 迁入 fetch_monte_carlo（纯计算概率推演）。
取数辅助暂委托 core_engine（GBM/OU 全向量化模拟，数值由 typed code 计算，不伪造）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging, math
log = logging.getLogger("_shared.quant")
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})


def _load_mc_modules():
    """动态加载 monitor/monte_carlo.py 与 tools_api 为独立模块（供 fetch 调用）。

    tools_api 内部 plain import（activity/monte_carlo）需 monitor/ 在 sys.path；
    返回 (_mc, _tools)；加载失败抛异常，由调用方转 error。
    """
    import importlib.util as _ilu
    import sys as _sys
    _mp = os.path.join(ROOT, "body", "core", "crawler", "monte_carlo.py")
    _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
    _pkg = os.path.join(ROOT, "body", "core", "data_engine", "tools_api", "__init__.py")
    _mon_dir = os.path.join(ROOT, "body")
    if _mon_dir not in _sys.path:
        _sys.path.insert(0, _mon_dir)  # tools_api 内部 plain import（activity/monte_carlo）
    _spec = _ilu.spec_from_file_location("_monte_carlo", _mp)
    _mc = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mc)
    if os.path.exists(_pkg):
        import body.core.data_engine.tools_api as _tools
    else:
        _tspec = _ilu.spec_from_file_location("_tools_api", _tp)
        _tools = _ilu.module_from_spec(_tspec)
        _tspec.loader.exec_module(_tools)
    return _mc, _tools

def _fetch_price(_tools, asset, current_price):
    """取标的当前价（try 内逻辑，失败抛异常由调用方转 blocked）。

    黄金（GC=F/GOLD/XAUUSD）走商品行情；其余先查本地宇宙库（search_asset），
    查不到走新浪 A股/ETF 实时价（T1 回退，休市返回最近成交价）。
    返回 price（可能 None=取不到，由调用方转 blocked）。
    """
    if str(asset).upper() in ("GC=F", "GOLD", "XAUUSD"):
        comm = json.loads(_tools.get_commodities())
        return (comm.get("gold") or {}).get("price")
    s = _tools.search_asset(asset)
    if isinstance(s, str):
        s = json.loads(s)
    price = ((s.get("asset") or {}).get("price_or_nav"))
    # T1 回退：债基/货基/小盘 ETF 不在本地宇宙库（search_asset 查不到），
    # 走新浪 A股/ETF 实时价（休市返回最近成交价），避免稳健类资产拟算不了。
    if not price:
        q = _tools._sina_cn_quote(asset)
        if q:
            price = q[0]
    return price

def _fetch_volatility(_tools, asset, window, vol_method):
    """取标的自身日波动率（json 解析，失败抛异常由调用方转 blocked）。"""
    return json.loads(_tools.quant_asset_volatility(asset, window=window, vol_method=vol_method))

def _apply_fedwatch(_tools, event_shock):
    """use_fedwatch=1 时自动取 CME 加息概率，按「市场已部分计价」调整事件冲击
    （prob 下限=计价概率、drift 折减剩余冲击），确定性非 LLM。

    返回 (fedwatch_info, event_shock)；取数失败 fedwatch_info={"error": ...}（继续，不 blocked）。
    """
    fedwatch_info = None
    try:
        fr = json.loads(_tools.get_cme_fedwatch_consensus())
        if fr.get("status") == "ok" and fr.get("hike_25bp_pct") is not None:
            _hike = float(fr["hike_25bp_pct"])
            _priced = min(max(_hike, 0.0), 100.0) / 100.0
            fedwatch_info = {"hike_25bp_pct": _hike, "priced": round(_priced, 4),
                             "meeting_date": fr.get("next_meeting_date"),
                             "source": fr.get("source")}
            _es = dict(event_shock) if isinstance(event_shock, dict) else {}
            _es["prob"] = max(float(_es.get("prob", 0) or 0), _priced)
            _es["drift_shift"] = float(_es.get("drift_shift", 0) or 0) * (1.0 - _priced)
            _es.setdefault("vol_multiplier", 1.0)
            event_shock = _es
    except Exception as e:
        fedwatch_info = {"error": "fedwatch 取数失败: %s" % e}
    return fedwatch_info, event_shock

def _fetch_garch_returns(_tools, asset, vol_model):
    """garch 需真实日收益（quant_asset_returns，Bootstrap 重采样源）；取不到则回退 hist（None）。"""
    returns = None
    if vol_model == "garch":
        try:
            _rr = json.loads(_tools.quant_asset_returns(asset))
            if _rr.get("status") == "ok":
                returns = _rr.get("returns")
        except Exception as e:
            log.warning("garch returns 取数失败: %s", e)
    return returns

def _save_mc_prediction(asset, days, price, r):
    """T32：ok 结果落库 mc_predictions，供事后回填 actual_price 与校准对比（尽力而为，不影响返回）。"""
    try:
        if isinstance(r, dict) and r.get("probability_up") is not None:
            _trade_engine().save_mc_prediction(str(asset), days, {
                "current_price": price, "p5": r.get("worst_case_5pct"),
                "p50": r.get("median_50pct"), "p95": r.get("best_case_95pct"),
                "probability_up": r.get("probability_up")})
    except Exception as e:
        log.debug("mc_predictions 存档失败: %s", e)


def fetch_monte_carlo(asset="GC=F", days=7, simulations=10000, current_price=None,
                      event_shock=None, render_chart=0, use_fedwatch=0,
                      target_price=None, drift_model="gbm",
                      mean_price=None, reversion_speed=0.1, reversion_band=None,
                      vol_method="sample", window=120, vol_model="hist",
                      jump=None, vol_style="scale"):
    """概率推演（Monte Carlo，确定性非 LLM）：取标的当前价 + 自身日波动率 → 概率区间。

    复用 monitor/tools_api（取价 + quant_asset_volatility）+ monitor/monte_carlo
    （GBM 全向量化模拟），与 WebUI 同一来源，不新建抓取。
    fail-closed：数据不足/参数非法返回 blocked，绝不估算。
    event_shock: {"prob","drift_shift","vol_multiplier"}（LLM 提议的事件冲击假设）。
    target_price/drift_model/mean_price/reversion_speed/reversion_band: T3 目标价 + T4 均值回归。
    vol_method: "sample"（默认）| "ewma"（EWMA λ≈0.94），波动率估计方法。
    window: 波动率估计窗口（交易日数，默认 120）。
    vol_model: "hist"（默认）| "garch"（GARCH(1,1)，需真实日收益；失败回退 hist 不 blocked）。
    jump: {"lambda","jump_mean","jump_std"} 或 None（默认关）：泊松跳跃叠加。
    vol_style: "scale"（默认，整体缩放）| "additive"（事件超额波动加法式）。
    """
    # 0/None 均视作「未设」（与 current_price=0=自动 的哨兵约定一致，mcp 层也传 0）
    if not target_price:
        target_price = None
    if not mean_price:
        mean_price = None
    if not reversion_band:
        reversion_band = None
    _mp = os.path.join(ROOT, "body", "core", "crawler", "monte_carlo.py")
    _tp = os.path.join(ROOT, "body", "core", "data_engine", "tools_api.py")
    _pkg = os.path.join(ROOT, "body", "core", "data_engine", "tools_api", "__init__.py")
    if not os.path.exists(_mp) or (not os.path.exists(_tp) and not os.path.exists(_pkg)):
        return {"status": "error", "reason": "monitor/monte_carlo.py 或 tools_api 不存在"}
    try:
        _mc, _tools = _load_mc_modules()
    except Exception as e:
        return {"status": "error", "reason": "monte_carlo 加载失败: %s" % e}
    price = current_price
    if not price:
        try:
            price = _fetch_price(_tools, asset, current_price)
        except Exception as e:
            return {"status": "blocked", "reason": "取当前价失败: %s" % e}
    if not price:
        return {"status": "blocked", "reason": "当前价取不到（数据源限流/休市），不伪造"}
    try:
        vol = _fetch_volatility(_tools, asset, window, vol_method)
    except Exception as e:
        return {"status": "blocked", "reason": "波动率失败: %s" % e}
    if vol.get("status") != "ok":
        return {"status": "blocked", "reason": vol.get("reason", "波动率不可算")}
    # fedwatch 参与（用户确认 2026-12-10）：use_fedwatch=1 时自动取 CME 加息概率，
    # 按“市场已部分计价”调整事件冲击（prob 下限=计价概率、drift 折减剩余冲击），确定性非 LLM。
    fedwatch_info = None
    if int(use_fedwatch or 0):
        fedwatch_info, event_shock = _apply_fedwatch(_tools, event_shock)
    # garch 需真实日收益（quant_asset_returns，Bootstrap 重采样源）；取不到则回退 hist
    returns = _fetch_garch_returns(_tools, asset, vol_model)
    try:
        r = _mc.monte_carlo_price_paths(price, vol["volatility"], days=days,
                                        simulations=simulations, event_shock=event_shock,
                                        render_chart=render_chart, title=str(asset),
                                        target_price=target_price, drift_model=drift_model,
                                        mean_price=mean_price, reversion_speed=reversion_speed,
                                        reversion_band=reversion_band, returns=returns,
                                        vol_model=vol_model, jump=jump, vol_style=vol_style)
    except Exception as e:
        return {"status": "error", "reason": "模拟失败: %s" % e}
    if fedwatch_info:
        if isinstance(r, dict):
            r = dict(r)
            r["fedwatch"] = fedwatch_info
    # T32：ok 结果落库 mc_predictions，供事后回填 actual_price 与校准对比（尽力而为，不影响返回）
    _save_mc_prediction(asset, days, price, r)
    return r
