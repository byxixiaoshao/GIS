import datetime
import json
import logging
import re
import time
from curl_cffi import requests as creq
from body.utils import net
from .db import _WSCN_MACRO_URL, log
from .commodities import get_commodities_history
from .news_query import search_news

_CONSENSUS_EVENT_RULES = {
    "fomc": {"country": "美国", "kw": ["fomc利率决策"], "kind": "rate", "news_kw": "加息"},
    "rate": {"country": "美国", "kw": ["fomc利率决策"], "kind": "rate", "news_kw": "加息"},
    "fed": {"country": "美国", "kw": ["fomc利率决策"], "kind": "rate", "news_kw": "加息"},
    "cpi": {"country": "美国", "kw": ["cpi同比"], "exclude": ["核心"], "kind": "pct", "news_kw": "美国 CPI 通胀"},
    # 核心CPI：总体/核心分离判定（§十）；kw 用「核心cpi」同时覆盖「核心cpi同比」等变体
    "core cpi": {"country": "美国", "kw": ["核心cpi"], "exclude": ["环比"], "kind": "pct", "news_kw": "美国 CPI 通胀"},
    "nfp": {"country": "美国", "kw": ["非农"], "exclude": ["劳动力", "生产力", "成本"], "kind": "pct", "news_kw": "非农"},
    "nonfarm": {"country": "美国", "kw": ["非农"], "exclude": ["劳动力", "生产力", "成本"], "kind": "pct", "news_kw": "非农"},
    "ppi": {"country": "美国", "kw": ["ppi同比"], "kind": "pct", "news_kw": "美国 PPI 生产者价格"},
    "pmi": {"country": "美国", "kw": ["pmi"], "kind": "pct", "news_kw": "美国 PMI 制造业"},
    # PCE（§十 通胀分域）：与 CPI 同为重大通胀数据；无 forecast/actual 时 consensus blocked，
    # 但 event_type 仍为 pce → 通胀分域 → 核心 CPI 一票否决仍可生效
    "pce": {"country": "美国", "kw": ["pce同比"], "kind": "pct", "news_kw": "美国 PCE 通胀"},
}
_MEET_TOL = {"rate": 0.05, "pct": 0.10}   # 符合预期容差：利率 5bp / 百分比数据 0.1pp
_PCT_RE = re.compile(r"(概率|可能性|加息概率|降息概率)[^\d\-]{0,12}(\d{1,3}(?:\.\d+)?)\s*%")
_HAWK_WORDS = ("加息", "鹰派", "收紧", "偏鹰", "上调", "紧缩")
_DOVE_WORDS = ("降息", "鸽派", "宽松", "偏鸽", "下调", "放水")


def _wscn_macro_rows(days=16):
    """华尔街见闻全球宏观日历（境内可达）：近 days 天条目。

    接口单次只允许 7 天，按周切片；返回原始条目列表，失败返回 None（不猜测）。
    """
    import datetime as _dt
    tz = _dt.timezone(_dt.timedelta(hours=8))
    now = _dt.datetime.now(tz)
    first, last = now.date() - _dt.timedelta(days=days), now.date()
    rows, cursor = [], first

    def _ts(d, hour=0):
        return int(_dt.datetime(d.year, d.month, d.day, hour, tzinfo=tz).timestamp())

    while cursor <= last:
        stop = min(cursor + _dt.timedelta(days=6), last)
        try:
            r = creq.get(_WSCN_MACRO_URL, params={"start": _ts(cursor), "end": _ts(stop, 23)},
                          timeout=20)
            p = r.json()
        except Exception as e:
            log.warning("[consensus] 宏观日历请求失败 %s~%s: %s", cursor, stop, e)
            return None
        items = (p.get("data") or {}).get("items") if isinstance(p, dict) else None
        if not isinstance(items, list):
            log.warning("[consensus] 宏观日历返回异常: %s", str(p)[:160])
            return None
        rows.extend(it for it in items if isinstance(it, dict) and it.get("id") is not None)
        cursor = stop + _dt.timedelta(days=1)
    return rows


def _consensus_from_macro(rule, et):
    """宏观日历 → 绝对预期差（forecast vs actual，typed 判定，无真值即 blocked）。"""
    rows = _wscn_macro_rows()
    if rows is None:
        return {"status": "blocked", "reason": "宏观日历请求失败"}
    kws = [k.lower() for k in rule["kw"]]
    excls = [x.lower() for x in rule.get("exclude", [])]
    cands = [it for it in rows
             if str(it.get("country")) == rule["country"]
             and any(k in str(it.get("title") or "").lower() for k in kws)
             and not any(x in str(it.get("title") or "").lower() for x in excls)]
    if not cands:
        return {"status": "blocked",
                "reason": "宏观日历无「%s」预期条目（可能临时取消或未收录）" % et}

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    fks, acts, titles, unit, period = [], [], [], "", ""
    for it in cands:
        f, a = _num(it.get("forecast")), _num(it.get("actual"))
        if f is None and a is None:
            continue
        if f is not None:
            fks.append(f)
        if a is not None:
            acts.append(a)
        titles.append(str(it.get("title") or ""))
        unit = str(it.get("unit") or "")
        period = str(it.get("period") or "")
    if not fks or not acts:
        return {"status": "blocked",
                "reason": "宏观日历缺 forecast/actual 真值（%s）" % "、".join(titles[:2])}
    exp_mid = sum(fks) / len(fks)
    act_mid = sum(acts) / len(acts)
    tol = _MEET_TOL.get(rule["kind"], 0.10)
    diff = act_mid - exp_mid
    gap = "meet" if abs(diff) <= tol else ("over" if diff > 0 else "under")
    log.info("[consensus] %s 宏观日历 %s 预期=%s 实际=%s 差=%+.3f gap=%s", et,
             "、".join(titles[:2]), exp_mid, act_mid, diff, gap)
    return {"status": "ok", "expected_value": exp_mid, "actual_value": act_mid,
            "gap": diff, "consensus_gap": gap, "unit": unit, "period": period,
            "title": "、".join(titles[:2]), "source": "wscn_macro"}


def _consensus_from_news(rule, et, keyword):
    """新闻 → 市场情绪偏向（辅助）：鹰/鸽计数 + FedWatch 加息概率文本。

    无明确情绪也无明确概率 → blocked（防幻觉，不用 LLM 知识填补）。
    """
    kw = str(keyword or "").strip() or rule["news_kw"]
    r = search_news(kw, limit=8)
    if isinstance(r, str):
        r = json.loads(r)
    news = r.get("news") or []
    if not news:
        return {"status": "blocked", "reason": "新闻库无「%s」相关条目" % kw}
    hawks = doves = 0
    ev_news = None
    price_in = None
    for n in news:
        blob = "%s %s" % (n.get("title") or "", n.get("summary") or "")
        if any(w in blob for w in _HAWK_WORDS):
            hawks += 1
        if any(w in blob for w in _DOVE_WORDS):
            doves += 1
        m = _PCT_RE.search(blob)
        if m and price_in is None:
            price_in = float(m.group(2))
            ev_news = n
    bias = "neutral"
    if hawks > doves:
        bias = "hawkish"
    elif doves > hawks:
        bias = "dovish"
    if bias == "neutral" and price_in is None:
        return {"status": "blocked",
                "reason": "新闻未呈现明确市场情绪或加息概率（防幻觉，不 LLM 填补）"}
    if ev_news is None:
        ev_news = news[0]
    return {"status": "ok", "market_bias": bias, "price_in_pct": price_in,
            "bias_hawk": hawks, "bias_dove": doves,
            "bias_evidence": str(ev_news.get("title") or "")[:120],
            "source": "news"}


def get_market_consensus(event_type, keyword=""):
    """一致预期真值（分层，不混用）：宏观日历定绝对预期差，新闻定市场情绪偏向。

    event_type: fomc/rate/fed/cpi/core cpi/nfp/nonfarm/ppi/pmi；其余 blocked。
    任一真值缺失（宏观日历无 forecast/actual，或新闻无明确情绪/概率）→ blocked。
    """
    et = str(event_type or "").strip().lower()
    rule = _CONSENSUS_EVENT_RULES.get(et)
    if not rule:
        log.info("[consensus] %r 无共识规则", et)
        return json.dumps({"status": "blocked",
                           "reason": "事件类型 %r 无共识规则（fomc/rate/fed/cpi/core cpi/"
                                      "nfp/nonfarm/ppi/pmi）" % event_type}, ensure_ascii=False)
    try:
        from body.core.data_engine import tools_api as _ta
        macro = _ta._consensus_from_macro(rule, et)
    except Exception as e:
        macro = {"status": "blocked", "reason": str(e)}
    if macro.get("status") != "ok":
        log.info("[consensus] %s blocked(macro): %s", et, macro.get("reason"))
        return json.dumps({"status": "blocked", "event_type": et,
                           "reason": "一致预期不可得（宏观日历）：%s" % macro.get("reason", "")},
                          ensure_ascii=False)
    try:
        news = _ta._consensus_from_news(rule, et, keyword)
    except Exception as e:
        news = {"status": "blocked", "reason": str(e)}
    if news.get("status") != "ok":
        log.info("[consensus] %s blocked(news): %s", et, news.get("reason"))
        return json.dumps({"status": "blocked", "event_type": et,
                           "reason": "市场情绪不可得（新闻）：%s" % news.get("reason", "")},
                          ensure_ascii=False)
    out = {"status": "ok", "event_type": et, "source": "wscn_macro+news",
            "as_of": time.strftime("%Y-%m-%d"),
            **{k: v for k, v in macro.items() if k != "source"},
            **{k: v for k, v in news.items() if k != "source"}}
    log.info("[consensus] %s ok gap=%s bias=%s price_in=%s", et, out["consensus_gap"],
             out["market_bias"], out["price_in_pct"])
    return json.dumps(out, ensure_ascii=False)


# ===================== 核心 CPI 一票否决真值（§十，typed code，不估算） =====================
# 口径（用户确认 2026-12-10）：core_cpi_up = (日历核心CPI gap==over) OR (FRED 同比走高)。
# 两者皆无真值 → core_cpi_up=None（不启用否决，也不得回退“总体符合→反转”）。
_INFLATION_EVENTS = ("cpi", "core cpi", "pce")
_FOMC_EVENTS = ("fomc", "rate", "fed")


def event_domain(event_type):
    """事件类型 → 分域（inflation/fomc/other）：通胀硬数据 vs FOMC 利率决议不混用（§十.2）。"""
    et = str(event_type or "").strip().lower()
    if et in _INFLATION_EVENTS:
        return "inflation"
    if et in _FOMC_EVENTS:
        return "fomc"
    return "other"


def get_core_cpi_status():
    """核心 CPI 一票否决真值（§十）：core_cpi_up = 日历 gap==over 或 FRED 同比走高。

    fail-closed：两者真值均不可得 → core_cpi_up=None（不估算、不启用否决）。
    日历真值：_consensus_from_macro(core cpi) 的 forecast/actual gap（超预期=over）。
    FRED 真值：CPILFESL 自动同比序列 CORE_CPI_YOY_US（最近 ≥3 期走高=up）。
    """
    core_gap = None
    gap_src = None
    try:
        from body.core.data_engine import tools_api as _ta
        cal = _ta._consensus_from_macro(_CONSENSUS_EVENT_RULES["core cpi"], "core cpi")
        if isinstance(cal, dict) and cal.get("status") == "ok":
            core_gap = cal.get("consensus_gap")
            gap_src = {"expected": cal.get("expected_value"), "actual": cal.get("actual_value"),
                       "title": cal.get("title"), "source": "宏观日历"}
    except Exception as e:
        log.info("[consensus] core_cpi 日历 gap 取数失败: %s", e)
    yoy_trend = None
    yoy_latest = None
    yoy_series = []
    try:
        from body.core.data_engine import macro_data
        ser = macro_data.get_series_full("CORE_CPI_YOY_US", max_points=40)
        pts = [(d, float(v)) for d, v in (ser.get("points") or []) if v is not None]
        if len(pts) >= 4:
            yoy_latest = pts[-1][1]
            yoy_series = [v for _, v in pts[-4:]]
            if yoy_latest > pts[-4][1]:
                yoy_trend = "up"
            elif yoy_latest < pts[-4][1]:
                yoy_trend = "down"
            else:
                yoy_trend = "flat"
        elif pts:
            yoy_latest = pts[-1][1]
    except Exception as e:
        log.info("[consensus] core_cpi FRED 同比取数失败: %s", e)
    over = (core_gap == "over")
    rising = (yoy_trend == "up")
    if over or rising:
        core_cpi_up = True
    elif core_gap is None and yoy_trend is None:
        core_cpi_up = None  # 两者真值均缺 → fail-closed
    else:
        core_cpi_up = False
    anchors = []
    if core_gap is not None:
        anchors.append("日历核心CPI gap=%s" % core_gap)
    if yoy_trend is not None:
        anchors.append("FRED 同比趋势=%s(最新%.3f%%)" % (yoy_trend, yoy_latest or 0.0))
    out = {"status": "ok", "core_cpi_up": core_cpi_up, "core_gap": core_gap,
           "yoy_trend": yoy_trend, "yoy_latest": yoy_latest,
           "yoy_series": yoy_series, "calendar": gap_src,
           "anchors": "；".join(anchors) if anchors else "核心CPI 真值不可得",
           "as_of": time.strftime("%Y-%m-%d")}
    log.info("[consensus] core_cpi up=%s gap=%s yoy_trend=%s", core_cpi_up, core_gap, yoy_trend)
    return json.dumps(out, ensure_ascii=False)


def quant_core_cpi_veto(core_cpi_status):
    """核心 CPI 黏性 → 一票否决修正冲击（§十.4 typed 映射，越界 blocked）。

    仅 core_cpi_up=True 生效：drift_shift 负向（偏空）∈[-0.05,-0.02]、
    vol_multiplier∈[1.5,2.0]、reversal_warn 强制 False（压制“利空出尽”）。
    强度：超预期+走高 -0.05/2.0 > 单信号 -0.04/1.8 > 仅趋势走高 -0.025/1.5。
    """
    if not isinstance(core_cpi_status, dict) or core_cpi_status.get("core_cpi_up") is not True:
        return json.dumps({"status": "blocked",
                           "reason": "core_cpi_up 非 True，一票否决不适用"}, ensure_ascii=False)
    gap = core_cpi_status.get("core_gap")
    trend = core_cpi_status.get("yoy_trend")
    over = (gap == "over")
    rising = (trend == "up")
    if over and rising:
        drift, volm = -0.05, 2.0
    elif over or rising:
        drift, volm = -0.04, 1.8
    else:
        drift, volm = -0.025, 1.5  # core_cpi_up 由非 over/非 up 组合成 True 的兑底（理论上少见）
    if not (_MAX_DRIFT >= abs(drift) >= 0.02) or not (2.0 >= volm >= 1.5):
        log.info("[quant] core_cpi_veto blocked 越界 drift=%s vol=%s", drift, volm)
        return json.dumps({"status": "blocked", "reason": "否决映射越界 drift=%s vol=%s" % (drift, volm)},
                          ensure_ascii=False)
    why = []
    if over:
        why.append("核心CPI超预期")
    if rising:
        why.append("同比走高")
    reason = "一票否决：%s → 核心CPI 黏性偏空，压制利空出尽反转" % "＋".join(why)
    log.info("[quant] core_cpi_veto drift=%.3f vol=%.2f reversal=False", drift, volm)
    return json.dumps({"status": "ok", "core_cpi_up": True, "drift_shift": drift,
                       "vol_multiplier": volm, "reversal_warn": False,
                       "reversal_reason": reason}, ensure_ascii=False)


# 预期差 → 修正冲击参数（typed code 映射；LLM 只给等级，数值硬编码，不得自撰）
_EXPECTATION_GAP_MAP = {
    ("over", "down"): (-0.020, 1.50),
    ("over", "up"): (+0.020, 1.50),
    ("over", "flat"): (-0.010, 1.30),
    ("meet", "down"): (+0.010, 1.15),
    ("meet", "up"): (-0.010, 1.15),
    ("meet", "flat"): (0.0, 1.00),
    ("under", "down"): (+0.020, 1.50),
    ("under", "up"): (-0.020, 1.50),
    ("under", "flat"): (0.0, 1.00),
}
_MAX_DRIFT = 0.05


def _pre_trend_from_history(hist, threshold_pct=3.0, same_dir_ratio=0.80):
    """事件前单边趋势（真值判定，非 LLM）：近 N 日累计涨跌 |Δ|≥threshold_pct% 且
    ≥same_dir_ratio 交易日同向 → up/down，否则 flat；样本不足返回 None。"""
    pts = [float(c) for _, c in hist if c]
    if len(pts) < 3:
        return None
    rets = [b - a for a, b in zip(pts, pts[1:])]
    cum = (pts[-1] / pts[0] - 1.0) * 100
    if abs(cum) < threshold_pct:
        return "flat"
    tot = len(rets)
    if tot == 0:
        return "flat"
    pos = sum(1 for r in rets if r > 0)
    neg = sum(1 for r in rets if r < 0)
    if cum > 0 and pos / tot >= same_dir_ratio:
        return "up"
    if cum < 0 and neg / tot >= same_dir_ratio:
        return "down"
    return "flat"


def _resolve_expectation_trend(pre_trend, history, asset, history_days,
                               threshold_pct, same_dir_ratio):
    """事件前趋势解析（真值判定，非 LLM）：pre_trend 缺失时由历史判定。

    返回 (trend, trend_src)；trend ∈ up/down/flat，trend_src ∈ llm/history。
    """
    trend_src = "llm"
    if pre_trend is None:
        from body.core.data_engine import tools_api as _ta
        hist = history if history is not None else _ta.get_commodities_history(asset, days=history_days)
        pre_trend = _pre_trend_from_history(hist, threshold_pct, same_dir_ratio)
        trend_src = "history"
    trend = str(pre_trend or "").strip().lower()
    return trend, trend_src


def _expectation_gap_reversal(gap, trend):
    """预期差 → 反转警告与归因文案（typed 映射，非 LLM）。返回 (reversal, reason)。"""
    reversal, reason = _expectation_gap_reversal(gap, trend)
    return reversal, reason


def _expectation_gap_employment(drift, employment_divergence):
    """就业分歧（softening_early）→ 黄金偏多正向倾斜（仅就业事件传入）。

    倾斜后仍夹在 [-_MAX_DRIFT, _MAX_DRIFT]，不改既有映射。返回 (drift, emp_note)。
    """
    emp_note = ""
    if employment_divergence == "softening_early":
        drift = min(drift + 0.010, _MAX_DRIFT)
        emp_note = "就业软化早期信号（持续申请上行）→ 宽松前置，黄金偏多倾斜 +0.010"
    elif employment_divergence in ("tightening", "mixed"):
        emp_note = "就业分歧=%s，不额外倾斜" % employment_divergence
    return drift, emp_note


def quant_expectation_gap(consensus_gap, pre_trend=None, asset="gold",
                          history=None, history_days=7,
                          threshold_pct=3.0, same_dir_ratio=0.80,
                          employment_divergence=None):
    """预期差 → 修正后的 event_shock 冲击参数（typed code 映射，LLM 不产数值）。

    consensus_gap: over/meet/under（来自 get_market_consensus 真值）；
    pre_trend: up/down/flat（缺省由 get_commodities_history 真值判定）；
    history: 预取历史 [(date, close)]（避免重复抓取，测试注入）；
    employment_divergence: 就业分歧特征（get_employment_divergence 真值），
        softening_early（持续申请上行）=宽松前置信号 → 黄金偏多正向倾斜（仅就业事件传入）。
    返回 {drift_shift, vol_multiplier, reversal_warn, reversal_reason} 或 blocked。
    """
    gap = str(consensus_gap or "").strip().lower()
    if gap not in ("over", "meet", "under"):
        log.info("[quant] expectation_gap blocked gap=%r", consensus_gap)
        return json.dumps({"status": "blocked",
                           "reason": "consensus_gap %r 非法（over/meet/under）" % consensus_gap},
                          ensure_ascii=False)
    trend, trend_src = _resolve_expectation_trend(pre_trend, history, asset, history_days,
                                                  threshold_pct, same_dir_ratio)
    if trend not in ("up", "down", "flat"):
        log.info("[quant] expectation_gap blocked trend=%r", pre_trend)
        return json.dumps({"status": "blocked",
                           "reason": "pre_trend %r 非法（up/down/flat，须真值判定）" % pre_trend},
                          ensure_ascii=False)
    pair = _EXPECTATION_GAP_MAP.get((gap, trend))
    if pair is None:
        log.info("[quant] expectation_gap blocked 映射缺失 %s", (gap, trend))
        return json.dumps({"status": "blocked",
                           "reason": "映射表缺 (gap,trend)=(%s,%s)" % (gap, trend)},
                          ensure_ascii=False)
    drift, volm = pair
    if abs(drift) > _MAX_DRIFT or volm <= 0:
        log.info("[quant] expectation_gap blocked 映射越界 drift=%s vol=%s", drift, volm)
        return json.dumps({"status": "blocked",
                           "reason": "映射越界 drift=%s vol=%s" % (drift, volm)}, ensure_ascii=False)
    trend_cn = "单边下跌" if trend == "down" else ("单边上涨" if trend == "up" else "无单边趋势")
    if gap == "meet" and trend != "flat":
        reversal = True
        reason = ("利空出尽：符合预期 + 事件前%s → 空头回补" % trend_cn) if trend == "down" \
            else ("利多出尽：符合预期 + 事件前%s → 多头平仓" % trend_cn)
    else:
        reversal = False
        reason = "超预期 + 事件前%s → 趋势放大" % trend_cn if gap == "over" \
            else ("不及预期 + 事件前%s → 证伪修正" % trend_cn)
    drift, emp_note = _expectation_gap_employment(drift, employment_divergence)
    log.info("[quant] expectation_gap gap=%s trend=%s(%s) emp=%s -> drift=%+.4f vol=%.2f reversal=%s",
             gap, trend, trend_src, employment_divergence, drift, volm, reversal)
    return json.dumps({"status": "ok", "consensus_gap": gap, "pre_trend": trend,
                       "pre_trend_source": trend_src, "drift_shift": drift,
                       "vol_multiplier": volm, "reversal_warn": reversal,
                       "reversal_reason": reason,
                       "employment_divergence": employment_divergence,
                       "employment_note": emp_note}, ensure_ascii=False)


def get_employment_divergence(country="us"):
    """就业分歧解读（CCSA vs ICSA，typed code 非 LLM）：软化早期/收紧/混合 + 方向文案。

    方向判断以持续申请(CCSA)为准；softening_early = 软化早期信号。数据不足 fail-closed。
    """
    from body.core.data_engine import macro_data
    log.info("[quant] call get_employment_divergence country=%s", country)
    res = macro_data.get_employment_divergence(country=country)
    log.info("[quant] result employment_divergence divergence=%s ccsa=%s icsa=%s insuff=%s",
             res.get("divergence"), res.get("ccsa_direction"),
             res.get("icsa_direction"), res.get("data_insufficient"))
    return json.dumps(res, ensure_ascii=False)


# ===================== CME FedWatch 加息概率（FOMC 专用真值，§九） =====================
# 数据链路（实测）：cmegroup-tools.quikstrike.net
#   /User/QuikStrikeTools.aspx（取会话 insid/qsid）→ /User/QuikStrikeView.aspx（概率表 HTML）。
# 风控（FEDWATCH_STRESS_TEST.md）：必带 Referer/Origin（缺失 100% 被拒）；有效 QPS≤5；
#   单会话复用（不并发打 Tools.aspx）；失败退避 2s/4s/8s + error_page/5xx 重新初始化会话。
