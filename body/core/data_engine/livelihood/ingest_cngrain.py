"""livelihood/ingest_cngrain.py — 中华粮网农产品（玉米/粳稻/籼稻）价格接入。

数据源：中华粮网（cngrain.com，粮油全产业链垂直门户，全国均价）。
  - 玉米：/breed/corn 行情综述（全国均价，元/吨，+涨跌%）。
  - 稻谷：/breed/Rice/1473499574540349442/2137751759538372610 稻谷行情综述
    （普通粳稻 / 普通中晚籼稻 / 早籼稻 全国价，元/吨）。
注意：本模块属「农产品」域（kind=agri），与「食品」（kind=food 的 8 品批发价）
不同——不混入食品。中华粮网行情综述/收购价文章正文需登录，但价格记录经
SSR/Nuxt 序列化在页面 HTML 中，可免登录解析。
"""
import logging
import re
from body.external.webui import source_health
from .db import _upsert_series

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/122.0 Safari/537.36")

# 农产品 series_id（与食品 CN_FOOD_* 区分，独立前缀 CN_AGRI_*）
AGRI_SERIES = {
    "CN_AGRI_CORN": ("玉米全国均价(中华粮网)", "元/吨"),
    "CN_AGRI_JAPONICA": ("普通粳稻全国均价(中华粮网)", "元/吨"),
    "CN_AGRI_EARLY_RICE": ("早籼稻全国均价(中华粮网)", "元/吨"),
    "CN_AGRI_MID_LATE_RICE": ("普通中晚籼稻全国均价(中华粮网)", "元/吨"),
}

CORN_URL = "https://www.cngrain.com/breed/corn"
RICE_REVIEW_URL = ("https://www.cngrain.com/breed/Rice/"
                   "1473499574540349442/2137751759538372610")


def _http_get(url, timeout=25):
    """curl_cffi GET（impersonate chrome，规避部分反爬）。"""
    from curl_cffi import requests as creq
    r = creq.get(url, headers={"User-Agent": UA}, impersonate="chrome",
                 timeout=timeout)
    r.raise_for_status()
    return r.text


def _nuxt_blob(html):
    """提取 Nuxt SSR 序列化 blob（__NUXT_DATA__），价格记录在内。"""
    i = html.find('id="__NUXT_DATA__"')
    if i < 0:
        return ""
    s = html.find(">", i) + 1
    e = html.find("</script>", s)
    return html[s:e] if e > s else ""


def fetch_cngrain_agri():
    """抓取中华粮网农产品全国价（玉米/粳稻/中晚籼稻/早籼稻）。

    返回 {sid: {"price": float, "date": str, "rise": str, "unit": str}}；
    fail-closed：任一品种抓不到则相应字段缺失（不伪造）。
    """
    out = {}
    # 玉米：/breed/corn 全记录（"<id>","<datetime>","全国","全部",<price>,...）
    h = _http_get(CORN_URL)
    m = re.search(r'"\d{6,}","(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})",'
                  r'"全国","全部",(\d{4}\.\d{2}),"(\d{4}-\d{2}-\d{2})",'
                  r'"[^"]*","元/吨","([^"]*)"', h)
    if m:
        out["CN_AGRI_CORN"] = {"price": float(m.group(2)),
                               "date": m.group(3), "rise": m.group(4),
                               "unit": "元/吨"}
    # 稻谷：行情综述（粳稻/中晚籼稻短记录 + 早籼稻全记录）
    b = _nuxt_blob(_http_get(RICE_REVIEW_URL))
    # 早籼稻全记录（带日期，作为同文章粳稻/籼稻参考日期）
    ref_date = ""
    m2 = re.search(r'"\d{6,}","(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})",'
                   r'"全国","早籼稻","全部",(\d{4}\.\d{2}),'
                   r'"(\d{4}-\d{2}-\d{2})","[^"]*","元/吨","([^"]*)"', b)
    if m2:
        out["CN_AGRI_EARLY_RICE"] = {"price": float(m2.group(2)),
                                     "date": m2.group(3), "rise": m2.group(4),
                                     "unit": "元/吨"}
        ref_date = m2.group(3)
    for sid, kind in (("CN_AGRI_JAPONICA", "普通粳稻"),
                      ("CN_AGRI_MID_LATE_RICE", "普通中晚籼稻")):
        mm = re.search(r'"' + kind + r'",(\d{4}\.\d{2})', b)
        if mm:
            out[sid] = {"price": float(mm.group(1)), "unit": "元/吨",
                        "date": ref_date}
    return out


def ingest_cngrain_agri():
    """中华粮网农产品接入：抓取 + upsert macro_series（幂等）。"""
    data = fetch_cngrain_agri()
    conn = _pkg().get_conn()
    pts = []
    for sid, rec in data.items():
        info = AGRI_SERIES.get(sid)
        if not info:
            continue
        name, unit = info
        date = rec.get("date") or ""
        price = rec.get("price")
        if not date or price is None:
            continue
        pts.append((sid, date[:10], price, name, unit))
    n = 0
    if pts:
        n = _upsert_series(conn, pts, "CNGRAIN:agri")
    source_health.record("CNGRAIN:agri", True, "玉米/粳稻/籼稻全国价")
    return n


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l
