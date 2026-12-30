"""mcp.py — 民生域 MCP 工具（livelihood 民生查询）。

对接 body/core/data_engine/livelihood（中国民生：失业率/CPI/收入/社零/食品价格）。
确定性 typed code，fail-closed（不伪造）。kind=snapshot（默认，各指标最新+走势）| series（单指标序列）。
注意：与宏观域 employment（11 国就业指标快照）互补——本工具聚焦中国民生（含 4 口径失业率）。
"""
from __future__ import annotations

from typing import Optional, Literal

from body._shared.mcp_common import _envelope

try:
    from body.core.data_engine import livelihood as _lv
    _LV_READY = True
except Exception:
    _lv = None
    _LV_READY = False


def livelihood(kind: str = "snapshot", series_id: str = "", city: str = "",
               bounds: str = "") -> dict:
    """民生查询（中国：失业率/CPI/收入/消费/食品价格）。

    kind: snapshot（默认，各指标最新值+前值变化+迷你走势）| series（单指标完整序列，需 series_id）
         | food（食品批发价：黑芝麻/花生/红枣/木糖醇/麦芽糖醇/麦芽糖浆/大米/小麦）
         | poi（OSM POI 密度：商圈综合/餐饮/零售，个/km²）。
    series_id: series 模式必填（如 CN_UNEMP / CN_CPI_YOY / CN_RETAIL / CN_FOOD_BASKET）。
    返回 {status, ...}；无数据/参数非法 → blocked（fail-closed，不伪造）。
    """
    if not _LV_READY:
        return {"status": "blocked", "reason": "livelihood_module_missing"}
    try:
        if kind == "series":
            if not series_id:
                return {"status": "blocked", "reason": "series_id_required"}
            return _lv.get_livelihood_series(series_id)
        if kind == "food":
            return {"status": "ok", "count": len(_lv.get_food_price()),
                    "items": _lv.get_food_price()}
        if kind == "agri":
            return {"status": "ok", "count": len(_lv.get_agri_price()),
                    "items": _lv.get_agri_price()}
        if kind == "demographic":
            # 人口域（出生/死亡/老龄化/城镇化/预期寿命，年度口径，独立前缀 CN_DEMO_*）
            return _lv.get_demographic()
        if kind == "poi":
            _b = None
            if bounds:
                try:
                    _b = tuple(float(x) for x in bounds.split(","))
                    if len(_b) != 4:
                        return {"status": "blocked", "reason": "bounds 须 4 个数字 (s,w,n,e)"}
                except Exception:
                    return {"status": "blocked", "reason": "bounds 格式错误 (s,w,n,e)"}
            if city or _b:
                try:
                    return _lv.query_poi_density(city=city, bounds=_b)
                except Exception as e:
                    return {"status": "blocked", "reason": str(e)[:80],
                            "hint": "geocode/Overpass 不可达；可传 bounds=(s,w,n,e)"}
            items = _lv.get_poi_density()
            return {"status": "ok" if items else "empty", "count": len(items), "items": items}
        return _lv.get_livelihood_summary()
    except Exception as e:
        return {"status": "blocked", "reason": "query_failed", "detail": str(e)}


def register_mcp(mcp):
    """向 FastMCP 实例注册 民生域 的 livelihood 工具。"""
    mcp.tool()(livelihood)
    return 1
