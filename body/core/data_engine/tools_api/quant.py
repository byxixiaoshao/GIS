import datetime
import json
import logging
import re
import threading
import time
from body.utils import timeutil
from body.core.data_engine import stock_engine as se
from body.core.crawler import quant_calc as qc
from .db import get_conn, log
from .commodities import _SINA_GLOBAL_SYMBOL, _sina_global_hist
from .cycle import get_recent_history
from .markets import _FOREX_PAIRS, _FX_IMPACT_NOTE, _sina_fx, _yf_batch

_TS_SNAP_TTL = 3600  # 科技行情快照 1h 内可用（服务重启后 DB 加载兜底）


def _ts_load_snap(name):
    """读情报快照（snap_ 前缀，tools.db cache 表）。返回 {"value","ts"} 或 None。"""
    try:
        conn = get_conn("shared")
        try:
            row = conn.execute("SELECT value, ts FROM cache WHERE key=?",
                               ("snap_" + name,)).fetchone()
            if not row:
                return None
            return {"value": json.loads(row["value"]), "ts": float(row["ts"] or 0)}
        finally:
            conn.close()
    except Exception:
        return None


def _ts_save_snap(name, value):
    """写情报快照到 shared.db cache 表（尽力而为，绝不抛异常）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         ("snap_" + name, json.dumps(value, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


_TS_BG = set()
_TS_BG_LOCK = threading.Lock()


def _ts_bg_once(name, target):
    """后台线程安全启动，同名任务去重。"""
    with _TS_BG_LOCK:
        if name in _TS_BG:
            return
        _TS_BG.add(name)

    def _run():
        try:
            target()
        except Exception:
            pass
        finally:
            with _TS_BG_LOCK:
                _TS_BG.discard(name)

    threading.Thread(target=_run, daemon=True).start()


def _ts_force_refresh():
    """后台强制刷新：删快照后重抓（避开快照兜底分支，真正拉新）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("DELETE FROM cache WHERE key='snap_tech_sector'")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    get_tech_sector_data()


def get_tech_sector_data():
    """get_tech_sector_data（实现迁 monitor/domains/ai/tools.py，功能域拆分）。"""
    from body.intel.ai.tools import get_tech_sector_data as _f
    return _f()



def get_tech_news(limit=10):
    """get_tech_news（实现迁 monitor/domains/ai/tools.py，功能域拆分）。"""
    from body.intel.ai.tools import get_tech_news as _f
    return _f(limit=limit)



def get_forex_data():
    """核心汇率对实时行情（美元指数、USDCNY、JPY、EURUSD）。返回极简 JSON 字符串。

    每个汇率对强制携带 impact_note（汇率变动对进出口及外资流向的影响）。
    返回 {"pairs":[{symbol,name,rate,change_pct,impact_note}], "impact_note":...}。
    """
    symbols = [p["symbol"] for p in _FOREX_PAIRS]
    quotes = {}
    try:
        quotes = _yf_batch(symbols)
    except Exception as e:
        log.warning("汇率 yfinance 批量拉取失败: %s", e)
    pairs = []
    for p in _FOREX_PAIRS:
        q = quotes.get(p["symbol"]) or {}
        rate, prev = q.get("last"), q.get("prev")
        if rate and prev:
            chg = round((rate - prev) / prev * 100, 2)
            pairs.append({"symbol": p["symbol"], "name": p["name"],
                          "rate": round(rate, 4), "change_pct": chg,
                          "impact_note": p.get("note") or _FX_IMPACT_NOTE,
                          "source": "yfinance"})
        else:  # yfinance 缺失 → 新浪回退
            pairs.append(_sina_fx(p["sina"], p["symbol"], p["name"],
                                  p.get("note") or _FX_IMPACT_NOTE))
    return json.dumps({"pairs": pairs, "impact_note": _FX_IMPACT_NOTE},
                      ensure_ascii=False)


def get_forex_pair(code):
    """查单个汇率对（供 --search / ForexAgent 定向查询）。code 如 'USDCNY'/'JPY'/'EURUSD'/'DXY'。

    返回 {found:bool, pair:{...}}。code 模糊匹配 yfinance 代码或展示名。
    """
    data = json.loads(get_forex_data())
    c = str(code or "").strip().upper()
    aliases = {"DXY": "DX-Y.NYB", "USDCNY": "USDCNY=X", "USDJPY": "JPY=X",
               "JPY": "JPY=X", "EURUSD": "EURUSD=X", "USDCNH": "USDCNH=X",
               "EURJPY": "EURJPY=X", "GBPUSD": "GBPUSD=X", "AUDUSD": "AUDUSD=X",
               "USDCAD": "CAD=X", "USDCHF": "CHF=X", "CAD": "CAD=X",
               "CHF": "CHF=X", "CNY": "USDCNY=X", "CNH": "USDCNH=X"}
    target = aliases.get(c, c)
    for p in data["pairs"]:
        if p["symbol"].upper() == target or p["name"].upper() == c \
                or target.rstrip("=X").upper() in p["symbol"].upper():
            return json.dumps({"found": True, "pair": p}, ensure_ascii=False)
    return json.dumps({"found": False, "query": code}, ensure_ascii=False)


def get_fx_currencies():
    """get_fx_currencies（实现迁 monitor/domains/fx/tools.py，功能域拆分）。"""
    from body.intel.fx.tools import get_fx_currencies as _f
    return _f()



def get_fx_history(base="USD", quote="CNY", days=365):
    """get_fx_history（实现迁 monitor/domains/fx/tools.py，功能域拆分）。"""
    from body.intel.fx.tools import get_fx_history as _f
    return _f(base=base, quote=quote, days=days)



# ================= 精确计算桥接（quant_calc） =================
# Agent 经这些 quant_* 工具获得真值；数值一律由 quant_calc 纯函数算出，
# 本层只做 JSON 序列化与调用留痕，供报告层引用，杜绝 LLM 编造数字。

def _quant_bridge(name, fn, payload):
    """统一桥接：记录调用 -> 调 quant_calc -> 记录结果状态 -> 回 JSON。"""
    log.info("[quant] call %s args=%s", name, payload)
    try:
        res = fn(**payload)
    except TypeError as e:
        res = {"status": "blocked", "reason": "参数不匹配: %s" % e}
    log.info("[quant] result %s status=%s", name, res.get("status"))
    return json.dumps(res, ensure_ascii=False)


def quant_real_rate(nominal, cpi):
    """费雪实际利率 (1+nominal)/(1+cpi)-1。"""
    return _quant_bridge("quant_real_rate", qc.real_rate,
                         {"nominal": nominal, "cpi": cpi})


def get_gold_nasdaq_closes(days=90):
    """黄金(GC=F)/纳指ETF(QQQ) 30 日相关性输入（实现迁 monitor/domains/gold/tools.py，S3 黄金域）。"""
    from body.intel.gold.tools import get_gold_nasdaq_closes as _f
    return _f(days=days)


def quant_corr_30d(series_a, series_b):
    """两列序列（如黄金/纳指ETF）的 30 日 Pearson 相关系数。"""
    return _quant_bridge("quant_corr_30d", qc.rolling_corr_30d,
                         {"series_a": series_a, "series_b": series_b})


def quant_rsi(prices, period=14):
    """Wilder RSI。"""
    return _quant_bridge("quant_rsi", qc.rsi, {"prices": prices, "period": period})


def quant_macd(prices):
    """MACD(12,26,9)。"""
    return _quant_bridge("quant_macd", qc.macd, {"prices": prices})


def quant_npv(rate, cashflows):
    """净现值 sum(cf_t/(1+rate)^t)。"""
    return _quant_bridge("quant_npv", qc.npv,
                         {"rate": rate, "cashflows": cashflows})


def _asset_hist_closes(asset, days):
    """取标的日线收盘序列：yfinance 优先，限流/空时回退境内新浪源。

    asset 为行情代码（GC=F/QQQ/^GSPC/sh510300/NVDA）；yfinance 无数据时：
    - 商品按新浪外盘期货映射回退（GC=F -> gold -> hf_GC 日K）；
    - A股/指数/ETF（sh/sz）走新浪 CN_MarketDataService 日K；
    - 美股走新浪 US_MinKService 日K。
    """
    import re
    try:
        hist = json.loads(get_recent_history([asset], days=days))
    except Exception as e:
        log.warning("历史取数失败（%s）: %s", asset, e)
        hist = {}
    closes = (hist.get("histories") or {}).get(asset) or []
    if closes:
        return closes
    key = re.sub(r"=.*$", "", (asset or "").upper())
    # T61：XAUUSD=X 现货黄金 → 新浪现货黄金（XAU，gold_spot）日线回退。
    # yfinance 限流时 `_atr_price` 依赖的 quant_asset_volatility 曾因此 blocked（fail-open 无风控），
    # 现货黄金 ATR 用新浪 XAU 日线可算（境内直连，与 GC 期金日线波动近似）。
    if key in ("XAUUSD", "XAU"):
        key = "XAU"
    # 裸 6 位 A股/ETF 代码规范到 sh/sz 前缀（5/6 开→sh，其余→sz），
    # 否则 A股分支正则 (SH|SZ)\d{6} 不匹配、误入美股分支返回空（如 159915/511010）。
    if re.fullmatch(r"\d{6}", key):
        key = ("SH" if key[0] in ("5", "6") else "SZ") + key
    for code, sym in _SINA_GLOBAL_SYMBOL.items():
        if sym.upper() == key:
            return [c for _, c in _sina_global_hist(code)]
    # A股 / 指数 / 场内 ETF：新浪 CN_MarketDataService 日K（境内直连）
    if re.fullmatch(r"(SH|SZ)\d{6}", key):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_cn(key.lower(), datalen=min(max(days, 30), 400))
            cs = [float(c) for c in df["close"].tolist() if c is not None]
            if cs:
                return cs
        except Exception as e:
            log.warning("A股日K回退失败(%s): %s", asset, e)
    # 美股 / 美股 ETF：新浪 US_MinKService 日K
    if re.fullmatch(r"[A-Z0-9.\^\-]+", key) and not key.startswith(("SH", "SZ")):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_us(key)
            cs = [float(c) for c in df["close"].tolist() if c is not None]
            if cs:
                return cs
        except Exception as e:
            log.warning("美股日K回退失败(%s): %s", asset, e)
    return closes


def quant_asset_volatility(asset, window=120, vol_method="sample"):
    """标的自身日收益波动率（日 std，非年化）。数据不足 -> blocked。

    asset 为行情代码（如 GC=F / QQQ / ^GSPC），取近 window+30 个交易日收盘算日收益 std。
    黄金等商品在 yfinance 限流时回退新浪外盘期货日线，境内可算。
    vol_method: "sample"（默认，固定样本标准差）| "ewma"（EWMA λ≈0.94）。
    """
    from body.core.crawler import monte_carlo
    try:
        closes = _asset_hist_closes(asset, window + 30)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    res = monte_carlo.daily_volatility(closes, window=window, vol_method=vol_method)
    log.info("[quant] asset_volatility %s method=%s -> %s", asset, vol_method, res.get("status"))
    return json.dumps(res, ensure_ascii=False)


def quant_asset_returns(asset, window=250):
    """标的自身历史真实日收益数组（Bootstrap 重采样源）。数据不足 -> blocked。

    复用 _asset_hist_closes（yfinance→新浪多级回退），不新建抓取；
    收益池供 monte_carlo_price_paths(returns=...) 重采样（非正态尾部，非 AI 生成）。
    """
    import numpy as np
    try:
        closes = _asset_hist_closes(asset, window + 1)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    if len(closes) < 3:
        return json.dumps({"status": "blocked",
                           "reason": "历史样本不足（%d 个收盘）" % len(closes)},
                          ensure_ascii=False)
    a = np.asarray(closes, dtype=float)
    rets = np.diff(a) / a[:-1]
    rets = rets[np.isfinite(rets)]
    if rets.size < monte_carlo_min_returns():
        return json.dumps({"status": "blocked",
                           "reason": "日收益样本不足 %d < %d" % (rets.size, monte_carlo_min_returns())},
                          ensure_ascii=False)
    log.info("[quant] asset_returns %s -> n=%d", asset, rets.size)
    return json.dumps({"status": "ok",
                       "returns": [round(float(x), 6) for x in rets.tolist()],
                       "n": int(rets.size)}, ensure_ascii=False)


# ===================== 归因完整性（attribution completeness）typed 引擎 =====================
# 分工（Agents propose / typed code computes）：LLM 只定性推演方向，
# 归因三键（beta_alpha / event_timing / technical_volume）由本模块从原始真值计算，绝不估算。
# 任一分量数据不足 -> 该键 None（fail-open 标注），绝不伪造数值；全部缺失即归因不完整。

# 基准默认映射：外汇 -> 美元指数，其余（黄金/原油/股票）-> 标普 500（不新建抓取）。
_BETA_BENCH_DEFAULT = {"USDCNY=X": "DX-Y.NYB", "USDCNH=X": "DX-Y.NYB",
                       "EURUSD=X": "DX-Y.NYB", "JPY=X": "DX-Y.NYB"}


def _default_benchmark(asset):
    """归因 beta 的默认基准：外汇 -> DX-Y.NYB，其余 -> ^GSPC。"""
    return _BETA_BENCH_DEFAULT.get(str(asset or "").upper(), "^GSPC")


def _bench_closes(bench, days):
    """基准日线：指定基准取不到时回退 SPY（标普 500 ETF 代理，新浪美股日 K 可取）。

    ^GSPC 指数在新浪 US 日 K 无映射（yfinance 限流时取不到），SPY 与其相关性 ~0.99，
    作为标普 500 代理可算归因 beta（不伪造，明确标注基准代理）。"""
    c = _asset_hist_closes(bench, days)
    if c:
        return c, bench
    if str(bench).upper() != "SPY":
        c2 = _asset_hist_closes("SPY", days)
        if c2:
            return c2, "SPY"
    return c, bench


def _norm_rsi(res):
    """quant_rsi 的 value 可能是 Fraction（exact/denom 大整数），归一化为 0-100 float。"""
    if not isinstance(res, dict):
        return res
    v = res.get("value")
    if isinstance(v, dict) and v.get("exact") is not None:
        try:
            from fractions import Fraction
            num = v["exact"]
            den = v.get("denom")
            val = float(Fraction(num) if den is None else Fraction(num, den))
            return {"status": "ok", "value": round(val, 2)}
        except Exception:
            return res
    if isinstance(v, (int, float)):
        return {"status": "ok", "value": round(float(v), 2)}
    return res


def quant_beta_alpha(asset, benchmark=None):
    """标的 vs 基准日收益的最小二乘回归：beta/alpha/r2。样本 <30 -> blocked。

    复用 _asset_hist_closes（yfinance→新浪多级回退），不新建抓取；
    benchmark 缺省按 _default_benchmark 映射（外汇→美元指数，其余→标普 500）。
    """
    import numpy as np
    bench = benchmark or _default_benchmark(asset)
    try:
        from body.core.data_engine import tools_api as _ta
        ca = _ta._asset_hist_closes(asset, 200)
        cb, bench_used = _bench_closes(bench, 200)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    if len(ca) < 31 or len(cb) < 31:
        return json.dumps({"status": "blocked",
                           "reason": "历史样本不足 asset=%d bench=%d" % (len(ca), len(cb))},
                          ensure_ascii=False)
    a = np.asarray(ca[-120:], dtype=float)
    b = np.asarray(cb[-120:], dtype=float)
    n = min(len(a), len(b))
    a, b = a[-n:], b[-n:]
    ra = np.diff(a) / a[:-1]
    rb = np.diff(b) / b[:-1]
    ra = ra[np.isfinite(ra)]
    rb = rb[np.isfinite(rb)]
    n = min(len(ra), len(rb))
    ra, rb = ra[-n:], rb[-n:]
    if n < 30:
        return json.dumps({"status": "blocked",
                           "reason": "日收益样本不足 %d < 30" % n}, ensure_ascii=False)
    vx = rb.var()
    if vx <= 0:
        return json.dumps({"status": "blocked", "reason": "基准波动为零（无回归意义）"},
                          ensure_ascii=False)
    beta = float(np.cov(ra, rb)[0, 1] / vx)
    alpha = float(ra.mean() - beta * rb.mean())
    r2 = float(np.corrcoef(ra, rb)[0, 1] ** 2)
    log.info("[quant] beta_alpha %s vs %s -> beta=%.3f n=%d", asset, bench_used, beta, n)
    return json.dumps({"status": "ok", "asset": asset, "benchmark": bench_used,
                       "beta": round(beta, 4), "alpha": round(alpha, 5),
                       "r2": round(r2, 4), "n": int(n)}, ensure_ascii=False)


def _event_timing_hits(cal, now_dt, window):
    """近 window 小时（或 24 小时内临近）的高影响事件过滤。

    返回 [(datetime, event)] 候选（主函数取最近一次）；无命中返回空列表。
    """
    hit = []
    for e in (cal.get("events") or []):
        ts = e.get("time")
        if not ts:
            continue
        try:
            t = datetime.datetime.strptime(str(ts), "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        dh = (now_dt - t).total_seconds() / 3600.0
        # 近 window 小时内已发生，或 24 小时内临近（未发生）
        if -24 <= dh <= window:
            hit.append((t, e))
    return hit


def _event_timing_moves(asset, t):
    """事件日前后标的移动量（typed 真值，非 LLM）。

    返回 (pre_move, post_move, direction)；行情不可对齐时相应为 None（不伪造）。
    """
    dated = _asset_hist_dated(asset, days=60)
    pre_move = post_move = direction = None
    p0 = p1 = p2 = None
    if len(dated) >= 3:
        ds = t.strftime("%Y-%m-%d")
        idx_before = idx_after = None
        for i, (d, _c) in enumerate(dated):
            if str(d)[:10] < ds:
                idx_before = i
        for i, (d, _c) in enumerate(dated):
            if str(d)[:10] >= ds:
                idx_after = i
                break
        if idx_before is not None and idx_before >= 1:
            p0 = float(dated[idx_before - 1][1])
            p1 = float(dated[idx_before][1])
        if idx_after is not None:
            p2 = float(dated[idx_after][1])
        if p0 and p1 and p0 > 0 and p1 > 0:
            pre_move = round((p1 - p0) / p0, 5)
        if pre_move is not None and p2 and p1 and p1 > 0:
            post_move = round((p2 - p1) / p1, 5)
            direction = ("up" if post_move > 0 else ("down" if post_move < 0 else "flat"))
    return pre_move, post_move, direction


def quant_event_timing(asset, window=72):
    """近 window 小时重大事件（macro_events 高影响）时点 vs 标的行情前/后移动。

    无事件 -> {"status": "ok", "event": None}（非 blocked，表示无时点信号）；
    事件存在但行情日期无法对齐 -> event 含 event_time/title，pre_move/post_move=None
    （不伪造移动方向）。事件用 macro_data.get_macro_calendar（macro_events 落库），
    行情复用 _asset_hist_closes / get_recent_history，不新建抓取。
    """
    from body.core.data_engine import macro_data
    now_s = timeutil.now_local()
    try:
        now_dt = datetime.datetime.strptime(now_s, "%Y-%m-%d %H:%M:%S")
    except Exception:
        now_dt = datetime.datetime.now()
    ndays = max(2, window // 24 + 2)
    cal = macro_data.get_macro_calendar(days=ndays, impact="high", limit=50)
    hit = _event_timing_hits(cal, now_dt, window)
    if not hit:
        return json.dumps({"status": "ok", "event": None}, ensure_ascii=False)
    t, e = max(hit, key=lambda x: x[0])  # 最近一次事件
    pre_move, post_move, direction = _event_timing_moves(asset, t)
    _note = (None if (pre_move is not None and post_move is not None)
             else ("事件尚未发生或无次日行情，仅给事件前走势" if pre_move is not None
                   else "行情日期未对齐，移动量未估算"))
    log.info("[quant] event_timing %s window=%s -> event=%s pre=%s post=%s",
             asset, window, bool(e), pre_move, post_move)
    return json.dumps({"status": "ok", "event": {
        "time": t.strftime("%Y-%m-%d %H:%M:%S"),
        "title": e.get("title"), "currency": e.get("currency"),
        "impact": e.get("impact"), "pre_move": pre_move,
        "post_move": post_move, "direction": direction, "note": _note}},
        ensure_ascii=False)


def _asset_hist_dated(asset, days=60):
    """带日期的日线序列 [(date, close)]：yfinance → 新浪商品/A股/美股多级回退。

    返回空列表表示不可得（不伪造日期）；新浪源含 date（商品 GlobalFuturesDailyKLine、
    A股/美股 stock_engine 日 K），供事件时点对齐使用。"""
    import re
    try:
        h = json.loads(get_recent_history([asset], days=days))
        hs = (h.get("histories") or {}).get(asset) or []
        ds = (h.get("dates") or {}).get(asset) or []
        if hs and ds and len(hs) == len(ds):
            return [(str(d), float(c)) for d, c in zip(ds, hs)]
    except Exception:
        pass
    key = re.sub(r"=.*$", "", (asset or "").upper())
    if key in ("XAUUSD", "XAU"):
        key = "XAU"
    if re.fullmatch(r"\d{6}", key):
        key = ("SH" if key[0] in ("5", "6") else "SZ") + key
    for code, sym in _SINA_GLOBAL_SYMBOL.items():
        if sym.upper() == key:
            d = _sina_global_hist(code)
            if d:
                return d[-days:]
    if re.fullmatch(r"(SH|SZ)\d{6}", key):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_cn(key.lower(), datalen=min(max(days, 30), 400))
            rows = [(str(r["date"]), float(r["close"])) for _, r in df.iterrows()
                    if r.get("close") is not None]
            if rows:
                return rows[-days:]
        except Exception:
            pass
    if re.fullmatch(r"[A-Z0-9.\^\-]+", key) and not key.startswith(("SH", "SZ")):
        try:
            from body.core.data_engine import stock_engine as se
            df = se.fetch_daily_us(key)
            rows = [(str(r["date"]), float(r["close"])) for _, r in df.iterrows()
                    if r.get("close") is not None]
            if rows:
                return rows[-days:]
        except Exception:
            pass
    return []


def _asset_hist_volume_ratio(asset):
    """近 20 交易日均量比（近 5 日 / 前 15 日）。量取不到 -> None（不伪造）。"""
    try:
        import yfinance as yf
        h = yf.Ticker(asset).history(period="40d", interval="1d")
        if h is None or h.empty or "Volume" not in h:
            return None
        vols = [float(v) for v in h["Volume"].dropna().tolist() if v and v > 0]
        if len(vols) < 20:
            return None
        recent = sum(vols[-5:]) / 5
        prior = sum(vols[-20:-5]) / 15
        if prior <= 0:
            return None
        return round(recent / prior, 3)
    except Exception as e:
        log.info("[quant] volume_ratio %s 不可得: %s", asset, type(e).__name__)
        return None


def quant_technical_volume(asset):
    """技术面+量能快照：RSI(14) + MACD(12,26,9) + 近 20 日均量比。

    rsi/macd 复用 quant_rsi/quant_macd（收盘）；量缺失 -> vol_ratio=None（仍给 rsi/macd，
    不伪造量能）；收盘样本 <26 -> blocked。"""
    try:
        from body.core.data_engine import tools_api as _ta
        closes = _ta._asset_hist_closes(asset, 100)
    except Exception as e:
        return json.dumps({"status": "blocked", "reason": "历史取数失败: %s" % e},
                          ensure_ascii=False)
    if len(closes) < 26:
        return json.dumps({"status": "blocked",
                           "reason": "历史样本不足 %d < 26" % len(closes)},
                          ensure_ascii=False)
    rsi = _norm_rsi(json.loads(quant_rsi(closes, period=14)))
    macd = json.loads(quant_macd(closes))
    vol_ratio = _ta._asset_hist_volume_ratio(asset)
    log.info("[quant] technical_volume %s -> rsi=%s", asset, (rsi or {}).get("status"))
    return json.dumps({"status": "ok", "asset": asset,
                       "rsi": rsi, "macd": macd, "vol_ratio": vol_ratio},
                      ensure_ascii=False)


def monte_carlo_min_returns():
    """历史收益样本门槛（与 monte_carlo.MIN_BOOTSTRAP_SAMPLES 同步）。"""
    from body.core.crawler import monte_carlo
    return int(getattr(monte_carlo, "MIN_BOOTSTRAP_SAMPLES", 60))


def quant_monte_carlo(current_price, volatility, days=7, simulations=10000,
                      event_shock=None, render_chart=0, returns=None,
                      vol_model="hist", jump=None):
    """蒙特卡洛概率推演（GBM 全向量化）：预测未来价格区间。

    event_shock: {"prob","drift_shift","vol_multiplier","decay_rate"}（LLM 假设）或 None；
    render_chart: 0=仅数值 JSON；1=生成价格路径区间图并返回路径；
    returns: 历史真实日收益（Bootstrap 重采样源，见 quant_asset_returns）；
    vol_model: "hist"（固定 std）| "garch"（GARCH(1,1) 动态波动率，失败回退 hist）；
    jump: {"lambda","jump_mean","jump_std"}（默认关，跳跃扩散尾部增强）。
    返回 {"worst_case_5pct","median_50pct","best_case_95pct","probability_up",
          "chart_path","baseline_pct","event_shock_applied"} 或
          {"status":"blocked","reason":...}。
    """
    from body.core.crawler import monte_carlo
    log.info("[quant] call monte_carlo s0=%s vol=%s days=%s n=%s shock=%s render=%s returns=%s vol_model=%s jump=%s",
             current_price, volatility, days, simulations, event_shock, render_chart,
             (None if returns is None else len(returns)), vol_model, jump)
    res = monte_carlo.monte_carlo_price_paths(
        current_price, volatility, days=days, simulations=simulations,
        event_shock=event_shock, render_chart=render_chart, returns=returns,
        vol_model=vol_model, jump=jump)
    log.info("[quant] result monte_carlo status=%s", res.get("status", "ok"))
    return json.dumps(res, ensure_ascii=False)


# ===================== 预期差（Expectation Gap）引擎 =====================
# 分工（用户确认，不混用）：宏观日历 = 绝对预期差（forecast vs actual，typed 判定）；
# 新闻文本 = 辅助判断市场情绪偏向（鹰/鸽 + FedWatch 加息概率）。任一真值缺失 → blocked，
# 绝不回退 LLM 填补（防幻觉铁律）。

# 事件类型 → 宏观日历匹配规则（country + title 关键词）+ gap 口径 + 新闻检索词
