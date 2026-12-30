import datetime
import json
import sqlite3
from .db import get_conn
from .liquidity import get_global_liquidity

def get_event_tag_counts(hours=24, item_limit=30, top_per_category=3):
    """get_event_tag_counts（实现迁 monitor/domains/geo/tools.py，功能域拆分）。"""
    from body.intel.geo.tools import get_event_tag_counts as _f
    return _f(hours=hours, item_limit=item_limit, top_per_category=top_per_category)



def get_macro_indicators(region="all"):
    """分区域宏观指标：近期政策事件 + 7 日政策频次（+ 美国利率/美元代理）。

    注：本地无 CPI/PMI 等经济数据源，故不产出该类数据（避免编造）；
    以「政策事件密度」与「利率/美元代理」作为宏观松紧的可得代理。
    返回 JSON 字符串：{"regions":{区域码:{recent_policies[], policy_count_7d,
    rates_proxy(仅US)}}, "note": str}。
    """
    # 原 tools_api 模块级常量（S4 宏观域拆分时被遗漏，此处恢复）。
    _MACRO_REGIONS = ("CN", "US", "EU", "JP")
    region = str(region or "all").strip().upper()
    regions = _MACRO_REGIONS if region in ("ALL", "") else (region,)
    conn = get_conn("policy")
    out = {}
    try:
        for rg in regions:
            recent = conn.execute(
                "SELECT title, source, publish_time FROM policies "
                "WHERE region=? ORDER BY publish_time DESC, id DESC LIMIT 5",
                (rg,)).fetchall()
            c7 = conn.execute(
                "SELECT COUNT(*) FROM policies WHERE region=? "
                "AND publish_time >= datetime('now', 'localtime', '-7 days')",
                (rg,)).fetchone()[0]
            out[rg] = {"recent_policies": [dict(r) for r in recent],
                       "policy_count_7d": c7}
    except sqlite3.OperationalError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    finally:
        conn.close()
    if "US" in out:
        try:
            liq = json.loads(get_global_liquidity())
            out["US"]["rates_proxy"] = {
                it["symbol"]: {"name": it["name"], "level": it["level"],
                               "change_pct": it["change_pct"]}
                for it in liq.get("items", [])
                if it["symbol"] in ("DX-Y.NYB", "^TNX", "^IRX")}
        except Exception as e:
            out["US"]["rates_proxy"] = {"error": str(e)}
    return json.dumps({"regions": out,
                       "note": "本地无 CPI/PMI 源，宏观松紧以政策频次+利率/美元代理衡量"},
                      ensure_ascii=False)


def get_macro_snapshot():
    """宏观仪表盘快照：真实 CPI/PMI/PPI/利率/VIX/LPR 等结构化序列（来自 macro_data）。

    返回 JSON 字符串：{series:{series_id:{name,unit,points[{date,value}...]}},
    real_rate, calendar_next, updated_at}。供 MacroAgent/IndustryAgent/VolatilityAgent 用。
    """
    try:
        from body.core.data_engine import macro_data
        return json.dumps(macro_data.get_macro_snapshot(), ensure_ascii=False)
    except Exception as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)


def get_volatility():
    """波动率/恐慌代理：CBOE VIX（真实序列，来自 macro_data）+ 事件热度。

    VIX 无真值或过旧时诚实返回 error 字段（不估算）。返回 JSON 字符串。
    """
    out = {"vix": None, "vix_change_pct": None, "source": "error",
           "note": ""}
    try:
        from body.core.data_engine import macro_data
        ser = macro_data.get_macro_series("VIX", days=30)
        pts = ser.get("points") or []
        if len(pts) >= 2:
            last = float(pts[-1][1])
            prev = float(pts[-2][1])
            out = {"vix": round(last, 2),
                   "vix_change_pct": round((last - prev) / prev * 100, 2)
                   if prev else None,
                   "source": "CBOE官方CSV",
                   "note": "近30日真实收盘，非估算"}
        elif pts:
            out = {"vix": round(float(pts[-1][1]), 2),
                   "source": "CBOE官方CSV", "note": "仅1点，无涨跌可比"}
    except Exception as e:
        out["note"] = str(e)
    return json.dumps(out, ensure_ascii=False)


def quant_vix_percentile(series, window=None):
    """VIX 历史分位（恐慌程度）：委托 quant_calc 纯函数计算，Agent 只提交序列。

    返回 JSON 字符串；样本不足/零方差时 status=blocked（不估算）。
    """
    from body.core.crawler import quant_calc
    return json.dumps(quant_calc.vix_percentile(series, window=window),
                      ensure_ascii=False)
