"""module.py — 民生域模块（fetch_livelihood 供 core_engine 委托）。

委托 body/core/data_engine/livelihood（同表 macro_series，确定性非 LLM）。
"""
import logging
from body.core.data_engine import livelihood as _lv


def fetch_livelihood(kind="snapshot", series_id="", city="", bounds=None):
    """民生查询（中国：失业率/CPI/收入/社零/食品价格）。kind=snapshot|series|food。"""
    if kind == "series":
        if not series_id:
            return {"status": "blocked", "reason": "series_id_required"}
        return _lv.get_livelihood_series(series_id)
    if kind == "poi":
        if city or bounds:
            try:
                return _lv.query_poi_density(city=city, bounds=bounds)
            except Exception as e:
                return {"status": "blocked", "reason": str(e)[:80],
                        "hint": "geocode/Overpass 不可达；可传 bounds=(s,w,n,e) 坐标"}
        items = _lv.get_poi_density()
        return {"status": "ok" if items else "empty", "count": len(items), "items": items}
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
        if city or bounds:
            try:
                return _lv.query_poi_density(city=city, bounds=bounds)
            except Exception as e:
                return {"status": "blocked", "reason": str(e)[:80],
                        "hint": "geocode/Overpass 不可达；可传 bounds=(s,w,n,e) 坐标"}
        items = _lv.get_poi_density()
        return {"status": "ok" if items else "empty", "count": len(items), "items": items}
    return _lv.get_livelihood_summary()


def fetch_livelihood_ingest(force=False):
    """民生采集（24h 节流，仿 macro_heavy）。"""
    return _lv.ingest_livelihood(force=force)
