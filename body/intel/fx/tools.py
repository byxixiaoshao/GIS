"""fx域 · 工具。

从 monitor/tools_api.py 迁入 get_fx_currencies, get_fx_history。
tools_api 辅助暂委托（S1 下沉时迁 _shared）。
"""
from body.core.data_engine import tools_api as ta
import json, logging
log = logging.getLogger("domains.fx")
globals().update({k: v for k, v in vars(ta).items() if not k.startswith("__")})

def get_fx_currencies():
    """全量货币清单（供 Agent / WebUI 下拉）。复用 core_engine.fx_currencies。

    返回 {"usable":[可算历史的币种], "all":[板块内全部币种],
           "pairs":{货币对:中文名}, "max_days":3000}。
    """
    try:
        import body.core.data_engine.core_engine as ce
        return json.dumps(ce.fx_currencies(), ensure_ascii=False)
    except Exception as e:
        log.warning("货币清单抓取失败: %s", e)
        return json.dumps({"usable": [], "all": [], "pairs": {}, "max_days": 3000},
                          ensure_ascii=False)



def get_fx_history(base="USD", quote="CNY", days=365):
    """任意货币对历史汇率（Agent 工具）。rate = 1 base = ? quote。

    以美元为中介三角换算（USDXxx），支持全量币种对；days 受 3000 天上限约束
    （东财日频 K 线追溯硬上限，约 11 年）。返回 JSON 字符串：
    {base,quote,days,rate_first,rate_last,change_pct,hist:[[date,rate],...]}。
    """
    try:
        import body.core.data_engine.core_engine as ce
        days = max(1, min(int(days or 365), ce.FX_MAX_DAYS))
        hist = ce.fx_history(base, quote, days)
    except Exception as e:
        log.warning("外汇历史抓取失败 %s/%s: %s", base, quote, e)
        return json.dumps({"found": False, "error": str(e)[:120],
                          "base": base, "quote": quote}, ensure_ascii=False)
    if not hist:
        return json.dumps({"found": False, "base": str(base).upper(),
                          "quote": str(quote).upper()}, ensure_ascii=False)
    base, quote = str(base or "").upper(), str(quote or "").upper()
    first, last = hist[0][1], hist[-1][1]
    chg = round((last - first) / first * 100, 2) if first else 0.0
    return json.dumps({
        "found": True, "base": base, "quote": quote, "pair": base + "/" + quote,
        "days": len(hist), "rate": round(last, 6), "rate_first": round(first, 6),
        "change_pct": chg,
        "high": round(max(r for _, r in hist), 6),
        "low": round(min(r for _, r in hist), 6),
        "from": hist[0][0], "to": hist[-1][0],
        "hist": [[d, round(r, 6)] for d, r in hist]},
        ensure_ascii=False)



