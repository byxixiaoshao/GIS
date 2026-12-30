"""ai域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_ai_tech, fetch_ai_models, fetch_tech_frontier。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def fetch_ai_tech(limit=10):
    """AI/科技叙事（确定性客观抓取，非 LLM）：科技产业行情（NVDA/MSFT/AAPL/SOXX/BOTZ）
    + 科技新闻（Hacker News 入库）。复用 monitor/tools_api；单部分失败降级 null 不伪造。
    """
    _ta = _load_tools_api()
    if _ta is None:
        return {"status": "blocked", "reason": "tools_api 加载失败"}
    try:
        sector = _ta.get_tech_sector_data()
    except Exception as e:
        sector = None
        log.warning("科技行情失败: %s", e)
    try:
        news = _ta.get_tech_news(limit=limit)
    except Exception as e:
        news = None
        log.warning("科技新闻失败: %s", e)
    if sector is None and news is None:
        return {"status": "blocked", "reason": "科技数据全取不到（fail-closed）"}
    return {"status": "ok", "sector": sector, "news": news,
            "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}



def _or_source():
    """OpenRouter 榜（每日同步，最新）：返回源 dict，不可达返回 None。"""
    rows = ce._fetch_openrouter_benchmarks()
    if not rows:
        return None
    return {"id": "openrouter", "name": "OpenRouter",
            "as_of": datetime.datetime.now().strftime("%Y-%m-%d"),
            "count": len(rows), "models": rows}


def _ugi_source():
    """HF 源 UGI-Leaderboard（直连优先，镜像回退，当日测试）：返回源 dict，不可达返回 None。"""
    rows = ce._fetch_ugi()
    if not rows:
        return None
    tests = [x["test"] for x in rows if x.get("test")]
    return {"id": "hf_ugi", "name": "HF UGI",
            "as_of": max(tests, key=_date_key) if tests else "",
            "count": len(rows), "models": rows}


def _aa_source():
    """Artificial Analysis（官方 Data API 快照，镜像可达）：返回源 dict，不可达返回 None。"""
    rows = ce._fetch_aa()
    if not rows:
        return None
    return {"id": "aa", "name": "Artificial Analysis",
            "as_of": datetime.datetime.now().strftime("%Y-%m-%d"),
            "count": len(rows), "models": rows}


def _la_source():
    """LMArena Elo（openlm.ai 聚合快照，镜像可达）：返回源 dict，不可达返回 None。"""
    rows = ce._fetch_lmarena()
    if not rows:
        return None
    return {"id": "lmarena", "name": "LMArena",
            "as_of": rows[0]["date"] if rows else "",
            "count": len(rows), "models": rows}


def _ls_source():
    """LLM-Stats（无公开榜单 API，降级保留）：返回源 dict，不可达返回 None。"""
    rows = ce._fetch_llm_stats()
    if not rows:
        return None
    models = rows.get("models") or rows.get("data") or rows.get("items") or []
    return {"id": "llm_stats", "name": "LLM-Stats",
            "as_of": datetime.datetime.now().strftime("%Y-%m-%d"),
            "count": len(models), "models": models}


def fetch_ai_models(refresh=False, sort="strong"):
    """AI 前沿模型榜（只取更新的数据源，确定性非 LLM）。

    OpenRouter（LMArena 设计竞技场 Elo + Artificial Analysis 智能指数，每日同步）
    + HF 源 UGI-Leaderboard（通用智能指数，测试日期到当日；huggingface.co 直连优先，
    不可达回退 hf-mirror.com）。sort：strong（最强，按分数）/ latest（最新，按日期）。
    不限制数量（全量）；单源失败降级（其余仍返回）；全部失败 → blocked（fail-closed）。
    """
    now = time.time()
    if not refresh and _AI_MODELS_CACHE["data"] is not None and (now - _AI_MODELS_CACHE["ts"]) < 21600:
        return _apply_sort(_AI_MODELS_CACHE["data"], sort)
    # 重启兜底：内存缓存空 → 先读 DB 快照（立即可用，不 blocked），后台增量刷新
    if not refresh:
        snap = ce._load_snapshot("ai_models", _SNAP_TTL)
        if snap and snap["value"]:
            _AI_MODELS_CACHE.update({"ts": snap["ts"], "data": snap["value"]})
            _bg_once("ai_models", lambda: fetch_ai_models(refresh=True))
            return _apply_sort(snap["value"], sort)
    sources = []
    degraded = []
    # 各源独立抓取（单源失败降级，其余仍返回）：逐源函数 *_source 承担 try/except 语义
    for _src_fn, _name in ((_or_source, "OpenRouter"),
                           (_ugi_source, "HF UGI"),
                           (_aa_source, "Artificial Analysis"),
                           (_la_source, "LMArena"),
                           (_ls_source, "LLM-Stats")):
        _src = _src_fn()
        if _src:
            sources.append(_src)
        else:
            degraded.append(_name)

    if not sources:
        return {"status": "blocked", "reason": "评测源全部不可达：" + "、".join(degraded)}
    out = {"status": "ok", "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "sources": sources, "count": sum(s["count"] for s in sources),
           "degraded": degraded, "latest": ce._fetch_model_news()}
    _AI_MODELS_CACHE.update({"ts": now, "data": out})
    _save_snapshot("ai_models", out)  # 落库快照（重启后 DB 加载兜底）
    return _apply_sort(out, sort)

_ARXIV_Q = "cat:cs.AI OR cat:cs.LG OR cat:cs.CL OR cat:cs.CV"
_ARXIV_CHIP_Q = "cat:cs.AR OR cat:eess.SY"
_ITHOME_RSS = "https://www.ithome.com/rss/"
_CHIP_KW = r"芯片|半导体|制程|EUV|光刻|晶圆|晶片|NVIDIA|英伟达|AMD|台积电|TSMC|处理器|算力|GPU|HBM|封装|晶圆厂"



def _github_repos(repos):
    """GitHub 热门 AI 仓库（topic:ai + 近 30 天创建，按 stars 降序）。

    返回 (repos_items, error)；error 为 None 表示成功（含空列表），否则为错误描述。
    """
    try:
        since = (datetime.datetime.utcnow() - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
        gurl = ("https://api.github.com/search/repositories?q=topic:ai+created:>%s"
                "&sort=stars&order=desc&per_page=%d" % (since, repos))
        r = ce.creq.get(gurl, timeout=20, impersonate="chrome",
                     headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 200:
            items = []
            for it in (r.json().get("items") or [])[:repos]:
                items.append({"repo": it.get("full_name", ""),
                    "url": it.get("html_url", ""),
                    "desc": (it.get("description") or "")[:160],
                    "stars": it.get("stargazers_count", ""),
                    "lang": it.get("language") or ""})
            return items, None
        return [], "github HTTP %s" % r.status_code
    except Exception as e:
        return [], "github: %s" % str(e)[:80]


def fetch_tech_frontier(refresh=False, papers=15, repos=10, chip_papers=8, chip_news=8):
    """科技前沿（确定性非 LLM）：arxiv 论文（AI + 芯片硬件分组）+ GitHub 热门仓库 + 芯片动态。

    papers/repos/chip_papers/chip_news 控制条数（上限 30/20/15/15）；任一子项失败降级
    （其余子项仍返回）；全失败 → blocked（fail-closed）。1h 缓存。
    """
    import re as _re
    now = time.time()
    if not refresh and _TECH_CACHE["data"] is not None and (now - _TECH_CACHE["ts"]) < _TECH_CACHE.get("ttl", 3600):
        return _TECH_CACHE["data"]
    # 重启兜底：内存缓存空 → 先读 DB 快照（立即可用，不 blocked），后台增量刷新
    if not refresh:
        snap = ce._load_snapshot("tech_frontier", _SNAP_TTL)
        if snap and snap["value"]:
            _TECH_CACHE.update({"ts": snap["ts"], "data": snap["value"]})
            _bg_once("tech_frontier",
                     lambda: fetch_tech_frontier(refresh=True, papers=papers,
                                                 repos=repos, chip_papers=chip_papers,
                                                 chip_news=chip_news))
            return snap["value"]
    papers = max(1, min(papers, 30))
    repos = max(1, min(repos, 20))
    chip_papers = max(1, min(chip_papers, 15))
    chip_news = max(1, min(chip_news, 15))
    out = {"status": "ok", "source": "arxiv + GitHub + IT之家",
           "as_of": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "papers_ai": [], "papers_chip": [], "repos": [], "chip_news": []}
    errors = []
    pa = ce._arxiv_papers(_ARXIV_Q, papers)
    if pa:
        out["papers_ai"] = pa
    else:
        errors.append("arxiv AI")
    pc = ce._arxiv_papers(_ARXIV_CHIP_Q, chip_papers)
    if pc:
        out["papers_chip"] = pc
    else:
        errors.append("arxiv 芯片")
    out["repos"], _gh_err = _github_repos(repos)
    if _gh_err is not None:
        errors.append(_gh_err)
    cn = ce._fetch_chip_news(chip_news)
    if cn:
        out["chip_news"] = cn
    else:
        errors.append("芯片动态")
    if not (out["papers_ai"] or out["papers_chip"] or out["repos"] or out["chip_news"]):
        return {"status": "blocked", "reason": "科技前沿数据不可达（%s）" % "; ".join(errors[:2])}
    if errors:
        out["degraded"] = "; ".join(errors[:2])
    _TECH_CACHE.update({"ts": now, "data": out, "ttl": 300 if errors else 3600})
    _save_snapshot("tech_frontier", out)  # 落库快照（重启后 DB 加载兜底）
    return out



