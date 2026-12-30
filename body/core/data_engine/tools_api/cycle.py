import json
import logging
from body.core.data_engine import stock_engine as se
from .db import log

def get_recent_history(tickers, days=30):
    """取若干标的近 days 个交易日收盘序列（yfinance），供技术指标/相关性计算。

    返回 {"histories": {ticker: [close,...]}, "dates": {ticker: [date,...]},
    "source": "yfinance"|"error"}；histories 保持纯收盘列表（旧调用兼容），
    dates 供调用方做交易日对齐（不同市场休市日不同，长度不齐时按日期取交集）。
    失败优雅降级，不抛出。
    """
    tickers = tickers if isinstance(tickers, (list, tuple)) else [tickers]
    out, dates, ok = {}, {}, False
    try:
        import yfinance as yf
        for t in tickers:
            h = yf.Ticker(t).history(period="%dd" % days, interval="1d")
            closes, ds = [], []
            if h is not None and not h.empty and "Close" in h:
                sub = h["Close"].dropna()
                closes = [round(float(v), 4) for v in sub.tolist()]
                ds = [str(i)[:10] for i in sub.index]
            if closes:
                ok = True
            out[t] = closes
            dates[t] = ds
        return json.dumps({"histories": out, "dates": dates,
                           "source": "yfinance" if ok else "error"},
                          ensure_ascii=False)
    except Exception as e:
        log.warning("get_recent_history 失败: %s", e)
        return json.dumps({"histories": out, "dates": dates, "source": "error",
                           "error": str(e)}, ensure_ascii=False)


# ================= CLI（手动重建底座用） =================

# 宏观周期研究室支持的经济体 → (GDP 水平序列, 中文名)。
# 到当前：us/eu/jp（FRED 统计局直供）、cn（东方财富）、de/uk（akshare 金十）。
# 到当前（经 OECD SDMX 季度实际 GDP）：fr/kr/ca/it/es/nl/se/mx/id/au；in/br 非 OECD 或无季度源，当前相位 fail-closed。
CYCLE_ECON_SOURCES = {
    "us": ("US_GDP_REAL", "美国"), "eu": ("EU_GDP_REAL", "欧元区"), "jp": ("JP_GDP_REAL", "日本"),
    "cn": ("CN_GDP_REAL", "中国"), "de": ("DE_GDP_REAL", "德国"), "uk": ("UK_GDP_REAL", "英国"),
    "fr": ("FR_GDP_REAL", "法国"), "kr": ("KR_GDP_REAL", "韩国"), "ca": ("CA_GDP_REAL", "加拿大"),
    "in": ("IN_GDP_REAL", "印度"), "it": ("IT_GDP_REAL", "意大利"), "es": ("ES_GDP_REAL", "西班牙"),
    "nl": ("NL_GDP_REAL", "荷兰"), "se": ("SE_GDP_REAL", "瑞典"), "br": ("BR_GDP_REAL", "巴西"),
    "mx": ("MX_GDP_REAL", "墨西哥"), "id": ("ID_GDP_REAL", "印尼"), "au": ("AU_GDP_REAL", "澳大利亚"),
}
# 默认出曲线对比图的经济体（核心 9 国，均到当前；WebUI 周期页可多选其余到当前的经济体）
CYCLE_ECON_CURRENT = ["us", "eu", "jp", "cn", "de", "uk", "fr", "kr", "ca"]


def quant_cycle_phase(economies=None):
    """多周期共振相位（宏观周期研究室）：康波/基钦/朱格拉/库兹涅茨 + 达利欧债务周期 + 普林格阶段。

    从真实序列（macro_series：FRED/东方财富/akshare）取数，委托 cycle_calc.compute_snapshot 纯函数计算；
    历史节点（2000 互联网泡沫/2008 次贷/2020 疫情等）时间戳为硬编码事实库，节点状态按真实序列算。
    数据不足一律 fail-closed（blocked），绝不估算。返回 JSON 字符串。
    economies: 默认全部经济体；无当前季度源的（in/br）当前相位 fail-closed。
    """
    from body.core.data_engine import macro_data
    from body.core.crawler import cycle_calc
    econ_src = CYCLE_ECON_SOURCES
    if economies is None:
        economies = list(CYCLE_ECON_SOURCES)
    econ = {}
    for eid in economies:
        sid, zh = econ_src.get(eid, (None, None))
        if not sid:
            continue
        r = macro_data.get_series_full(sid)
        pts = r.get("points") or []
        if pts:
            econ[eid] = {"name": zh, "dates": [p[0] for p in pts],
                         "values": [p[1] for p in pts], "freq": "quarterly"}
    if not econ:
        return json.dumps({"status": "blocked", "reason": "无可用经济体序列"},
                          ensure_ascii=False)

    def _ser(sid):
        r = macro_data.get_series_full(sid)
        pts = r.get("points") or []
        return {"dates": [p[0] for p in pts], "values": [p[1] for p in pts]} if pts else None

    aux = {"gdp_real": _ser("US_GDP_REAL"), "bus_loans": _ser("US_BUS_LOANS"),
           "ffr": _ser("US_FFR"),
           "cpi_by_econ": {"us": _ser("CPI_YOY_US"), "eu": _ser("CPI_YOY_EZ"),
                           "cn": _ser("CN_CPI_YOY"), "de": _ser("DE_CPI_YOY"),
                           "uk": _ser("GB_CPI_YOY"), "fr": _ser("FR_CPI_YOY")}}
    res = cycle_calc.compute_snapshot(econ, aux=aux)
    # T68 大宗商品因子旁路（金银比/铜油比/商品广度）：商品日K 窗口不足以做长周期滤波，
    # 故不喂 cycle_phase，作为独立短周期因子附带返回；fail-closed 不估算。
    try:
        from body.core.crawler import commodity_factors as _cf
        res["commodity"] = _cf.snapshot()
    except Exception:
        res["commodity"] = {"status": "blocked", "reason": "商品因子计算失败"}
    return json.dumps(res, ensure_ascii=False)


def get_cycle_curves(series_id="US_GDP_REAL", economies=None):
    """多周期绘图数据：取真实 GDP 序列 → 季度重采样 → 同比折年率 + 各周期滤波曲线。

    委托 cycle_calc 纯函数（零 I/O）；无数据返回 blocked。供 WebUI 周期页与 MCP 用。
    """
    from body.core.crawler import cycle_calc
    from body.core.data_engine import macro_data
    econ_map = CYCLE_ECON_SOURCES
    if economies is None:
        economies = [series_id] if series_id != "US_GDP_REAL" else list(CYCLE_ECON_CURRENT)
    out = {}
    for eid in economies:
        sid = econ_map.get(eid, (series_id, series_id))[0]
        pts = macro_data.get_series_full(sid).get("points") or []
        if not pts:
            out[eid] = {"status": "blocked", "reason": "无序列 %s" % sid}
            continue
        qd, qv = cycle_calc.resample_quarterly([p[0] for p in pts], [p[1] for p in pts])
        out[eid] = cycle_calc.cycle_curves(qv, qd)
        if out[eid].get("status") == "ok":
            out[eid]["name"] = econ_map.get(eid, (sid, sid))[1]
    return json.dumps(out, ensure_ascii=False)


# ---------------- 模拟交易只读桥接（供子 Agent 白名单）----------------
# 铁律：这里只暴露“只读”账户/持仓汇总，供子 Agent 提供背景信息；
# 绝不暴露 open/close/trade 写接口（写权限仅归确定性编排/finance-macro MCP 的 trade 工具）。
