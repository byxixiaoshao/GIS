"""commodities域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_commodities。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def _fetch_history_map(ta, keys, days):
    """并发抓取各品种近 N 日历史（新浪外盘日K，逐个请求较慢）；无 days/keys 返回 {}。

    clamp 上限由调用方保证；单品种失败降级为空列表（不伪造）。
    """
    if not days or not keys:
        return {}
    from concurrent.futures import ThreadPoolExecutor

    def _h(k):
        try:
            return k, [(d, float(c)) for d, c in (ta.get_commodities_history(k, days=days) or [])
                      if c is not None][-days:]
        except Exception as e:
            log.warning("商品历史 %s 失败: %s", k, e)
            return k, []

    with ThreadPoolExecutor(max_workers=min(5, len(keys))) as ex:
        return dict(ex.map(_h, keys))


def _price_of(items, k):
    """取品种 k 的当前价（四舍五入）；缺失 → None（fail-closed，不估算）。"""
    return _round_or_none((items.get(k) or {}).get("price"))


def _build_ratios(items):
    """构建品种间比价（金银比/金油比/铜油比/豆玉比/油粕比）。

    任一价缺失 → value=None + note 标注（不估算）。
    """
    def _price(k):
        return _round_or_none((items.get(k) or {}).get("price"))

    def _ratio(name, num, den, note):
        a, b = _price(num), _price(den)
        if not a or not b:
            return {"numerator": num, "denominator": den, "value": None, "note": note + "（数据缺失，不估算）"}
        return {"numerator": num, "denominator": den, "value": round(a / b, 3), "note": note}

    return {
        "gold_silver": _ratio("gold_silver", "gold", "silver",
                              "金银比=GC=F/SI=F，两者同为美元/金衡盎司，单位一致可直接比"),
        "gold_oil": _ratio("gold_oil", "gold", "crude_oil",
                           "金油比=GC=F/CL=F（美元/盎司 ÷ 美元/桶），惯例相对强度指标，非严格量纲可比"),
        "copper_oil": _ratio("copper_oil", "copper", "crude_oil",
                             "铜油比=HG=F/CL=F（美元/磅 ÷ 美元/桶），惯例相对强度指标，非严格量纲可比"),
        "soybean_corn": _ratio("soybean_corn", "soybean", "corn",
                               "豆玉比=ZS=F/ZC=F（美分/蒲式耳），全球蛋白饲料与能量饲料比价"),
        "soyoil_soymeal": _ratio("soyoil_soymeal", "soyoil", "soymeal",
                                 "油粕比=ZL=F/ZM=F，压榨产业链下游油/粕相对强弱的惯例指标"),
    }


def _normalize_item(key, it, days=0, hist=None):
    """单条商品条目归一（commodities 特有适配：品种键 + 价格转 float + as_of 提取 + 可选 history）。

    从 get_commodities 原始条目抽出归一逻辑，供 CommoditiesModule._adapt / clean_commodities
    复用；返回新 dict（不改调用方原条目）；price 无法解析 → price=None（fail-closed 不伪造）。
    """
    it = dict(it or {})
    it["key"] = key
    if it.get("time"):
        it["as_of"] = it["time"]
    p = it.get("price")
    if p is not None:
        try:
            it["price"] = float(p)
        except (TypeError, ValueError):
            it["price"] = None
    if days:
        it["history"] = hist or []
    return it


def clean_commodities(raw, keys=None, days=0, hist_map=None):
    """批量清洗/归一：把 get_commodities 原始 dict 规范化为 items + ratios + ok/unavailable。

    raw: 原始 {key: {...}} dict（get_commodities 解析结果）。
    keys: 要保留的品种键（None=全部，按 raw.keys()）。
    days: >0 附带 history（hist_map 提供）；hist_map: {key: [(date, close), ...]}。
    返回 {items, ratios, ok, unavailable}；价格缺失 → unavailable（fail-closed，不估算）。
    """
    raw = raw or {}
    keys = list(keys) if keys else list(raw.keys())
    hist_map = hist_map or {}
    items = {}
    for k in keys:
        items[k] = _normalize_item(k, raw.get(k), days=days, hist=hist_map.get(k))
    ratios = _build_ratios(items)
    ok = [k for k in keys if _price_of(items, k) is not None]
    return {"items": items, "ratios": ratios,
            "ok": sorted(ok), "unavailable": sorted(set(keys) - set(ok))}


def fetch_commodities(symbols="", days=0):
    """大宗商品行情（复用 monitor/tools_api 已有商品能力，MCP commodities 工具的数据层）。

    品种键（tools_api._COMMODITY_SINA）：crude_oil/brent/natgas/gold/gold_spot/silver/
    copper/corn/wheat/soybean/soymeal/soyoil/rapeseed/cotton/bitcoin；symbols 逗号分隔过滤，留空=全部。
    days>0 时对每个品种附近 N 日历史（新浪外盘日K，逐个请求较慢）。
    ratios：gold_silver（金银比，单位一致）/gold_oil/copper_oil（惯例直接比价的相对强度）/
    soybean_corn（豆玉比=ZS=F/ZC=F，全球蛋白/能量饲料比价）/soyoil_soymeal（油粕比=ZL=F/ZM=F）；
    任一价缺失 → null，不估算（fail-closed）。价格缺失的品种列在 unavailable。
    """
    _ta = _load_tools_api()
    if _ta is None:
        return {"status": "blocked", "reason": "tools_api 加载失败，取价不可用（fail-closed）"}
    req = [k.strip().lower() for k in str(symbols or "").split(",") if k.strip()]
    try:
        raw = json.loads(_ta.get_commodities())
    except Exception as e:
        log.warning("get_commodities 失败: %s", e)
        return {"status": "blocked", "reason": "商品实时行情取不到: %s" % e}
    if not isinstance(raw, dict) or not raw:
        return {"status": "blocked", "reason": "get_commodities 返回空，不伪造"}
    unknown = sorted(set(req) - set(raw.keys()))
    keys = [k for k in req if k in raw] if req else list(raw.keys())
    if not keys:
        return {"status": "blocked", "reason": "无有效品种（unknown=%s）" % ",".join(unknown or ["-"]),
                "unknown_symbols": unknown}
    days = max(0, min(int(days or 0), 500))
    hist_map = _fetch_history_map(_ta, keys, days)
    cleaned = clean_commodities(raw, keys=keys, days=days, hist_map=hist_map)
    return {"keys": keys, "ok": cleaned["ok"], "items": cleaned["items"],
            "ratios": cleaned["ratios"], "unavailable": cleaned["unavailable"],
            "unknown_symbols": unknown,
            "as_of_note": "价格为主源实时/最近成交（周末休市为最近收盘价）；休市旧价不做交易依据"}
