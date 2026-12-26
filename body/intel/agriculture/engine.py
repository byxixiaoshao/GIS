#!/usr/bin/env python3
"""agriculture_data.py — 农业情报确定性抓取（纯 HTML / RSS 解析，无 LLM，不写库）。

数据源（本容器网络实测可达，均须带浏览器 UA）：
  1) USDA NASS 发布清单  /data-and-statistics/todays-releases
     两段：<div class="nass-release-schedule__today">（Today's Releases）与
     <div class="nass-release-schedule__upcoming">（Upcoming Releases）。
     日期在 <h3 class="...__upcoming-date"><time datetime="YYYY-MM-DD"> 上。
  2) 农业农村部（必须 https）：要闻动态 /xw/zwdt/ 与 政府信息公开（政策类）
     /govpublic/ 部门 id 列表页；文章链接形如
     /govpublic/<CATEGORY>/YYYYMM/tYYYYMMDD_<id>.htm，日期在 URL 里。
  3) USDA ESMIS 官方数字库（esmis.nal.usda.gov，农业基本面）：
     crop-production（产量）/ grain-stocks（库存）/ prospective-plantings（播种意向）/
     acreage（种植面积）四类报告日历；每行含报告详情（View）与 PDF/TXT/ZIP
     数据文件下载链接。

复用（不重写抓取器）：core_engine.fetch_news（活窗 RSS / 快讯，带源健康登记）与
news_engine.latest_news（本地 data/news.db 新闻库读取）。

实测不可达、故未接入：usda.gov/oce/commodity-markets/wasde（Akamai 403）、
quickstats.nass.usda.gov/api/views（404）。

失败语义（fail-closed）：网络 / 解析失败 → status="blocked" + reason，绝不估算或
编造标题 / 日期；空结果分两种——该时段确实无条目（status="ok" 且 items=[]，
reason 写明）与 抓不到（blocked）。惰性：import 不发起任何网络请求。
"""
import datetime
import csv
import gzip
import html
import io
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

log = logging.getLogger("agriculture_data")

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# 固定浏览器 UA（NASS 对无 UA 请求返回 000/403；MOA 反爬同样需要）
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
_HDRS = {
    "User-Agent": _UA,
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip",
}
_TIMEOUT = 12      # 单次请求超时上限（秒）
_RETRIES = 2       # 网络失败重试次数（含首试最多 3 次）

_CACHE_TTL = 180   # 模块级 TTL 缓存（秒），参考 tools_api._COMMODITY_TTL 写法
_cache = {}

# ---------------- 数据源 URL（实测可达） ----------------
NASS_RELEASES_URL = "https://www.nass.usda.gov/data-and-statistics/todays-releases"
NASS_NEWSROOM_URL = "https://www.nass.usda.gov/newsroom/2026"

MOA_HOST = "https://www.moa.gov.cn"
MOA_NEWS_LIST_URL = MOA_HOST + "/xw/zwdt/"                       # 要闻动态
# 政策类（政府信息公开）：部门 id 列表页（/govpublic/ 首页为导航索引，无文章条目）
MOA_POLICY_LISTS = (
    (MOA_HOST + "/govpublic/1/2/12/index.htm", "种植业管理司"),
    (MOA_HOST + "/govpublic/37/38/index.htm", "农业农村部令"),
    (MOA_HOST + "/govpublic/37/39/index.htm", "农业农村部公告"),
    (MOA_HOST + "/govpublic/37/40/index.htm", "农业农村部文件"),
)

# ---------------- USDA ESMIS 农业基本面（报告日历） ----------------
ESMIS_HOST = "https://esmis.nal.usda.gov"
# (报告路径, 中文类型)；对应 NASS 核心基本面报告
ESMIS_FUNDAMENTALS = (
    ("crop-production", "产量"),
    ("grain-stocks", "库存"),
    ("prospective-plantings", "播种意向"),
    ("acreage", "种植面积"),
)

# ---------------- 农业关键词（任务给定原文，逐项使用） ----------------
_AGRI_KEYWORDS = (
    "玉米", "小麦", "大豆", "豆粕", "豆油", "菜籽", "棉花", "白糖", "棕榈油",
    "生猪", "猪肉", "鸡蛋", "粮食", "种业", "农业", "种植", "播种", "产量",
    "库存", "出口", "进口",
    "corn", "wheat", "soybean", "soymeal", "soybean oil", "rapeseed", "cotton",
    "sugar", "palm oil", "pork", "livestock", "grain", "farming", "crop",
    "planting", "acreage", "inventory", "export", "import", "usda", "fao",
    "harvest", "drought",
)

# core_engine.fetch_news 按空白切词（多词会被拆开），故喂给它单词术语；
# 裸 "oil" 会误中 "oil tankers/WTI Oil" 等非农新闻，去掉——多词短语（soybean
# oil / palm oil）由其组分词 soybean / palm 兜底召回，最终统一过 _agri_hit 精筛。
_AGRI_FEED_TERMS = " ".join(
    sorted({k for k in _AGRI_KEYWORDS if k.isascii() and " " not in k and k != "oil"}))

_LOCAL_SCAN = 5000  # 本地新闻库扫描行数（约覆盖最近数日，保证农业召回）

# ---------------- HTML / 解析小工具 ----------------
_A_TAG = re.compile(
    r'<a\b[^>]*?\bhref\s*=\s*["\'](?P<href>[^"\']+)["\'][^>]*?>(?P<inner>.*?)</a\s*>',
    re.I | re.S)
_ATTR = re.compile(r'\b(?P<name>title|class)\s*=\s*["\'](?P<val>[^"\']*)["\']', re.I)
_TAGS = re.compile(r'<[^>]*>')
_MOA_URL_DATE = re.compile(r'/t(?P<ymd>\d{8})_\d+\.htm')


def _clean(s):
    return re.sub(r'\s+', ' ', _TAGS.sub(' ', s or '')).strip()


def _attr_of(match, name):
    """取首个 <a ...> 标签里的指定属性（已 unescape）。"""
    head = match.group(0).split(">", 1)[0]
    for n, v in _ATTR.findall(head):
        if n.lower() == name:
            return html.unescape(v).strip()
    return ""


def _valid_date(ymd):
    """'20261202' → '2026-12-02'；非法返回 ''。"""
    try:
        return datetime.datetime.strptime(ymd, "%Y%m%d").strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return ""


def _en_date(s):
    """'December 13, 2026' → '2026-12-13'；解析失败返回 ''。"""
    s = _clean(s)
    try:
        return datetime.datetime.strptime(s, "%B %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        pass
    m = re.search(r'(\d{4})\s*[-/]\s*(\d{1,2})\s*[-/]\s*(\d{1,2})', s)
    if m:
        return _valid_date("%s%02d%02d" % (m.group(1), int(m.group(2)), int(m.group(3))))
    return ""


def _utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch(url):
    """GET 单页（浏览器 UA + gzip 解压）。返回 (html, None) 或 (None, 错误串)。

    网络异常重试 _RETRIES 次；HTTP 错误（403/404 等）不重试（对端反爬/固定状态，
    重试无益）。
    """
    last = None
    for attempt in range(_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=_HDRS)
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                raw = resp.read()
                if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                charset = resp.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, "replace"), None
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            break
        except Exception as e:  # 网络层错误（超时/断连/DNS 等）
            last = repr(e)
            if attempt < _RETRIES:
                time.sleep(0.8)
    return None, last


def _fetch_raw(url):
    """GET 返回原始 bytes（二进制，如 ZIP 数据文件）。同 _fetch 的重试/超时策略。"""
    last = None
    for attempt in range(_RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=_HDRS)
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                return resp.read(), None
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            break
        except Exception as e:
            last = repr(e)
            if attempt < _RETRIES:
                time.sleep(0.8)
    return None, last


# ---------------- 模块级 TTL 缓存 ----------------
def _cached(key):
    ent = _cache.get(key)
    if ent and (time.time() - ent["ts"]) < _CACHE_TTL:
        return ent["data"]
    return None


def _store(key, data):
    _cache[key] = {"ts": time.time(), "data": data}
    return data


# ================= USDA NASS =================
_NASS_TODAY_DATE = re.compile(
    r'nass-release-schedule__date"[^>]*>(?P<d>.*?)</p>', re.S)
_NASS_UP_SEC = re.compile(r'class="nass-release-schedule__upcoming"', re.I)
_NASS_DAY = re.compile(
    r'class="nass-release-schedule__upcoming-date"[^>]*>\s*<time\s+datetime="'
    r'(?P<d>\d{4}-\d{2}-\d{2})"', re.I)
_NASS_ITEM = re.compile(
    r'<li\s+class="nass-release-schedule__upcoming-release"[^>]*>'
    r'(?P<inner>.*?)</li\s*>', re.I | re.S)


def _nass_today_items(today_block, date):
    """Today's Releases 段：报告链接（排除 'View release calendar' 按钮）。"""
    out = []
    for m in _A_TAG.finditer(today_block):
        cls = _attr_of(m, "class").lower()
        if "nass-release-schedule__calendar" in cls:
            continue
        title = _clean(_attr_of(m, "title") or m.group("inner"))
        if not title:
            continue
        url = urllib.parse.urljoin(NASS_RELEASES_URL, m.group("href"))
        out.append({"date": date, "title": title, "url": url, "kind": "today"})
    return out


def _nass_upcoming_items(up_block):
    """Upcoming Releases 段：按 __upcoming-day 分组，标题取报告名，URL 为空时留空。"""
    days = list(_NASS_DAY.finditer(up_block))
    if not days:
        return []
    items = []
    for i, dm in enumerate(days):
        date = dm.group("d")
        start = dm.end()
        end = days[i + 1].start() if i + 1 < len(days) else len(up_block)
        seg = up_block[start:end]
        for im in _NASS_ITEM.finditer(seg):
            inner = im.group("inner")
            am = _A_TAG.search(inner)
            title = _clean(_attr_of(am, "title") or inner) if am else _clean(inner)
            url = ""
            if am:
                url = urllib.parse.urljoin(NASS_RELEASES_URL, am.group("href"))
            items.append({"date": date, "title": title, "url": url, "kind": "upcoming"})
    return items


def _parse_nass(doc, include_upcoming):
    """返回 (items, why)。why 用于空结果时的 reason 说明。"""
    ti = doc.find('nass-release-schedule__today"')
    ui = doc.find('class="nass-release-schedule__upcoming"')
    if ti < 0 and ui < 0:
        return [], "页面未找到发布日程结构（nass-release-schedule）"
    items = []
    why = []
    if ti >= 0:
        today_block = doc[ti:ui if ui > ti else ti + 20000]
        dm = _NASS_TODAY_DATE.search(today_block)
        date = _en_date(dm.group("d")) if dm else ""
        if not date:
            why.append("Today's Releases 段日期解析失败")
        else:
            items.extend(_nass_today_items(today_block, date))
            if not items:
                why.append("Today's Releases 段无报告（页面标注 No reports scheduled）")
    if include_upcoming and ui >= 0:
        up_block = doc[ui:]
        items.extend(_nass_upcoming_items(up_block))
        if not any(i["kind"] == "upcoming" for i in items):
            why.append("Upcoming Releases 段无条目")
    elif not include_upcoming:
        pass
    # 去重（同日期同标题）
    seen, uniq = set(), []
    for it in items:
        k = (it["date"], it["title"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    return uniq, "；".join(why)


def nass_releases(limit: int = 20, include_upcoming: bool = True) -> dict:
    """NASS 今日 / 近期发布清单。见模块 docstring 与签名约定。"""
    limit = max(0, int(limit))
    key = ("nass_releases", limit, bool(include_upcoming))
    got = _cached(key)
    if got is not None:
        return got
    if limit == 0:
        return _store(key, {"status": "ok", "source": "USDA-NASS",
                            "as_of": _utc_now(), "items": []})

    doc, err = _fetch(NASS_RELEASES_URL)
    if err:
        return _store(key, {"status": "blocked", "source": "USDA-NASS",
                            "as_of": _utc_now(),
                            "reason": "抓取失败: %s" % err, "items": []})
    items, why = _parse_nass(doc, include_upcoming)
    if not items:
        # 解析失败（结构缺失）应 blocked；解析成功但确无条目 → ok + reason
        if not why or ("未找到发布日程结构" in why):
            return _store(key, {"status": "blocked", "source": "USDA-NASS",
                                "as_of": _utc_now(), "reason": why or "解析不到条目",
                                "items": []})
        return _store(key, {"status": "ok", "source": "USDA-NASS",
                            "as_of": _utc_now(), "items": [], "reason": why})
    return _store(key, {"status": "ok", "source": "USDA-NASS",
                        "as_of": _utc_now(), "items": items[:limit]})


# ================= USDA ESMIS 基本面报告日历 =================
def _parse_esmis(doc, path, type_cn):
    """解析 ESMIS 报告页行：<tr> 内 /publication/<path>/<YYYY-MM-DD>（详情 View）
    与 /sites/default/release-files/…/xxx.pdf|.txt|.zip（报告数据文件）。"""
    out = []
    pat = re.compile(r'href="/publication/%s/(\d{4}-\d{2}-\d{2})"' % re.escape(path))
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', doc, re.S | re.I):
        m = pat.search(row)
        if not m:
            continue
        d = _valid_date(m.group(1).replace("-", ""))
        if not d:
            continue
        pdf = re.search(r'href="(/sites/default/release-files/[^"]*?\.pdf)"', row, re.I)
        data = re.search(r'href="(/sites/default/release-files/[^"]*?\.(?:txt|zip))"', row, re.I)
        zdata = re.search(r'href="(/sites/default/release-files/[^"]*?\.zip)"', row, re.I)
        out.append({
            "date": d,
            "type": type_cn,
            "title": "%s 报告（%s）" % (type_cn, d),
            "url": ESMIS_HOST + "/publication/%s/%s" % (path, d),
            "pdf": ESMIS_HOST + pdf.group(1) if pdf else "",
            "data": ESMIS_HOST + data.group(1) if data else "",
            "zip": ESMIS_HOST + zdata.group(1) if zdata else "",
        })
    return out


def usda_fundamentals(limit: int = 12) -> dict:
    """USDA 农业基本面报告日历：产量 / 库存 / 播种意向 / 种植面积（ESMIS 数字库）。

    返回 {"status", "source", "as_of", "items":[{"date","type","title","url","pdf","data"}],
    "errors":[...]}。任一报告页失败 → 记录 errors 并跳过（部分失败降级），
    全部失败 → blocked（fail-closed，不伪造）。
    """
    limit = max(0, int(limit))
    key = ("usda_fundamentals", limit)
    got = _cached(key)
    if got is not None:
        return got
    if limit == 0:
        return _store(key, {"status": "ok", "source": "USDA-ESMIS",
                            "as_of": _utc_now(), "items": []})
    items, errors, per = [], [], max(1, limit // 2)
    for path, type_cn in ESMIS_FUNDAMENTALS:
        url = ESMIS_HOST + "/publication/" + path
        doc, err = _fetch(url)
        if err:
            errors.append("%s %s" % (path, err))
            continue
        parsed = _parse_esmis(doc, path, type_cn)
        if not parsed:
            errors.append("%s 无条目" % path)
        items.extend(parsed[:per])
    if not items:
        return _store(key, {"status": "blocked", "source": "USDA-ESMIS",
                            "as_of": _utc_now(), "items": [], "errors": errors,
                            "reason": "全部报告页抓取失败: %s" % "; ".join(errors)})
    items.sort(key=lambda x: x["date"], reverse=True)
    return _store(key, {"status": "ok", "source": "USDA-ESMIS",
                        "as_of": _utc_now(), "items": items[:limit], "errors": errors})


# ================= USDA Crop Production 数值解析（ZIP/CSV） =================
_MAIN_CROPS = ("Corn for grain", "Soybeans for beans", "Wheat, all", "Cotton, all")


def _norm_crop(name):
    """去掉 NASS 脚注（如 'Corn for grain 1/' → 'Corn for grain'）。"""
    return re.sub(r"\s+\d+/?$", "", name or "").strip()


def _num(x):
    try:
        return float(x)
    except (ValueError, TypeError):
        return None


def _parse_nass_csv(area_text, yp_text):
    """解析 NASS ZIP 内 t195（面积）与 t196（单产/产量）CSV。

    行格式：<tableid>,"t|h|u|d|c",<cell>...。t=标题 h=列头 u=单位 d=数据 c=空行。
    返回 ({crop: {planted_2025,planted_2026,harvested_2025,harvested_2026}},
          {crop: {unit,yield_2025,yield_2026,production_2025,production_2026}})。
    """
    area, yp = {}, {}
    for text, target in ((area_text, area), (yp_text, yp)):
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith(("195,", "196,")):
                continue
            parts = next(csv.reader([line]))
            if len(parts) < 5 or parts[1] != "d":
                continue
            crop = _norm_crop(parts[2])
            if not crop:
                continue
            g = lambda i: parts[i] if len(parts) > i else ""
            if target is area and line.startswith("195,"):
                target[crop] = {"planted_2025": _num(g(3)), "planted_2026": _num(g(4)),
                                "harvested_2025": _num(g(5)), "harvested_2026": _num(g(6))}
            elif target is yp and line.startswith("196,"):
                target[crop] = {"unit": (g(3) or "").strip(), "yield_2025": _num(g(4)),
                                "yield_2026": _num(g(5)), "production_2025": _num(g(6)),
                                "production_2026": _num(g(7))}
    return area, yp


def _find_crop_zip(fund):
    """从 USDA 基本面条目中找 Crop Production ZIP 链接。返回 (zip_url, report_date)。"""
    for it in (fund.get("items") or []):
        if it.get("type") != "产量":
            continue
        u = it.get("zip") or ""
        if not u and (it.get("data") or "").endswith(".zip"):
            u = it["data"]
        if u:
            return u, it.get("date") or ""
    return "", ""


def _extract_zip_text(raw):
    """解 ZIP，取 t195（面积）/ t196（单产）表文本。"""
    zf = zipfile.ZipFile(io.BytesIO(raw))
    area_text, yp_text = "", ""
    for n in sorted(zf.namelist()):
        if n.startswith("crop_p07_t195"):
            area_text = zf.read(n).decode("utf-8", "replace")
        elif n.startswith("crop_p08_t196"):
            yp_text = zf.read(n).decode("utf-8", "replace")
    return area_text, yp_text


def _build_crop_items(area, yp):
    """由 area/yp 解析结果构造主要作物条目（含 2025/2026 面积/单产/产量真值）。"""
    items = []
    for crop in _MAIN_CROPS:
        a, y = area.get(crop) or {}, yp.get(crop) or {}
        if not a and not y:
            continue
        items.append({"crop": crop, "area_planted_2025": a.get("planted_2025"),
                      "area_planted_2026": a.get("planted_2026"),
                      "area_harvested_2025": a.get("harvested_2025"),
                      "area_harvested_2026": a.get("harvested_2026"),
                      "area_unit": "1,000 acres",
                      "yield_2025": y.get("yield_2025"), "yield_2026": y.get("yield_2026"),
                      "yield_unit": y.get("unit") or "",
                      "production_2025": y.get("production_2025"),
                      "production_2026": y.get("production_2026")})
    return items


def usda_crop_facts() -> dict:
    """解析最新 USDA Crop Production 报告 ZIP：主要作物 US 面积/单产/产量真值。

    数据文件为结构化 CSV（非 PDF），t195=面积（千英亩）、t196=单产（蒲式耳/英亩等）
    与产量（千蒲式耳/千包）。fail-closed：ZIP 下载/解析失败 → blocked，不估算。
    """
    key = ("usda_crop_facts",)
    got = _cached(key)
    if got is not None:
        return got
    fund = usda_fundamentals(limit=20)
    zip_url, report_date = _find_crop_zip(fund)
    if not zip_url:
        return _store(key, {"status": "blocked", "source": "USDA-ESMIS", "as_of": _utc_now(),
                            "reason": "无 Crop Production ZIP 链接", "items": []})
    raw, err = _fetch_raw(zip_url)
    if err:
        return _store(key, {"status": "blocked", "source": "USDA-ESMIS", "as_of": _utc_now(),
                            "reason": "ZIP 下载失败: %s" % err, "items": []})
    try:
        area_text, yp_text = _extract_zip_text(raw)
        if not area_text or not yp_text:
            return _store(key, {"status": "blocked", "source": "USDA-ESMIS", "as_of": _utc_now(),
                                "reason": "ZIP 缺 t195/t196 表", "items": []})
        area, yp = _parse_nass_csv(area_text, yp_text)
    except Exception as e:
        return _store(key, {"status": "blocked", "source": "USDA-ESMIS", "as_of": _utc_now(),
                            "reason": "ZIP 解析失败: %s" % e, "items": []})
    items = _build_crop_items(area, yp)
    if not items:
        return _store(key, {"status": "blocked", "source": "USDA-ESMIS", "as_of": _utc_now(),
                            "reason": "未解析到作物数据", "items": []})
    return _store(key, {"status": "ok", "source": "USDA-ESMIS", "as_of": _utc_now(),
                        "report_date": report_date, "items": items})


# ================= 农业农村部 =================
def _moa_items(doc, base_url):
    """解析列表页：文章链接（含 tYYYYMMDD 日期），日期取自 URL。"""
    out = []
    for m in _A_TAG.finditer(doc):
        href = m.group("href")
        dm = _MOA_URL_DATE.search(href)
        if not dm:
            continue
        url = urllib.parse.urljoin(base_url, href)
        if not url.startswith(MOA_HOST):
            continue
        date = _valid_date(dm.group("ymd"))
        if not date:
            continue
        title = _clean(_attr_of(m, "title") or m.group("inner"))
        if not title:
            continue
        out.append({"date": date, "title": title, "url": url})
    return out


def moa_agri_news(limit: int = 20) -> dict:
    """农业农村部要闻 + 政策类条目。日期从 URL 的 tYYYYMMDD 解析。"""
    limit = max(0, int(limit))
    key = ("moa_agri_news", limit)
    got = _cached(key)
    if got is not None:
        return got
    if limit == 0:
        return _store(key, {"status": "ok", "source": "农业农村部",
                            "as_of": _utc_now(), "items": []})

    targets = [("news", MOA_NEWS_LIST_URL, MOA_NEWS_LIST_URL)]
    targets += [("policy", url, url) for url, _ in MOA_POLICY_LISTS]
    items, errors, sources = [], [], []

    for kind, url, base in targets:
        doc, err = _fetch(url)
        if err:
            errors.append("%s %s" % (url, err))
            continue
        parsed = _moa_items(doc, base)
        if parsed:
            sources.append(kind)
            items.extend(parsed)

    if not sources:
        return _store(key, {"status": "blocked", "source": "农业农村部",
                            "as_of": _utc_now(),
                            "reason": "所有列表页抓取/解析失败: %s" % "；".join(errors),
                            "items": []})

    # 去重（同 URL），按日期降序，无日期置底
    seen, uniq = set(), []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        uniq.append(it)
    uniq.sort(key=lambda x: x["date"], reverse=True)
    ok = {"status": "ok", "source": "农业农村部", "as_of": _utc_now(),
          "items": uniq[:limit]}
    if errors:
        ok["note"] = "部分列表页失败: %s" % "；".join(errors)
    return _store(key, ok)


# ================= 农业新闻（关键词过滤） =================
def _agri_hit(title):
    """农业关键词命中：英文词按边界（短语可含空格），中文按子串。"""
    s = (title or "").lower()
    for kw in _AGRI_KEYWORDS:
        k = kw.lower()
        if k.isascii():
            if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", s):
                return True
        elif k in s:
            return True
    return False


def _parse_ts(s):
    """尽力解析时间串为本地 naive 时刻；失败返回 None（时区串转本地去 tz）。"""
    s = (s or "").strip()
    if not s:
        return None
    fmts = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
            "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S GMT",
            "%Y-%m-%dT%H:%M:%S"]
    for f in fmts:
        try:
            dt = datetime.datetime.strptime(s, f)
            return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            continue
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


def _norm_ts(s):
    dt = _parse_ts(s)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else (s or "").strip()


def _ensure_paths():
    """惰性把 finance_macro/ 与 monitor/ 加入 sys.path（便于复用 repo 模块）。"""
    for p in (_ROOT, os.path.join(_ROOT, "finance_macro"),
              os.path.join(_ROOT, "body")):
        if p not in sys.path:
            sys.path.insert(0, p)


def _local_lib_items(cutoff):
    """本地 data/news.db 新闻库读取（news_engine.latest_news），返回候选行。"""
    _ensure_paths()
    from body.intel.news.engine import latest_news
    rows = latest_news(_LOCAL_SCAN)
    out = []
    for title, url, source, ts, _tone in rows:
        if not title:
            continue
        if cutoff is not None:
            dt = _parse_ts(ts)
            if dt is None or dt < cutoff:
                continue
        out.append({"title": title, "url": url or "", "source": source or "",
                    "ts": _norm_ts(ts)})
    return out


def _live_items():
    """活窗抓取（core_engine.fetch_news 已按 _AGRI_FEED_TERMS 预过滤）。"""
    _ensure_paths()
    import body.core.data_engine.core_engine as ce
    items = []
    for it in ce.fetch_news(keywords=_AGRI_FEED_TERMS, max_per_source=60):
        items.append({"title": it.get("title", ""), "url": it.get("url", ""),
                      "source": it.get("source", ""),
                      "ts": _norm_ts(it.get("published", ""))})
    return items


def agriculture_news(limit: int = 30, since_hours: int = 0) -> dict:
    """农业关键词新闻：本地新闻库（news.db）+ 活窗（core_engine.fetch_news）。

    keyword_hits = 关键词命中的候选总数（去重后、限流前）；items 为其前 limit 条。
    """
    limit = max(0, int(limit))
    since_hours = max(0, int(since_hours))
    key = ("agriculture_news", limit, since_hours)
    got = _cached(key)
    if got is not None:
        return got
    cutoff = None
    if since_hours:
        cutoff = datetime.datetime.now() - datetime.timedelta(hours=since_hours)

    cand, errors, sources = [], [], []
    try:
        cand.extend(_local_lib_items(cutoff))
        sources.append("local_news_db")
    except Exception as e:
        errors.append("本地新闻库: %s" % e)
    try:
        cand.extend(_live_items())
        sources.append("live_fetch")
    except Exception as e:
        errors.append("活窗抓取: %s" % e)

    if not sources:
        return _store(key, {"status": "blocked", "as_of": _utc_now(),
                            "reason": "新闻源不可用: %s" % "；".join(errors),
                            "keyword_hits": 0, "items": []})

    # 关键词精筛（活窗预过滤是单词召回，此处统一按完整词表精筛，剔除 "oil" 等误中）
    matched = [it for it in cand if _agri_hit(it.get("title", ""))]
    # 去重（归一化标题或 URL）
    seen, uniq = set(), []
    for it in matched:
        k = (it.get("url") or "") or re.sub(r"[^\w]", "", (it.get("title") or "").lower())
        if not k or k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    uniq.sort(key=lambda x: (x.get("ts") or ""), reverse=True)

    out = {"status": "ok", "as_of": _utc_now(), "keyword_hits": len(uniq),
           "sources": sources, "items": uniq[:limit]}
    if not uniq:
        out["reason"] = ("最近时段内无农业关键词命中"
                         + ("（since_hours=%d）" % since_hours if since_hours else ""))
    if errors:
        out["note"] = "部分源失败: %s" % "；".join(errors)
    return _store(key, out)
