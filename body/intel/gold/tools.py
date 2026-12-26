"""黄金域（S3）· 工具函数。

从 monitor/tools_api.py 迁入 get_gold_nasdaq_closes（黄金/纳指相关性输入，fail-closed）。
get_recent_history/_sina_global_hist/stock_engine 暂委托 tools_api / stock_engine（跨域共享，
随共享层下沉迁 _shared）。

对外：get_gold_nasdaq_closes(days) -> JSON 字符串（status ok|blocked）
"""
import json
import logging

from body.core.data_engine import tools_api as ta

log = logging.getLogger("domains.gold.tools")


def get_gold_nasdaq_closes(days=90):
    """黄金(GC=F)/纳指ETF(QQQ) 30 日相关性输入：两收盘序列（可不等长，上层尾部截断对齐）。

    T34：yfinance 优先（get_recent_history，含交易日日期交集对齐）；被限流/样本不足时
    回退新浪——GC=F 走 _sina_global_hist("gold")、QQQ 走 stock_engine.fetch_daily_us("QQQ")。
    返回 JSON 字符串（与 get_recent_history/quant_* 一致，供 agent_tree _allowed 调用方 json.loads）：
    {"status":"ok","gold":[...],"nasdaq":[...],"source":...,"aligned":bool}
    或 {"status":"blocked","reason":...}（两路都 <30）。fail-closed，不估算。
    """
    def _ok(gold, nas, source, aligned):
        return json.dumps({"status": "ok", "gold": gold, "nasdaq": nas,
                           "source": source, "aligned": aligned,
                           "n_gold": len(gold), "n_nasdaq": len(nas)},
                          ensure_ascii=False)
    try:
        hist = json.loads(ta.get_recent_history(["GC=F", "QQQ"], days=days))
        hs = hist.get("histories") or {}
        dates = hist.get("dates") or {}
        gold = hs.get("GC=F") or []
        nas = hs.get("QQQ") or []
        dg, dn = dates.get("GC=F") or [], dates.get("QQQ") or []
        if len(gold) >= 30 and len(nas) >= 30:
            if dg and dn and len(dg) == len(gold) and len(dn) == len(nas):
                common = sorted(set(dg) & set(dn))[-30:]
                if len(common) >= 30:
                    gd, nd = dict(zip(dg, gold)), dict(zip(dn, nas))
                    return _ok([gd[d] for d in common], [nd[d] for d in common],
                               "yfinance", True)
            return _ok(gold, nas, "yfinance", False)
    except Exception as e:
        log.info("[gold_nasdaq] yfinance 路径失败: %s", e)
    # 新浪回退链
    try:
        gold_h = ta._sina_global_hist("gold")
        gold_c = [c for _, c in gold_h][-days:] if gold_h else []
    except Exception:
        gold_c = []
    nas_c = []
    try:
        from body.core.data_engine import stock_engine
        df = stock_engine.fetch_daily_us("QQQ")
        nas_c = [float(v) for v in df["close"].dropna().tolist()][-days:]
    except Exception as e:
        log.info("[gold_nasdaq] QQQ 新浪失败: %s", e)
    if len(gold_c) >= 30 and len(nas_c) >= 30:
        return _ok(gold_c, nas_c, "sina", False)
    return json.dumps({"status": "blocked",
                       "reason": "历史样本不足（yfinance/新浪均 <30）：gold=%d nasdaq=%d"
                                 % (len(gold_c), len(nas_c))},
                      ensure_ascii=False)
