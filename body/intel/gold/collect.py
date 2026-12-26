"""黄金域（S3）· 采集。

从 finance_macro/core_engine.py 迁入 fetch_gold（新浪伦敦金现货→gold-api→新浪COMEX 三级回退
+ 国内黄金ETF）。采集辅助（creq/_apiconfig/HDR/TIMEOUT/_sina_date_of/_record_health/_session_marker）
暂委托 core_engine（跨域共享，S1 共享层下沉时迁 _shared）。

对外：fetch_gold(spot_symbol, etf) -> {"spot": {...}|None, "etf": {...}|None}
"""
import json
import logging

import body.core.data_engine.core_engine as ce

log = logging.getLogger("domains.gold")

# 依赖（暂委托 core_engine；随共享层下沉迁 _shared）
creq = ce.creq
_apiconfig = ce._apiconfig
HDR = ce.HDR
TIMEOUT = ce.TIMEOUT
_sina_date_of = ce._sina_date_of
_record_health = ce._record_health
_session_marker = ce._session_marker


def fetch_gold(spot_symbol="XAU", etf="sh518880"):
    """客观抓取黄金现货 + 国内黄金ETF，返回 {spot, etf}。

    现货主源为新浪 hf_XAU（伦敦金现货，免 key、境内可达），失败才回退 gold-api。
    """
    res = {"spot": None, "etf": None}
    try:
        r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + "hf_" + spot_symbol,
                     headers=HDR,
                     impersonate="chrome", timeout=TIMEOUT)
        r.encoding = "gbk"
        _ps = r.text.split('"')[1].split(",")
        res["spot"] = {"symbol": spot_symbol,
                       "price": float(_ps[0]),
                       "source": "sina",
                       "as_of": _sina_date_of("hf_" + spot_symbol, _ps)}
        _record_health("gold-spot-sina", True)
    except Exception as e:
        log.warning("gold spot 新浪失败: %s", e)
        _record_health("gold-spot-sina", False, e)
        try:
            r = creq.get(_apiconfig().get("gold", "spot_base", "https://api.gold-api.com/price/") + spot_symbol,
                         impersonate="chrome", timeout=TIMEOUT)
            res["spot"] = {"symbol": spot_symbol,
                           "price": float(json.loads(r.text)["price"]),
                           "source": "gold-api"}
            _record_health("gold-api", True)
        except Exception as e2:
            log.warning("gold spot gold-api 失败: %s", e2)
            _record_health("gold-api", False, e2)
            # T5 第三源：新浪 COMEX 黄金期货 hf_GC（同一可靠端点，不同合约，增冗余）
            try:
                r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + "hf_GC",
                             headers=HDR,
                             impersonate="chrome", timeout=TIMEOUT)
                r.encoding = "gbk"
                res["spot"] = {"symbol": "GC", "price": float(r.text.split('"')[1].split(",")[0]),
                               "source": "sina-comex", "note": "COMEX 期货，非伦敦现货，仅供参考"}
                _record_health("gold-spot-sina-comex", True)
            except Exception as e3:
                log.warning("gold spot COMEX 失败: %s", e3)
                _record_health("gold-spot-sina-comex", False, e3)
    if res["spot"]:
        res["spot"].update(_session_marker(spot_symbol))
    try:
        r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + etf,
                     headers=HDR,
                     impersonate="chrome", timeout=TIMEOUT)
        r.encoding = "gbk"
        p = r.text.split('"')[1].split(",")
        price, prev = float(p[3]), float(p[2])
        res["etf"] = {"code": etf, "name": p[0], "price": price,
                      "change_pct": (price - prev) / prev * 100 if prev else 0.0,
                      **_session_marker(etf),
                      "as_of": _sina_date_of(etf, p)}
        _record_health("gold-etf-sina", True)
    except Exception as e:
        log.warning("gold etf 失败: %s", e)
        _record_health("gold-etf-sina", False, e)
    return res
