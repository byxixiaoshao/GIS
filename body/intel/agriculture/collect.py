"""农业域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_agriculture（农产品行情+USDA+政策聚合）。
采集辅助暂委托 core_engine（agriculture_data 已迁 engine.py，门面转发）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def _build_agri_items(req, items):
    """从商品行情 items 提取农业品种字段子集（fail-closed：缺失跳过，不伪造）。"""
    agri_items = {}
    for k in req:
        it = dict(items.get(k) or {})
        if it:
            agri_items[k] = {"name": it.get("name"), "price": it.get("price"),
                             "change": it.get("change"), "change_pct": it.get("change_pct"),
                             "high": it.get("high"), "low": it.get("low"),
                             "as_of": it.get("as_of"), "source": it.get("source")}
    return agri_items


def _fetch_agri_sections(_ad, limit):
    """抓取 NASS / 农业农村部 / USDA 基本面 / 作物数据四个子部分，各自 fail-closed。

    _ad 为 None 时四个子部分均 blocked（agriculture_data 不可用）；单子部分异常或
    未返回 ok → 该子部分 blocked + reason，不影响其他子部分。
    """
    nass = {"status": "blocked", "reason": "agriculture_data 不可用"}
    moa = {"status": "blocked", "reason": "agriculture_data 不可用"}
    fund = {"status": "blocked", "reason": "agriculture_data 不可用"}
    cropf = {"status": "blocked", "reason": "agriculture_data 不可用"}
    if _ad is not None:
        calls = (("nass", _ad.nass_releases, {"limit": limit}),
                 ("moa", _ad.moa_agri_news, {"limit": limit}),
                 ("fund", _ad.usda_fundamentals, {"limit": limit}),
                 ("cropf", _ad.usda_crop_facts, {}))
        for field, fn, kwargs in calls:
            try:
                r = fn(**kwargs)
            except Exception as e:
                r = {"status": "blocked", "reason": "农业抓取异常: %s" % e}
            if not isinstance(r, dict) or r.get("status") != "ok":
                r = dict(r or {})
                r.setdefault("status", "blocked")
                r.setdefault("reason", "农业子部分未返回 ok")
            if field == "nass":
                nass = r
            elif field == "moa":
                moa = r
            elif field == "fund":
                fund = r
            elif field == "cropf":
                cropf = r
    return nass, moa, fund, cropf


def fetch_agriculture(limit=10, since_hours=48, symbols=""):
    """全球农业情报（确定性聚合，非 LLM）：① 农产品行情（CBOT 大豆/玉米/小麦/豆粕/豆油/棉花/菜籽）
    ② 比价（豆玉比/油粕比）③ 食品价格压力（篮子当日涨跌聚合，纯实时真值）
    ④ 美国NASS今日/近期发布 ⑤ 中国农业农村部政策与要闻
    ⑥ USDA ESMIS 基本面报告日历（产量/库存/播种意向/种植面积）
    ⑦ USDA Crop Production 数值解析（主要作物 US 面积/单产/产量真值，ZIP→CSV）。
    注：农业关键词新闻已交通用新闻系统（news），农业情报不串领域。
    任一子部分失败 → 该部分 status=blocked + reason（fail-closed，不伪造、不影响其他部分）。
    """
    req = [k.strip() for k in (symbols or ",".join(_AGRI_KEYS)).split(",") if k.strip()]
    req = [k for k in req if k in _AGRI_KEYS] or list(_AGRI_KEYS)
    cmd = fetch_commodities(symbols=",".join(req))
    if not isinstance(cmd, dict):  # fail-closed：商品源失败（None）→ 空，不崩溃不伪造
        cmd = {}
    items = cmd.get("items") if "items" in cmd else {}
    agri_items = _build_agri_items(req, items)
    ratios = {k: v for k, v in (cmd.get("ratios") or {}).items()
              if k in ("soybean_corn", "soyoil_soymeal")}
    out = {"status": "ok", "as_of": time.strftime("%Y-%m-%d %H:%M:%S"),
           "items": agri_items, "ratios": ratios,
           "food_price_pressure": _agri_food_pressure(agri_items)}
    _ad = _load_agri_data()
    nass, moa, fund, cropf = _fetch_agri_sections(_ad, limit)
    out["nass_releases"] = nass
    out["china_agri_policy"] = moa
    out["usda_fundamentals"] = fund
    out["crop_facts"] = cropf
    if nass.get("status") != "ok" and moa.get("status") != "ok" \
            and fund.get("status") != "ok" and cropf.get("status") != "ok" and not agri_items:
        out["status"] = "blocked"
        out["reason"] = "农业情报各子部分均不可用（fail-closed）"
    return out
