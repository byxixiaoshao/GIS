#!/usr/bin/env python3
# ai_models.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
import datetime
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
import feedparser
from curl_cffi import requests as creq
log = logging.getLogger("core_engine")
from .config import _apiconfig, _cfg_get


def _fred_csv_tail(sid, n=1300):
    """FRED 免 key CSV 最近 n 行 [(date, value)]；限流 600ms 间隔 + 重试。失败返回 []。"""
    url = str(_apiconfig().get("macro", "fred_csv",
                               "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}")).format(sid=sid)
    for _attempt in range(2):
        try:
            r = creq.get(url, timeout=15, impersonate="chrome")
            vals = []
            for row in r.text.strip().split("\n")[1:]:
                parts = row.split(",")
                if len(parts) >= 2 and parts[1] not in ("", "."):
                    try:
                        vals.append((parts[0], float(parts[1])))
                    except ValueError:
                        pass
            if vals:
                return vals[-n:]  # CSV 旧→新，取尾部最近 n 行
        except Exception:
            pass
        time.sleep(0.7)
    return []

_AI_MODELS_CACHE = {"ts": 0.0, "data": None}

_TECH_CACHE = {"ts": 0.0, "data": None}

_OPENAI_RSS = str(_cfg_get("tech", "openai_rss", "https://openai.com/news/rss.xml"))

_MODEL_NEWS_CACHE = {"ts": 0.0, "data": None}

def _fetch_model_news(refresh=False):
    """官方最新模型/产品发布动态（OpenAI News RSS，确定性非 LLM）。

    抓取 OpenAI 官方 News 的近期条目（GPT/Introducing/模型发布相关），12h 缓存；
    失败 → 空列表（调用方降级，不编造）。
    """
    import re as _re
    now = time.time()
    if not refresh and _MODEL_NEWS_CACHE["data"] is not None and (now - _MODEL_NEWS_CACHE["ts"]) < 43200:
        return _MODEL_NEWS_CACHE["data"]
    items = []
    try:
        r = creq.get(_OPENAI_RSS, timeout=20, impersonate="chrome")
        if r.status_code == 200:
            x = r.text
            for it in _re.findall(r'<item>(.*?)</item>', x, _re.S)[:25]:
                t = _re.search(r'<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', it, _re.S)
                d = _re.search(r'<pubDate>(.*?)</pubDate>', it, _re.S)
                lnk = _re.search(r'<link>(.*?)</link>', it, _re.S)
                ti = (t.group(1).strip() if t else "")
                if ti and _re.search(r'GPT|Introducing|model|Model|发布', ti):
                    items.append({"title": ti, "date": (d.group(1)[:16] if d else ""),
                                  "url": (lnk.group(1).strip() if lnk else "")})
    except Exception:
        pass
    _MODEL_NEWS_CACHE.update({"ts": now, "data": items})
    return items[:12]

_OPENROUTER_MODELS = str(_cfg_get("tech", "openrouter_models", "https://openrouter.ai/api/v1/models"))

_AA_SNAPSHOT_URL = str(_cfg_get("tech", "aa_snapshot_url", "https://raw.githubusercontent.com/garo-pro/aa-leaderboards/main/internal/llms.json"))

_LMARENA_LEDGER_URL = str(_cfg_get("tech", "lmarena_ledger_url", "https://ridgebench.com/api/ledger.csv"))

_LLM_STATS_URLS = list(_cfg_get("tech", "llm_stats_urls", [
    "https://llm-stats.com/api/leaderboard",
    "https://api.llm-stats.com/api/v1/leaderboard",
]) or [])

_UGI_URLS = list(_cfg_get("tech", "ugi_urls", [
    "https://huggingface.co/spaces/DontPlanToEnd/UGI-Leaderboard/resolve/main/ugi-leaderboard-data.csv",
    "https://hf-mirror.com/spaces/DontPlanToEnd/UGI-Leaderboard/resolve/main/ugi-leaderboard-data.csv",
]) or [])

def _fetch_openrouter_benchmarks():
    """OpenRouter 模型目录内嵌的最新评测（LMArena 设计竞技场 elo + Artificial Analysis 指数）。

    /api/v1/models 返回 466 模型，275 含 benchmarks（OpenRouter 每日同步，最新）；
    失败 → None（调用方降级）。
    """
    try:
        r = creq.get(_OPENROUTER_MODELS, timeout=25, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    seen = {}
    for m in (d.get("data") or []):
        mid = m.get("id") or ""
        base = mid.split(":")[0]  # 去 batch/nitro 等变体
        if base in seen:
            continue
        b = m.get("benchmarks") or {}
        aa = b.get("artificial_analysis") or {}
        da = b.get("design_arena") or []
        elo = win_rate = rank = cat = ""
        if da:
            best = max(da, key=lambda x: x.get("elo") or 0)
            elo = best.get("elo")
            win_rate = best.get("win_rate")
            rank = best.get("rank")
            cat = (best.get("arena") or "") + "·" + (best.get("category") or "")
        ai = aa.get("intelligence_index")
        if ai is None and not da:
            continue  # 无任何评测分
        name = m.get("name") or mid
        disp = name.split(": ", 1)[-1] if ": " in name else name
        c = m.get("created")
        created = datetime.datetime.utcfromtimestamp(c).strftime("%Y-%m-%d") if isinstance(c, int) else ""
        seen[base] = {"model": disp, "org": mid.split("/")[0],
                      "elo": elo, "win_rate": win_rate, "rank": rank,
                      "category": cat, "ai_index": ai,
                      "created": created}
    rows = [v for v in seen.values() if v["ai_index"] is not None or v["elo"] != ""]
    rows.sort(key=lambda x: (x["ai_index"] is not None, x["ai_index"] or 0,
                             x["elo"] or 0), reverse=True)
    return rows

def _fetch_ugi():
    """HF 镜像 UGI-Leaderboard（通用智能指数，确定性非 LLM）。

    1420 行，Test Date 更新到当日；UGI 总分/写作/自然智能/参数/发布日期。
    按测试日期倒序 + UGI 降序，同模型多 template 去重，取前 40；失败 → None。
    """
    txt = _ugi_fetch_text()
    if txt is None:
        return None
    out = _ugi_parse_rows(txt)
    if out is None:
        return None
    return _ugi_dedup(out)

def _ugi_fetch_text():
    """抓取 UGI-Leaderboard CSV 文本（首个可达镜像）；失败/无 200 → None。"""
    txt = None
    for u in _UGI_URLS:
        try:
            r = creq.get(u, timeout=40, impersonate="chrome")
            if r.status_code == 200:
                txt = r.text.lstrip(chr(0xfeff))
                break
        except Exception:
            continue
    return txt

def _ugi_parse_rows(txt):
    """解析 UGI CSV 文本 → 条目列表；格式无效/为空 → None。"""
    import csv as _csv
    import io as _io
    try:
        rows = list(_csv.reader(_io.StringIO(txt)))
    except Exception:
        return None
    if not rows or len(rows[0]) < 25:
        return None
    out = []
    for row in rows[1:]:
        if len(row) < 25:
            continue
        entry = _ugi_row_to_entry(row)
        if entry is not None:
            out.append(entry)
    if not out:
        return None
    return out

def _ugi_row_to_entry(row):
    """单行 → 条目 dict；UGI 缺失或模型名为空 → None。"""
    def f(i):
        try:
            return float(row[i])
        except Exception:
            return None

    ugi = f(12)
    if ugi is None:
        return None
    model = (row[0] or "").strip()
    if not model:
        return None
    return {"model": model,
            "org": model.split("/")[0] if "/" in model else "",
            "release": row[2].strip(), "test": row[3].strip(),
            "params": f(6), "ugi": ugi,
            "writing": f(11), "natint": f(20),
            "thinking": row[48].strip() if len(row) > 48 else "",
            "url": row[1].strip()}

def _ugi_dedup(out):
    """按测试日期倒序 + UGI 降序排序，同基础模型 reasoning 模板去重。"""
    import datetime as _dt

    def _k(x):
        try:
            d = _dt.datetime.strptime(x["test"], "%m/%d/%Y").toordinal()
        except Exception:
            d = 0
        return (d, x["ugi"] or 0)

    out.sort(key=_k, reverse=True)
    import re as _re
    seen = set()
    uniq = []
    for x in out:
        # 同一基础模型有多个 reasoning 模板变体，只留最新测试的一条
        base = _re.sub(r"\s*\(reasoning=.*?\)$", "", x["model"])
        if base in seen:
            continue
        seen.add(base)
        uniq.append(x)
    return uniq

def _fetch_aa():
    """Artificial Analysis LLM 榜单（官方 Data API free tier 的每日快照）。

    garo-pro/aa-leaderboards 每日用官方 AA Data API 抓取并落到 raw.githubusercontent.com
    （artificialanalysis.ai 直连在本容器不可达，走公开快照）。800 模型，仅保留含
    Intelligence Index 分值的（187），按指数降序。失败 → None（调用方降级）。
    """
    try:
        r = creq.get(_AA_SNAPSHOT_URL, timeout=60, impersonate="chrome")
        if r.status_code != 200:
            return None
        d = r.json()
    except Exception:
        return None
    models = d.get("models") or []
    out = []
    for m in models:
        ev = m.get("evaluations") or {}
        v = ev.get("artificial_analysis_intelligence_index")
        if v is None:
            continue
        out.append({"model": m.get("name") or "",
                    "org": (m.get("creator") or {}).get("name") or "",
                    "ai_index": v, "date": m.get("release_date") or ""})
    if not out:
        return None
    out.sort(key=lambda x: x["ai_index"] or 0, reverse=True)
    return out

def _fetch_lmarena():
    """LMArena（Chatbot Arena）Elo 榜（openlm.ai 聚合快照 CSV）。

    ridgebench.com/api/ledger.csv：rank/name/lab + AA 指数 + Arena Elo（LM Arena 源
    openlm.ai/chatbot-arena，每日更新）。lmarena.ai 直连在本容器不可达，走公开快照。
    只取有 Arena Elo 的行，按 Elo 降序。失败 → None（调用方降级）。
    """
    import csv as _csv
    import io as _io
    import re as _re
    try:
        r = creq.get(_LMARENA_LEDGER_URL, timeout=40, impersonate="chrome")
        if r.status_code != 200:
            return None
        text = r.text
    except Exception:
        return None
    m = _re.search(r"last_updated=(\S+)", text)
    as_of = (m.group(1)[:10] if m else "")
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    try:
        rows = list(_csv.DictReader(_io.StringIO("\n".join(lines))))
    except Exception:
        return None
    out = []
    for row in rows:
        elo = row.get("arena") or ""
        if not elo:
            continue
        try:
            elo_v = float(elo)
        except Exception:
            continue
        out.append({"model": row.get("name") or "", "org": row.get("lab") or "",
                     "elo": int(elo_v), "rank": row.get("rank") or "", "date": as_of})
    if not out:
        return None
    out.sort(key=lambda x: x["elo"] or 0, reverse=True)
    return out

def _fetch_llm_stats():
    """LLM-Stats 榜单。api.llm-stats.com / llm-stats.com 无公开榜单 API
    （Cloudflare Turnstile 人机验证），尝试后返回 None（调用方降级保留）。"""
    for u in _LLM_STATS_URLS:
        try:
            r = creq.get(u, timeout=15, impersonate="chrome")
            if r.status_code == 200:
                # 仅当确实返回可解析的榜单 JSON 才算可用，否则继续视为不可达
                d = r.json()
                if isinstance(d, dict) and (d.get("models") or d.get("data") or d.get("items")):
                    return d
        except Exception:
            continue
    return None

def _date_key(s):
    """日期字符串转可比较整数：M/D/YYYY 或 YYYY-MM-DD → YYYYMMDD。"""
    s = (s or "").strip()
    if "/" in s:
        p = s.split("/")
        if len(p) == 3:
            try:
                return int(p[2]) * 10000 + int(p[0]) * 100 + int(p[1])
            except Exception:
                return 0
    try:
        return int(s.replace("-", "")) if s else 0
    except Exception:
        return 0

def _sort_models(src_id, models, sort):
    """按最强（分数）或最新（日期）排序。"""

    def strong(m):
        if src_id == "hf_ugi":
            return m.get("ugi") or 0
        # 有 AA 智能指数的优先，其次按 Elo（量纲不同，不能直接混比）
        if m.get("ai_index") is not None:
            return (1, m["ai_index"])
        return (0, m.get("elo") or 0)

    if sort == "latest":
        return sorted(models, key=lambda m: (_date_key(
            m.get("test") if src_id == "hf_ugi" else (m.get("created") or m.get("date"))), strong(m)), reverse=True)
    return sorted(models, key=strong, reverse=True)

def _apply_sort(out, sort):
    """对已抓取结果按 sort 排序（不改缓存原始数据）。"""
    if sort not in ("strong", "latest"):
        sort = "strong"
    out2 = dict(out)
    out2["sources"] = [dict(s, models=_sort_models(s["id"], s["models"], sort)) for s in out["sources"]]
    return out2

def fetch_ai_models(refresh=False, sort="strong"):
    """fetch_ai_models（实现迁 monitor/domains/ai/collect.py，功能域拆分）。"""
    from body.intel.ai.collect import fetch_ai_models as _f
    return _f(refresh=refresh, sort=sort)

def _arxiv_papers(query, n):
    """arxiv 最新论文（按 query），失败 → []。"""
    import urllib.parse as _up
    import xml.etree.ElementTree as ET
    try:
        url = str(_cfg_get("tech", "arxiv_url",
                          "https://export.arxiv.org/api/query?search_query=%s&start=0&max_results=%d&sortBy=submittedDate&sortOrder=descending")) % (_up.quote(query), n)
        r = creq.get(url, timeout=20, impersonate="chrome")
        if r.status_code != 200:
            return []
        root = ET.fromstring(r.text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        out = []
        for e in root.findall("a:entry", ns):
            eid = (e.findtext("a:id", "", ns) or "").rsplit("/abs/", 1)[-1]
            auths = [x.findtext("a:name", "", ns) or "" for x in e.findall("a:author", ns)]
            out.append({"title": (e.findtext("a:title", "", ns) or "").strip().replace("\n", " "),
                        "id": eid, "url": e.findtext("a:id", "", ns) or "",
                        "authors": auths[:4],
                        "published": (e.findtext("a:published", "", ns) or "")[:10],
                        "summary": (e.findtext("a:summary", "", ns) or "").strip()[:400]})
        return out
    except Exception:
        return []

def _fetch_chip_news(limit=8):
    """芯片/半导体动态（IT之家 RSS，关键词过滤），失败 → []。"""
    import re as _re
    # SRC-2：与 domains.ai.collect（_ITHOME_RSS line 118 / _CHIP_KW line 119）同步；
    # core_engine 原引用未定义的 _ITHOME_RSS/_CHIP_KW → NameError → chip_news=[]（降级"芯片动态"）。
    # 函数内定义避免循环 import（collect.py import core_engine）。
    _ITHOME_RSS = str(_cfg_get("tech", "ithome_rss", "https://www.ithome.com/rss/"))
    _CHIP_KW = r"芯片|半导体|制程|EUV|光刻|晶圆|晶片|NVIDIA|英伟达|AMD|台积电|TSMC|处理器|算力|GPU|HBM|封装|晶圆厂"
    items = []
    try:
        # SRC-2：网络瞬时超时/抖动容忍（重试 2 次 + 退避），避免 chip_news 偶发空降级。
        _resp = None
        for _a in range(3):
            try:
                _resp = creq.get(_ITHOME_RSS, timeout=25, impersonate="chrome")
                if _resp.status_code == 200:
                    break
            except Exception:
                if _a < 2:
                    import time as _t
                    _t.sleep(0.8)
        if _resp is not None and _resp.status_code == 200:
            for it in _re.findall(r'<item>(.*?)</item>', _resp.text, _re.S)[:80]:
                t = _re.search(r'<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', it, _re.S)
                d = _re.search(r'<pubDate>(.*?)</pubDate>', it, _re.S)
                lnk = _re.search(r'<link>(.*?)</link>', it, _re.S)
                ti = (t.group(1).strip() if t else "")
                if ti and _re.search(_CHIP_KW, ti):
                    items.append({"title": ti, "date": (d.group(1)[:16] if d else ""),
                                  "url": (lnk.group(1).strip() if lnk else "")})
    except Exception:
        pass
    return items[:limit]

def fetch_tech_frontier(refresh=False, papers=15, repos=10, chip_papers=8, chip_news=8):
    """fetch_tech_frontier（实现迁 monitor/domains/ai/collect.py，功能域拆分）。"""
    from body.intel.ai.collect import fetch_tech_frontier as _f
    return _f(refresh=refresh, papers=papers, repos=repos, chip_papers=chip_papers, chip_news=chip_news)
