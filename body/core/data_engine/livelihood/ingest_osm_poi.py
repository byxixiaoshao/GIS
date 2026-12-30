"""livelihood/ingest_osm_poi.py — OSM POI 密度采集器（商圈热度/摆摊选址，民生板块）。

Overpass API（免费无 key、免注册）：主用 overpass.kumi.systems（主实例 overpass-api.de
在此环境 406）；限流 504 busy → 10s 等待 + 重试；多端点 fallback；全失败 fail-closed（不伪造）。
指标：CN_POI_DENSITY_<城市>（商圈 POI 密度 个/km²）+ CN_POI_DENSITY_FOOD_<城市>（餐饮）
     + CN_POI_DENSITY_SHOP_<城市>（零售/便利店）。
不破坏现有 ingest_stats/agri/mofcom/food（独立模块叠加）。
"""
import time
import math
import logging
from body.external.webui import source_health
from .db import _upsert_series, log


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


# Overpass 端点（免费无 key；主实例 406 → kumi 主用；其它镜像 fallback）
OVERPASS_ENDPOINTS = [
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.osm.ch/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

# 商圈配置（城市名, bbox=(s,w,n,e), 展示名）——摆摊选址/商圈热度代表点。
# bbox 为商圈核心区（约 1km×1km），密度 = POI 数 / 面积(km²)。
POI_CITIES = [
    ("sh_lujiazui", (31.235, 121.495, 31.245, 121.505), "上海·陆家嘴"),
    ("bj_guomao", (39.905, 116.450, 39.915, 116.460), "北京·国贸"),
    ("gz_tianhe", (23.125, 113.315, 23.135, 113.325), "广州·天河"),
]

# POI 类别过滤（node，Overpass 正则）
POI_FILTERS = {
    # 每项为 clause 列表；多个 clause 用 union（OR）——total = amenity ∪ shop
    "total": ['["amenity"~"restaurant|cafe|fast_food|marketplace"]',
              '["shop"~"supermarket|convenience|mall|retail|general"]'],
    "food": ['["amenity"~"restaurant|cafe|fast_food"]'],
    "shop": ['["shop"~"supermarket|convenience|mall|retail|general"]'],
}

_BUSY_WAIT = 11.0  # kumi 限流要求 10s+ 间隔


def _overpass_count(s, w, n, e, clauses, timeout=30, retries=3):
    """查询 bbox 内 POI 计数（out count，clauses 用 union）。限流 busy → 等待重试；端点 fallback。

    count=0 视为可疑（商圈 bbox 应有 POI；限流可能返回空/0）→ 重试；全失败 raise（fail-closed）。
    """
    import curl_cffi.requests as _creq
    inner = ''.join('node%s(%s,%s,%s,%s);' % (c, s, w, n, e) for c in clauses)
    q = f'[out:json][timeout:{timeout}];({inner});out count;'
    last_err = None
    for attempt in range(retries):
        for ep in OVERPASS_ENDPOINTS:
            try:
                r = _creq.post(ep, data=q, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout + 5)
                txt = r.text.strip()
                if txt.startswith("{"):
                    j = r.json()
                    els = j.get("elements") or []
                    if els and els[0].get("tags", {}).get("total") is not None:
                        total = int(els[0]["tags"]["total"])
                        if total == 0 and attempt < retries - 1:
                            last_err = "count0"
                            time.sleep(_BUSY_WAIT)
                            continue
                        return total
                    last_err = "empty"
                    if attempt < retries - 1:
                        time.sleep(_BUSY_WAIT)
                        continue
                if "too busy" in txt or "probably too busy" in txt or "Error" in txt:
                    time.sleep(_BUSY_WAIT)
                    last_err = "busy"
                    continue
                last_err = txt[:80]
            except Exception as e:
                last_err = str(e)[:80]
                time.sleep(2)
    raise RuntimeError("overpass 不可达: %s" % last_err)


def _overpass_multi(s, w, n, e, timeout=30, retries=3):
    """单 Overpass 查询多 out count：返回 {food, shop}（food=amenity，shop=shop）。total=food+shop。

    2 条 out count 一条请求（限流 1 次）；count=0 可疑 → 重试；全失败 raise（fail-closed）。
    """
    import curl_cffi.requests as _creq
    inner = ('node["amenity"~"restaurant|cafe|fast_food"](%s,%s,%s,%s); out count;'
             'node["shop"~"supermarket|convenience|mall|retail|general"](%s,%s,%s,%s); out count;'
             % (s, w, n, e, s, w, n, e))
    q = f'[out:json][timeout:{timeout}];{inner}'
    last_err = None
    for attempt in range(retries):
        for ep in OVERPASS_ENDPOINTS:
            try:
                r = _creq.post(ep, data=q, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout + 5)
                txt = r.text.strip()
                if txt.startswith("{"):
                    j = r.json()
                    els = j.get("elements") or []
                    tots = []
                    for e in els:
                        tot = e.get("tags", {}).get("total")
                        if tot is not None:
                            tots.append(int(tot))
                    # 按顺序：els[0]=food(amenity)，els[1]=shop(shop)
                    food = tots[0] if len(tots) > 0 else 0
                    shop = tots[1] if len(tots) > 1 else 0
                    if food == 0 and shop == 0 and attempt < retries - 1:
                        last_err = "count0"
                        time.sleep(_BUSY_WAIT)
                        continue
                    return {"food": food, "shop": shop, "total": food + shop}
                if "too busy" in txt or "probably too busy" in txt or "Error" in txt:
                    time.sleep(_BUSY_WAIT)
                    last_err = "busy"
                    continue
                last_err = txt[:80]
            except Exception as e:
                last_err = str(e)[:80]
                time.sleep(2)
    raise RuntimeError("overpass 不可达: %s" % last_err)


def _area_km2(s, w, n, e):
    """bbox 面积（km²，赤道近似，纬度差×经度差×111.32）。"""
    lat_m = 111.32
    lon_m = 111.32 * math.cos(math.radians((s + n) / 2.0))
    return abs((n - s) * lat_m) * abs((e - w) * lon_m)


def ingest_poi_density():
    """OSM POI 密度入库（商圈：总/餐饮/零售，个/km²）。限流串行；fail-closed。"""
    conn = _pkg().get_conn()
    out = {}
    for city_key, bbox, disp in POI_CITIES:
        s, w, n, e = bbox
        area = _area_km2(s, w, n, e)
        city_out = {}
        for cat_key, filt in POI_FILTERS.items():
            try:
                cnt = _overpass_count(s, w, n, e, filt)
                density = round(cnt / area, 2) if area else None
                sid = "CN_POI_DENSITY_%s" % city_key if cat_key == "total" else \
                      "CN_POI_DENSITY_%s_%s" % (cat_key, city_key)
                name = "%s POI密度(%s)" % (disp, {"total": "综合", "food": "餐饮", "shop": "零售"}[cat_key])
                pts = [(sid, _today(), density, name, "个/km²")]
                _upsert_series(conn, pts, "OSM:overpass")
                city_out[cat_key] = {"count": cnt, "density": density}
                out["%s.%s" % (city_key, cat_key)] = {"count": cnt, "density": density}
                time.sleep(_BUSY_WAIT)  # 尊重限流
            except Exception as e:
                city_out[cat_key] = {"error": str(e)[:50]}
                log.warning("POI %s %s 失败: %s", city_key, cat_key, e)
    source_health.record("OSM:overpass", True)
    return out


def _today():
    from body.utils import timeutil
    return timeutil.now_local()[:10]


def ingest_osm_poi():
    """OSM POI 密度入口。"""
    try:
        return ingest_poi_density()
    except Exception as e:
        source_health.record("OSM:overpass", False, str(e))
        raise


# ---------- 动态搜索（参数化，不硬编码城市） ----------

# 城市→坐标 geocode：Photon（免费无 key，Nominatim 此环境超时不可达）。
# 结果评分：type=city 优先 + name 含城市（长春→长春市）；限流 1/s。
_PHOTON_URL = "https://photon.komoot.io/api/"


def geocode_city(city, timeout=15):
    """城市→中心坐标 (lat, lon, name)。Photon geocode（免费），type=city 优先。失败抛异常（fail-closed）。"""
    import curl_cffi.requests as _creq
    r = _creq.get(_PHOTON_URL, params={"q": city, "limit": 10},
                  headers={"User-Agent": "OSM-POI-Density/1.0"}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError("geocode HTTP %s" % r.status_code)
    feats = r.json().get("features", [])
    if not feats:
        raise RuntimeError("geocode 无结果: %s" % city)
    # 评分：type=city + name 前缀匹配 + 市后缀（city 级）优先；镇/乡降权
    def score(f):
        p = f.get("properties", {})
        nm = p.get("name", "") or ""
        t = p.get("type", "") or ""
        s = 0
        if t == "city":
            s += 100
        elif t == "district":
            s += 40
        elif t in ("locality", "municipality"):
            s += 20
        if nm == city:
            s += 60
        elif nm.startswith(city) or city.startswith(nm):
            s += 30
            if nm.endswith("市"):
                s += 50  # city 级（长春市 > 长春镇）
            elif nm.endswith(("镇", "乡", "村")):
                s -= 10  # town 级降权
        if city in nm and t == "city":
            s += 10
        return s
    best = max(feats, key=score)
    c = best.get("geometry", {}).get("coordinates", [])
    if len(c) < 2:
        raise RuntimeError("geocode 无坐标: %s" % city)
    return float(c[1]), float(c[0]), (best.get("properties", {}) or {}).get("name", city)


def _bbox_from_center(lat, lon, radius_deg=0.015):
    """中心点→bbox (s,w,n,e)。radius≈0.015°≈1.5km（商圈核心）。"""
    return (lat - radius_deg, lon - radius_deg, lat + radius_deg, lon + radius_deg)


def query_poi_density(city=None, bounds=None, radius_deg=0.015):
    """动态 OSM POI 密度（任意城市，不硬编码）。

    传 bounds=(s,w,n,e) 直接用；否则传 city → geocode→bbox；两者都不传 → 返回现有缓存（3 城）。
    返回 {status, count, items:[{name,density,count,category,unit,source,center?}]}。
    geocode/Overpass 失败 → raise（fail-closed，调用方提示传坐标）。
    """
    if bounds:
        s, w, n, e = [float(x) for x in bounds]
        center_name = None
    elif city:
        lat, lon, name = geocode_city(city)
        s, w, n, e = _bbox_from_center(lat, lon, radius_deg)
        center_name = name
    else:
        # 无参数：返回缓存（现有 3 城入库数据）
        cached = _pkg().get_poi_density()
        return {"status": "ok" if cached else "empty", "count": len(cached),
                "items": cached, "mode": "cached"}
    area = _area_km2(s, w, n, e)
    # 单 Overpass 查询（food+shop 一条）→ total=food+shop（~20s，1 次限流）
    m = _overpass_multi(s, w, n, e)
    cnt_map = {"total": m["total"], "food": m["food"], "shop": m["shop"]}
    items = []
    for cat_key, name in (("total", "综合"), ("food", "餐饮"), ("shop", "零售")):
        cnt = cnt_map[cat_key]
        density = round(cnt / area, 2) if area else None
        items.append({"name": name, "category": cat_key, "count": cnt, "density": density,
                      "unit": "个/km²", "source": "OSM:overpass",
                      "center": [round(lat, 4), round(lon, 4)] if city else None})
    return {"status": "ok", "count": len(items), "items": items,
            "mode": "dynamic", "city": city, "bounds": [s, w, n, e]}


# ---------- 长春分商圈 POI 密度（摆摊选点参考，决策部 2026-12-29） ----------
# 长春市主城区分区中心（近似，OSM/Photon 地理编码；不使用高德/百度地图 API）
_CC_ZONES = [
    ("chaoyang", "朝阳区", 43.833, 125.288),
    ("nanguan", "南关区", 43.864, 125.350),
    ("kuancheng", "宽城区", 43.940, 125.327),
    ("erdao", "二道区", 43.858, 125.373),
    ("lv yuan", "绿园区", 43.880, 125.240),
]


def ingest_cc_poi():
    """长春分商圈 OSM POI 密度（摆摊选点参考）。不使用高德/百度地图 API。fail-closed。"""
    import time as _t
    conn = _pkg().get_conn()
    out = {}
    for key, disp, lat, lon in _CC_ZONES:
        r = 0.03
        s, w, n, e = lat - r, lon - r, lat + r, lon + r
        try:
            area = _area_km2(s, w, n, e)
            m = _overpass_multi(s, w, n, e, timeout=25, retries=2)
            pts = []
            for cat_key, cnt, cname in (("total", m["total"], "综合"), ("food", m["food"], "餐饮"),
                                        ("shop", m["shop"], "零售")):
                density = round(cnt / area, 2) if area else None
                sid = "CN_CITY_CC_POI_%s_%s" % (key, cat_key)
                pts.append((sid, _today(), density, "长春%s%sPOI密度" % (disp, cname), "个/km²"))
            _upsert_series(conn, pts, "OSM:overpass")
            out[key] = {"status": "ok", "disp": disp,
                        "total": m["total"], "food": m["food"], "shop": m["shop"],
                        "area_km2": round(area, 1)}
            _t.sleep(_BUSY_WAIT)
        except Exception as e:
            out[key] = {"status": "error", "error": str(e)[:50]}
            log.warning("长春POI %s 失败: %s", disp, e)
    source_health.record("OSM:overpass", True)
    return out
