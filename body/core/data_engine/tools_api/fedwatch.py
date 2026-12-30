import json
import logging
import re
import time
from curl_cffi import requests as creq
from body.utils import apiconfig
from .db import get_conn, _CME_BASE, log
from .consensus import _CONSENSUS_EVENT_RULES, _consensus_from_macro

_CME_VIEWITEM = "IntegratedFedWatchTool"
_CME_UID = "lwolf"
_CME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_CME_HEADERS = {"User-Agent": _CME_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": str(apiconfig.get("cme", "fedwatch_home_url", "https://www.cmegroup.cn/fed-watch/")),
                "Origin": str(apiconfig.get("cme", "cme_home_url", "https://www.cmegroup.cn"))}
_CME_BACKOFFS = (2.0, 4.0, 8.0)
_FEDWATCH_CACHE_KEY = "cme_fedwatch_consensus"
_FEDWATCH_CACHE_TTL = 3 * 3600.0   # 3h（用户确认；远大于 QuikStrike 60s 刷新，出站频率≈1/3h）


def _cme_get(path, referer=None, timeout=30):
    """CME QuikStrike 请求：必带 Referer/Origin（缺失 100% 被拒）；检测 error_page。"""
    h = dict(_CME_HEADERS)
    if referer:
        h["Referer"] = referer
    r = creq.get(_CME_BASE + path, impersonate="chrome131", timeout=timeout,
                 verify=False, headers=h)
    r.raise_for_status()
    text = r.text
    if "ErrorPage.aspx" in text or "Access to QuikStrike has been denied" in text:
        raise RuntimeError("error_page（QuikStrike 拒绝访问，会话参数无效或缺请求头）")
    return text


def _cme_get_session():
    """步骤1：取会话缓存参数 insid/qsid（不并发调用，最易被拒端点）。"""
    text = _cme_get("/User/QuikStrikeTools.aspx?viewitemid=%s&userId=%s" % (_CME_VIEWITEM, _CME_UID))
    m = re.search(r"insid=(\d+)&qsid=([0-9a-f-]+)", text)
    if not m:
        raise RuntimeError("未取到 insid/qsid（会话初始化失败）")
    return m.group(1), m.group(2)


def _cme_parse(html):
    """步骤3：从 QuikStrike HTML 解析 FedWatch 概率（剥离自 test/fedwatch_api.py）。"""
    out = {}
    m = re.search(r"Target Rate Probabilities for ([^\"]+) Fed Meeting", html)
    out["meeting_date"] = m.group(1) if m else None
    m = re.search(r"Current target rate is ([\d\-]+)", html)
    out["current_target"] = m.group(1) if m else None
    m = re.search(r"Data as of ([^<]+?)<", html)
    out["data_as_of"] = m.group(1).strip() if m else None
    # 汇总：EASE / NO CHANGE / HIKE
    m = re.search(r'<td class="number">([\d.]+)\s*%</td>\s*<td class="number">([\d.]+)\s*%</td>\s*<td class="number">([\d.]+)\s*%</td>', html)
    if m:
        out["summary"] = {"ease": float(m.group(1)), "no_change": float(m.group(2)),
                          "hike": float(m.group(3))}
    # 合同信息：ZQ? 合约 + 到期日 + mid price
    m = re.search(r'<td class="center">(ZQ[A-Z]\d+)</td>\s*<td class="center">([^<]+)</td>\s*<td class="number">([\d.]+)</td>', html)
    if m:
        out["contract"] = {"symbol": m.group(1), "expires": m.group(2).strip(),
                           "mid_price": float(m.group(3))}
    # 概率明细表：区间 -> NOW / 1DAY / 1WEEK / 1MONTH
    rows = []
    for m in re.finditer(
            r'<td class="center">([\d]+-[\d]+)(?:\s*\(([^)]+)\))?\s*</td>\s*'
            r'<td class="number highlight">([\d.]+)%</td>\s*<td class="number">([\d.]+)%</td>\s*'
            r'<td class="number">([\d.]+)%</td>\s*<td class="number">([\d.]+)%</td>', html):
        rows.append({
            "range": m.group(1) + (" (Current)" if m.group(2) else ""),
            "is_current": bool(m.group(2)), "now_pct": float(m.group(3)), "day1_pct": float(m.group(4)),
            "week1_pct": float(m.group(5)), "month1_pct": float(m.group(6)),
        })
    out["probabilities"] = rows
    return out


def _cme_to_result(d):
    """提取下次会议日期、加息25bp概率、维持利率概率（对齐 fedwatch_api.to_result）。"""
    cur = d["current_target"] or ""
    cur_num = cur.split("-")[0].strip() if cur else ""
    hike = hold = None
    for r in d["probabilities"]:
        if r["is_current"]:
            hold = r["now_pct"]
        else:
            lo = r["range"].split("-")[0].strip()
            try:
                if int(lo) == int(cur_num) + 25:
                    hike = r["now_pct"]
            except ValueError:
                pass
    return {"next_meeting_date": d["meeting_date"], "hike_25bp_pct": hike,
            "hold_pct": hold, "current_target": cur, "data_as_of": d["data_as_of"],
            "contract": d.get("contract"), "summary": d.get("summary")}


def _fetch_cme_fedwatch_raw():
    """完整流程：会话 → 视图页 → 解析 → 三项真值。异常向上抛，由上层降级。"""
    insid, qsid = _cme_get_session()
    html = _cme_get("/User/QuikStrikeView.aspx?viewitemid=%s&userId=%s&insid=%s&qsid=%s"
                    % (_CME_VIEWITEM, _CME_UID, insid, qsid),
                    referer=_CME_BASE + "/User/QuikStrikeTools.aspx?viewitemid=%s&userId=%s"
                    % (_CME_VIEWITEM, _CME_UID))
    return _cme_to_result(_cme_parse(html))


def _consensus_cache_get(key, ttl):
    """SQLite 缓存读（未过期返回 dict，否则 None）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            row = conn.execute("SELECT value, ts FROM cache WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
        if row and row["ts"] is not None and (time.time() - float(row["ts"])) < ttl:
            d = json.loads(row["value"])
            d["_cache_ts"] = float(row["ts"])
            return d
    except Exception as e:
        log.warning("[consensus] 缓存读失败: %s", e)
    return None


def _consensus_cache_set(key, value):
    """SQLite 缓存写（INSERT OR REPLACE）。"""
    try:
        conn = get_conn("shared")
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL)")
            conn.execute("INSERT OR REPLACE INTO cache (key,value,ts) VALUES (?,?,?)",
                         (key, json.dumps(value, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        log.warning("[consensus] 缓存写失败: %s", e)


def _fedwatch_fetch_raw():
    """CME FedWatch 原始抓取（带退避重试，异常不抛向上层）。

    返回 (raw, err)：raw 为成功字典或 None，err 为最后一次失败信息。
    """
    raw = None
    err = ""
    from body.core.data_engine import tools_api as _ta
    for i, wait in enumerate(_CME_BACKOFFS):
        try:
            raw = _ta._fetch_cme_fedwatch_raw()
            break
        except Exception as e:
            err = str(e)
            log.warning("[consensus] fedwatch 抓取失败(%d/3): %s", i + 1, e)
            if i < len(_CME_BACKOFFS) - 1:
                time.sleep(wait)
    return raw, err


def _fedwatch_degrade():
    """降级源：华尔街见闻宏观日历（expected+actual 同口径判 gap）+ ForexFactory 预期值。

    返回 (mac, ff_forecast)；任一源失败降级为 {} / None（不抛出，交由上层判空）。
    """
    mac = {}
    try:
        from body.core.data_engine import tools_api as _ta
        mac = _ta._consensus_from_macro(_CONSENSUS_EVENT_RULES["fomc"], "fomc")
    except Exception as e:
        log.warning("[consensus] 降级源华尔街见闻失败: %s", e)
    ff_forecast = None
    try:
        from body.core.data_engine import macro_data
        cal = macro_data.get_macro_calendar(days=7, impact="high")
        for ev in cal.get("events") or []:
            if "Federal Funds Rate" in str(ev.get("title") or ""):
                m2 = re.search(r"([\d.]+)\s*%", str(ev.get("forecast") or ""))
                if m2:
                    ff_forecast = float(m2.group(1))
                break
    except Exception as e:
        log.warning("[consensus] 降级源 ForexFactory 失败: %s", e)
    return mac, ff_forecast


def get_cme_fedwatch_consensus():
    """CME FedWatch 加息概率真值（FOMC 专用）+ SQLite 缓存（3h）+ 多级降级（Fail-safe）。

    成功 → 返回对齐 get_market_consensus 的结构（price_in_pct=hike_25bp_pct）；
    403/429/超时/error_page → 降级：华尔街见闻宏观日历（expected+actual 判 gap，同口径）
    + ForexFactory 预期值（备份）；仍失败 → blocked（fail-closed，绝不 LLM 填补）。
    """
    hit = _consensus_cache_get(_FEDWATCH_CACHE_KEY, _FEDWATCH_CACHE_TTL)
    if hit:
        log.info("[consensus] fedwatch cache hit age=%.0fs source=%s",
                 time.time() - hit.get("_cache_ts", time.time()), hit.get("source"))
        return json.dumps(hit, ensure_ascii=False)
    raw, err = _fedwatch_fetch_raw()
    if raw and raw.get("hike_25bp_pct") is not None:
        out = {"status": "ok", "event_type": "fomc", "source": "fedwatch",
               "expected_value": "加息 25bp", "price_in_pct": raw["hike_25bp_pct"],
               "hike_25bp_pct": raw["hike_25bp_pct"], "hold_pct": raw["hold_pct"],
               "next_meeting_date": raw["next_meeting_date"],
               "current_target": raw["current_target"], "data_as_of": raw.get("data_as_of"),
               "summary": raw.get("summary"),
               "as_of": time.strftime("%Y-%m-%d")}
        _consensus_cache_set(_FEDWATCH_CACHE_KEY, out)
        log.info("[consensus] fedwatch miss→fresh 加息25bp=%.1f%% hold=%.1f%%",
                 raw["hike_25bp_pct"], raw["hold_pct"] or -1)
        return json.dumps(out, ensure_ascii=False)
    # 降级：华尔街见闻宏观日历（expected+actual 同口径判 gap）+ ForexFactory 预期值（备份）
    log.warning("[consensus] fedwatch 抓取失败，降级宏观日历: %s", err or "无数据")
    mac, ff_forecast = _fedwatch_degrade()
    if mac.get("status") == "ok":
        out = {"status": "ok", "event_type": "fomc", "source": "wscn_macro",
               "expected_value": mac["expected_value"], "actual_value": mac["actual_value"],
               "consensus_gap": mac["consensus_gap"], "ff_forecast": ff_forecast,
               "fallback": "fedwatch_unavailable", "as_of": time.strftime("%Y-%m-%d")}
        log.info("[consensus] fedwatch 降级 ok gap=%s expected=%s actual=%s",
                 mac["consensus_gap"], mac["expected_value"], mac["actual_value"])
        return json.dumps(out, ensure_ascii=False)
    if ff_forecast is not None:
        out = {"status": "ok", "event_type": "fomc", "source": "forexfactory",
               "expected_value": ff_forecast, "consensus_gap": None,
               "fallback": "fedwatch_unavailable", "as_of": time.strftime("%Y-%m-%d")}
        log.info("[consensus] fedwatch 降级 ok（仅预期值）ff_forecast=%s", ff_forecast)
        return json.dumps(out, ensure_ascii=False)
    return json.dumps({"status": "blocked", "event_type": "fomc",
                       "reason": "CME FedWatch 与降级源（宏观日历/ForexFactory）均不可得：%s" % err},
                      ensure_ascii=False)
