"""livelihood/query.py — 民生查询（中国民生：失业率/CPI/收入/消费/食品价格）。

从 macro_series 表只读查询（与宏观同表同约定）；确定性 typed code，fail-closed（不伪造）。
get_livelihood_snapshot 返回各指标最新值+前值变化+迷你走势；get_livelihood_series 返回完整序列。
"""
import logging
from .db import log


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


# 民生板展示序列（中国）：series_id -> (中文名, 单位)
LIVELIHOOD_IDS = {
    "CN_UNEMP": ("中国城镇调查失业率", "%"),
    "CN_UNEMP_2559": ("中国25-59岁失业率", "%"),
    "CN_UNEMP_LOCAL": ("中国本地户籍失业率", "%"),
    "CN_UNEMP_NONLOCAL": ("中国外来户籍失业率", "%"),
    "CN_CPI_YOY": ("中国CPI同比", "%"),
    "CN_INCOME": ("全国居民收入(累计,东财)", "元"),
    "CN_INCOME_YOY": ("全国居民收入累计同比(东财)", "%"),
    "CN_RETAIL": ("社会消费品零售总额(当月)", "亿元"),
    "CN_RETAIL_YOY": ("社会消费品零售总额同比", "%"),
    "CN_FOOD_BASKET": ("菜篮子食品价格指数(农业农村部)", "点"),
    "CN_FOOD_BASKET_YOY": ("菜篮子食品价格近1年涨跌幅", "%"),
    # 食品批发价（价格表+大宗 best-effort，元/kg）
    "CN_FOOD_BLACK_SESAME": ("黑芝麻批发价", "元/kg"),
    "CN_FOOD_PEANUT": ("花生批发价", "元/kg"),
    "CN_FOOD_RED_DATE": ("红枣批发价", "元/kg"),
    "CN_FOOD_XYLITOL": ("木糖醇批发价", "元/kg"),
    "CN_FOOD_MALTITOL": ("麦芽糖醇批发价", "元/kg"),
    "CN_FOOD_MALTOSE": ("麦芽糖浆批发价", "元/kg"),
    "CN_FOOD_RICE": ("大米批发价", "元/kg"),
    "CN_FOOD_WHEAT": ("小麦批发价", "元/kg"),
}


def get_livelihood_snapshot(spark_points=40):
    """民生面板数据（中国）：最新值+前值变化+近 spark_points 个点（供迷你走势）。

    返回 [{"sid","name","unit","latest","date","prev","delta","spark"}]；
    spark 为升序数值列表（可能比 spark_points 短）。无数据序列跳过（不伪造）。
    """
    conn = _pkg().get_conn()
    out = []
    for sid, (name, unit) in LIVELIHOOD_IDS.items():
        rows = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT ?", (sid, spark_points)).fetchall()
        if not rows:
            continue
        latest, prev = rows[0], (rows[1] if len(rows) > 1 else None)
        entry = {"sid": sid, "name": name, "unit": unit,
                 "latest": latest["value"], "date": latest["date"],
                 "spark": [r["value"] for r in reversed(rows)
                           if r["value"] is not None]}
        if prev is not None:
            entry["prev"] = prev["value"]
            if latest["value"] is not None and prev["value"] is not None:
                entry["delta"] = round(latest["value"] - prev["value"], 3)
        out.append(entry)
    return out


def get_livelihood_series(series_id, days=90, limit=400):
    """民生单指标序列（升序）。series_id 在 LIVELIHOOD_IDS 内；返回 {sid,name,unit,points}。"""
    sid = str(series_id or "").strip()
    if sid not in LIVELIHOOD_IDS:
        return {"status": "blocked", "reason": "unknown_series",
                "sid": sid, "name": None, "unit": None, "points": []}
    name, unit = LIVELIHOOD_IDS[sid]
    conn = _pkg().get_conn()
    rows = conn.execute(
        "SELECT date, value FROM macro_series WHERE series_id=? "
        "ORDER BY date DESC LIMIT ?", (sid, int(limit or 400))).fetchall()
    points = [{"date": r["date"], "value": r["value"]}
              for r in reversed(rows) if r["value"] is not None]
    return {"status": "ok", "sid": sid, "name": name, "unit": unit, "points": points}


def get_food_price():
    """食品批发价快照（价格表 + 大宗 best-effort 覆盖）。返回 {sid,name,price,unit,date,source} 列表。"""
    conn = _pkg().get_conn()
    out = []
    for sid in ("CN_FOOD_BLACK_SESAME", "CN_FOOD_PEANUT", "CN_FOOD_RED_DATE",
                "CN_FOOD_XYLITOL", "CN_FOOD_MALTITOL", "CN_FOOD_MALTOSE",
                "CN_FOOD_RICE", "CN_FOOD_WHEAT"):
        info = LIVELIHOOD_IDS.get(sid)
        if not info:
            continue
        name, unit = info
        r = conn.execute(
            "SELECT date, value, source FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT 1", (sid,)).fetchone()
        if r:
            out.append({"sid": sid, "name": name, "price": r["value"],
                        "unit": unit, "date": r["date"], "source": r["source"]})
    return out


def get_agri_price():
    """中华粮网农产品价快照（玉米/粳稻/籼稻全国均价，元/吨）。

    独立于食品（kind=food）；series_id CN_AGRI_*；无数据跳过（不伪造）。
    """
    from .ingest_cngrain import AGRI_SERIES
    conn = _pkg().get_conn()
    out = []
    for sid, info in AGRI_SERIES.items():
        name, unit = info
        r = conn.execute(
            "SELECT date, value, source FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT 1", (sid,)).fetchone()
        if r:
            out.append({"sid": sid, "name": name, "price": r["value"],
                        "unit": unit, "date": r["date"], "source": r["source"]})
    return out


def get_poi_density():
    """OSM POI 密度快照（商圈：综合/餐饮/零售，个/km²）。动态查 CN_POI_DENSITY_* 系列。"""
    conn = _pkg().get_conn()
    rows = conn.execute(
        "SELECT series_id, date, value, name, unit FROM macro_series "
        "WHERE series_id LIKE 'CN_POI_DENSITY%' AND value IS NOT NULL "
        "ORDER BY series_id").fetchall()
    out = []
    seen = set()
    for r in rows:
        if r["series_id"] in seen:
            continue
        seen.add(r["series_id"])
        out.append({"sid": r["series_id"], "name": r["name"], "value": r["value"],
                    "unit": r["unit"] or "个/km²", "date": r["date"]})
    return out


def get_livelihood_summary():
    """民生概览（供 api_v1 / MCP）：各指标最新值 + 数据健康。"""
    items = get_livelihood_snapshot(spark_points=6)
    return {"status": "ok" if items else "empty", "count": len(items), "items": items}


# 人口域系列（sid -> (中文名, 单位)）——独立于 food/agri/poi
DEMO_IDS = {
    "CN_DEMO_POP": ("年末总人口", "万人"),
    "CN_DEMO_BIRTH": ("全年出生人口", "万人"),
    "CN_DEMO_BIRTH_RATE": ("出生率", "‰"),
    "CN_DEMO_DEATH": ("全年死亡人口", "万人"),
    "CN_DEMO_DEATH_RATE": ("死亡率", "‰"),
    "CN_DEMO_NATURAL_RATE": ("自然增长率", "‰"),
    "CN_DEMO_AGE60": ("60周岁及以上人口", "万人"),
    "CN_DEMO_AGE65": ("65周岁及以上人口", "万人"),
    "CN_DEMO_LABOR": ("16-59岁劳动年龄人口", "万人"),
    "CN_DEMO_URBAN": ("城镇化率", "%"),
    "CN_DEMO_LIFEEXPECT": ("人均预期寿命", "岁"),
    "CN_DEMO_DEPENDENCY": ("65岁及以上老年抚养比", "%"),
    "CN_DEMO_SEXRATIO": ("出生人口性别比", ""),
    "CN_DEMO_MARRIAGE": ("结婚登记", "万对"),
    "CN_DEMO_MARRIAGE_RATE": ("结婚率", "‰"),
    "CN_DEMO_DIVORCE": ("离婚登记", "万对"),
    "CN_DEMO_DIVORCE_RATE": ("离婚率", "‰"),
    "CN_DEMO_MIGRANT": ("流动人口", "万人"),
    "CN_DEMO_EDUC_YEARS": ("平均受教育年限", "年"),
    "CN_DEMO_MALE": ("男性人口", "万人"),
    "CN_DEMO_FEMALE": ("女性人口", "万人"),
}


def get_demographic():
    """人口域快照（出生/死亡/老龄化/城镇化/预期寿命，年度口径）。

    独立于 food/agri/poi（CN_DEMO_* 前缀）；从 macro_series 只读，无数据跳过（不伪造）。
    返回 {"status","count","items":[{sid,name,value,unit,date}]}。
    """
    conn = _pkg().get_conn()
    out = []
    for sid, (name, unit) in DEMO_IDS.items():
        r = conn.execute(
            "SELECT date, value FROM macro_series WHERE series_id=? "
            "ORDER BY date DESC LIMIT 1", (sid,)).fetchone()
        if r and r["value"] is not None:
            item = {"sid": sid, "name": name, "value": r["value"],
                    "unit": unit, "date": r["date"]}
            # 出生人口性别比：补充口径说明（每 100 个女婴对应男婴数，同比 -0.2）
            if sid == "CN_DEMO_SEXRATIO":
                item["note"] = "每100个女婴对应111.5个男婴（同比-0.2，卫健委2025公报）"
            out.append(item)
    return {"status": "ok" if out else "empty", "count": len(out), "items": out}
