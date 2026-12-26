"""对外 API v1（域分组）：供外界程序化调用。

复用 finance_macro.mcp_server 的 MCP 工具函数（全功能：行情/宏观/新闻/政策/
关系矩阵/周期/就业/美联储/模拟盘/经验图谱/vibe），不重复实现取数与判定逻辑。

路径按域分组：``/api/v1/{domain}/{tool}``（market/macro/news/policy/geo/tech/agri/
analysis）。域映射表 :data:`_PATH_MAP`（旧路径 → 新路径）；旧路径 301 重定向到新路径
（向后兼容）。未列入域映射表的工具（health/vibe/experience-graphs/sim-trade）保留
旧路径不重命名（2026-12-25 用户确认：减少破坏面）。

响应统一：成功 ``{data, meta:{as_of,count}}``；MCP 返回 ``status=blocked`` → 
``{error:{code,message}}``（fail-closed，不伪造）。

鉴权：Header ``X-API-Key`` 或 ``?key=``，必须匹配 api.yml ``[api].api_key``
（为空则回退环境变量 ``API_V1_KEY``；两者皆空 → 503 未启用，fail-closed）。
监听与开关见 api.yml ``[api]``（enabled/bind/port），由 api_server 实例化。

对外只暴露本模块（/api/v1/*）；内部 WebUI（/、/api/*）不在此。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import RedirectResponse

router = APIRouter(prefix="/api/v1")

# 域映射表：旧路径 → 新路径（域分组）。
# 2026-12-25：⑥ API 域分组。未列出的工具（health/vibe/experience-graphs/sim-trade）
# 保留旧路径不重命名（用户确认，减少破坏面）；edu/gaokao、edu/employment 暂未实现路由。
_PATH_MAP = {
    "stock": "market/stock",
    "gold": "market/gold",
    "fund": "market/fund",
    "fx": "market/fx",
    "fx-currencies": "market/fx/currencies",
    "commodities": "market/commodities",
    "macro-calendar": "macro/calendar",
    "credit-liquidity": "macro/credit-liquidity",
    "cme-fedwatch": "macro/fedwatch",
    "employment": "macro/employment",
    "macro-cycle": "macro/cycle",
    "news": "news",
    "policy-events": "policy",
    "ai-tech": "tech/ai-tech",
    "ai-models": "tech/ai-models",
    "agriculture": "agri",
    "relationship-matrix": "analysis/relationship-matrix",
    "monte-carlo": "analysis/monte-carlo",
}


def _root() -> str:
    """workspace 根：monitor/webapp/api_v1.py → 上三级（含 finance_macro/monitor）。"""
    # body/external/api_v1/api_v1.py -> workspace 根（上四级）
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _cfg_api_key() -> str:
    """对外 API Key：env API_V1_KEY 优先，其次 api.yml [api].api_key。"""
    want = os.environ.get("API_V1_KEY", "").strip()
    if want:
        return want
    try:
        import yaml
        with open(os.path.join(_root(), "api.yml"), encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
        return str((d.get("api") or {}).get("api_key") or "").strip()
    except Exception:
        return ""


def require_api_key(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    key: Optional[str] = Query(None),
) -> None:
    """鉴权依赖：X-API-Key 头或 ?key= 查询参数。"""
    want = _cfg_api_key()
    if not want:
        raise HTTPException(503, "对外 API 未启用：未配置 api_key")
    tok = (x_api_key or key or "").strip()
    if not tok or tok != want:
        raise HTTPException(401, "invalid api key")


_mcp_mod = None


def _mcp() -> Any:
    """延迟导入 finance_macro.mcp_server（模块级 import 成本高，且避免循环）。"""
    global _mcp_mod
    if _mcp_mod is None:
        root = _root()
        for p in (root, os.path.join(root, "body"), os.path.join(root, "body")):
            if p not in sys.path:
                sys.path.insert(0, p)
        import body.external.mcp.mcp_server as m
        _mcp_mod = m
    return _mcp_mod


def _resp(data: Any) -> dict:
    """统一响应包装：成功 {data, meta:{as_of,count}}；blocked → {error}。

    2026-12-25：⑥ 响应统一。MCP 工具返回 status=blocked（fail-closed）时转为
    {error:{code,message}}，不伪造成功；其余包装 {data, meta}，as_of/count 从原返回提取。
    """
    if isinstance(data, dict) and data.get("status") == "blocked":
        return {"error": {"code": "blocked", "message": str(data.get("reason", "blocked"))}}
    as_of = None
    count = None
    if isinstance(data, dict):
        as_of = data.get("as_of") or data.get("fetched_at")
        count = data.get("count")
    elif isinstance(data, list):
        count = len(data)
    return {"data": data, "meta": {"as_of": as_of, "count": count}}


# ---- 只读数据（GET，域分组 /api/v1/{domain}/{tool}，query 参数与 MCP 工具同名） ----

@router.get("/market/stock")
def api_stock(symbols: str = "", codes: str = "", hk: str = "",
              _: None = Depends(require_api_key)):
    """GET /api/v1/market/stock → 股票/ETF 实时行情（symbols=美股, codes=A股, hk=港股）。"""
    return _resp(_mcp().stock(symbols=symbols, codes=codes, hk=hk))


@router.get("/market/gold")
def api_gold(_: None = Depends(require_api_key)):
    """GET /api/v1/market/gold → 黄金现货价 + 国内黄金ETF 实时行情。"""
    return _resp(_mcp().gold())


@router.get("/market/fund")
def api_fund(codes: str = "", _: None = Depends(require_api_key)):
    """GET /api/v1/market/fund → 基金/ETF 行情（codes 逗号分隔）。"""
    return _resp(_mcp().fund(codes=codes))


@router.get("/market/fx")
def api_fx(base: str = "USD", quote: str = "CNY", days: int = 365,
           _: None = Depends(require_api_key)):
    """GET /api/v1/market/fx → 汇率（1 base = ? quote，days 回溯交易日数）。"""
    return _resp(_mcp().fx(base=base, quote=quote, days=days))


@router.get("/market/fx/currencies")
def api_fx_currencies(_: None = Depends(require_api_key)):
    """GET /api/v1/market/fx/currencies → 全量货币清单（usable/all/pairs）。"""
    return _resp(_mcp().fx_currencies())


@router.get("/market/commodities")
def api_commodities(symbols: str = "", days: int = 0,
                    _: None = Depends(require_api_key)):
    """GET /api/v1/market/commodities → 大宗商品行情（days>0 附近 N 日历史）。"""
    return _resp(_mcp().commodities(symbols=symbols, days=days))


@router.get("/macro/calendar")
def api_macro_calendar(days: int = 7, impact: str = "", limit: int = 60,
                       _: None = Depends(require_api_key)):
    """GET /api/v1/macro/calendar → 宏观数据日历（ForexFactory 本周）。"""
    return _resp(_mcp().macro_calendar(days=days, impact=impact, limit=limit))


@router.get("/macro/credit-liquidity")
def api_credit_liquidity(_: None = Depends(require_api_key)):
    """GET /api/v1/macro/credit-liquidity → 信用/流动性深度（HY OAS/SOFR/曲线利差）。"""
    return _resp(_mcp().credit_liquidity())


@router.get("/macro/fedwatch")
def api_cme_fedwatch(_: None = Depends(require_api_key)):
    """GET /api/v1/macro/fedwatch → CME FedWatch 下次会议加息概率真值。"""
    return _resp(_mcp().cme_fedwatch())


@router.get("/macro/employment")
def api_employment(country: str = "us", spark_points: int = 40,
                   _: None = Depends(require_api_key)):
    """GET /api/v1/macro/employment → 指定国家就业指标快照（11 国/地区）。"""
    return _resp(_mcp().employment(country=country, spark_points=spark_points))


@router.get("/macro/cycle")
def api_macro_cycle(economies: str = "us,eu,jp,cn", with_curves: bool = False,
                    render_chart: bool = False,
                    _: None = Depends(require_api_key)):
    """GET /api/v1/macro/cycle → 多周期共振相位（康波/基钦/朱格拉等）。"""
    return _resp(_mcp().macro_cycle(economies=economies, with_curves=with_curves,
                                    render_chart=render_chart))


@router.get("/news")
def api_news(keywords: str = "", max_per_source: int = 8, summarize: bool = False,
             _: None = Depends(require_api_key)):
    """GET /api/v1/news → 财经新闻标题（summarize=附客观总结）。"""
    return _resp(_mcp().news(keywords=keywords, max_per_source=max_per_source,
                             summarize=summarize))


@router.get("/policy")
def api_policy_events(keywords: str = "", hours: int = 24,
                      max_per_source: int = 12, analyze: bool = False,
                      _: None = Depends(require_api_key)):
    """GET /api/v1/policy → 宏观政策事件（国际+国内，analyze=附结构化解读）。"""
    return _resp(_mcp().policy_events(keywords=keywords, hours=hours,
                                      max_per_source=max_per_source, analyze=analyze))


@router.get("/geo")
def api_geo(keywords: str = "", hours: int = 24, max_per_source: int = 8,
            _: None = Depends(require_api_key)):
    """GET /api/v1/geo → 地缘/政策+新闻聚合端点（policy_events + news 合并）。

    2026-12-25：⑥ geo 聚合端点（用户确认）。政策事件与新闻同属地缘/消息面，
    合并返回便于一次拉取；各自仍可单查 /policy、/news。
    """
    policy = _mcp().policy_events(keywords=keywords, hours=hours,
                                  max_per_source=max_per_source)
    news = _mcp().news(keywords=keywords, max_per_source=max_per_source)
    return _resp({"policy": policy, "news": news})


@router.get("/tech/ai-tech")
def api_ai_tech(papers: int = 15, chip_papers: int = 8, chip_news: int = 8,
                repos: int = 10, _: None = Depends(require_api_key)):
    """GET /api/v1/tech/ai-tech → 科技前沿（arxiv/GitHub/芯片动态）。"""
    return _resp(_mcp().ai_tech(papers=papers, chip_papers=chip_papers,
                                chip_news=chip_news, repos=repos))


@router.get("/tech/ai-models")
def api_ai_models(refresh: bool = False, sort: str = "strong", limit: int = 0,
                  _: None = Depends(require_api_key)):
    """GET /api/v1/tech/ai-models → AI 前沿模型榜（OpenRouter/UGI/AA/LMArena）。

    limit>0 时每源 models 截断前 limit 条（分页，不再全量返回；cursor 依赖 MCP
    层支持，暂未实现，limit 分页已覆盖"不再全量"需求）。
    """
    data = _mcp().ai_models(refresh=refresh, sort=sort)
    if limit > 0 and isinstance(data, dict) and isinstance(data.get("sources"), list):
        for src in data["sources"]:
            if isinstance(src, dict) and isinstance(src.get("models"), list):
                src["models"] = src["models"][:limit]
        data["count"] = sum(
            len(s.get("models") or []) for s in data["sources"]
            if isinstance(s, dict)
        )
    return _resp(data)


@router.get("/agri")
def api_agriculture(limit: int = 10, since_hours: int = 48, symbols: str = "",
                    _: None = Depends(require_api_key)):
    """GET /api/v1/agri → 全球农业情报（行情/比价/NASS/政策/USDA）。"""
    return _resp(_mcp().agriculture(limit=limit, since_hours=since_hours, symbols=symbols))


@router.get("/analysis/relationship-matrix")
def api_relationship_matrix(hours: int = 24, watched: str = "",
                            _: None = Depends(require_api_key)):
    """GET /api/v1/analysis/relationship-matrix → 关系与传导矩阵（含规则 A/B/C）。"""
    return _resp(_mcp().relationship_matrix(hours=hours, watched=watched))


@router.get("/analysis/monte-carlo")
def api_monte_carlo(
    asset: str = "GC=F", days: int = 7, simulations: int = 10000,
    current_price: float = 0, prob: float = 0, drift_shift: float = 0,
    vol_multiplier: float = 1, render_chart: int = 0, use_fedwatch: int = 0,
    target_price: float = 0, drift_model: str = "gbm", mean_price: float = 0,
    reversion_speed: float = 0.1, reversion_band: float = 0,
    vol_method: str = "sample", window: int = 120, vol_model: str = "hist",
    jump: str = "", vol_style: str = "scale",
    _: None = Depends(require_api_key)):
    """GET /api/v1/analysis/monte-carlo → 概率推演（GBM/OU，未来价格区间 + 上涨概率）。"""
    return _resp(_mcp().monte_carlo(
        asset=asset, days=days, simulations=simulations,
        current_price=current_price, prob=prob, drift_shift=drift_shift,
        vol_multiplier=vol_multiplier, render_chart=render_chart,
        use_fedwatch=use_fedwatch, target_price=target_price,
        drift_model=drift_model, mean_price=mean_price,
        reversion_speed=reversion_speed, reversion_band=reversion_band,
        vol_method=vol_method, window=window, vol_model=vol_model,
        jump=jump, vol_style=vol_style))


# ---- 未列入域映射表的工具：保留旧路径不重命名（用户确认，减少破坏面） ----

@router.get("/health")
def api_health(_: None = Depends(require_api_key)):
    """GET /api/v1/health → 数据源健康快照（同 WebUI /sources）。"""
    return _resp(_mcp().health())


@router.get("/vibe-preview")
def api_vibe_preview(topic: str = "gold_rate", moments: str = "",
                     out_dir: str = "", _: None = Depends(require_api_key)):
    """GET /api/v1/vibe-preview → 数据短视频抽帧预览（不渲染全片）。"""
    return _resp(_mcp().vibe_preview(topic=topic, moments=moments, out_dir=out_dir))


@router.get("/vibe-status")
def api_vibe_status(task_id: str = "", _: None = Depends(require_api_key)):
    """GET /api/v1/vibe-status → 查询 vibe 渲染任务状态（留空列出全部）。"""
    return _resp(_mcp().vibe_status(task_id=task_id))


@router.get("/experience-graphs/search")
def api_experience_graphs_search(keyword: str = "", limit: int = 10,
                                 _: None = Depends(require_api_key)):
    """GET /api/v1/experience-graphs/search → 按关键词检索经验微图。"""
    return _resp(_mcp().mcp_get_relevant_graphs(keyword=keyword, limit=limit))


# ---- 动作（POST，body 与 MCP 工具参数同名；保留旧路径不重命名） ----

@router.post("/sim-trade")
def api_sim_trade(body: dict, _: None = Depends(require_api_key)):
    """POST /api/v1/sim-trade → 模拟盘动作（body 与 MCP sim_trade 参数同名）。"""
    return _resp(_mcp().sim_trade(**body))


@router.post("/vibe-render")
def api_vibe_render(body: dict, _: None = Depends(require_api_key)):
    """POST /api/v1/vibe-render → 提交数据短视频渲染任务（返回 task_id）。"""
    return _resp(_mcp().vibe_render(**body))


@router.post("/experience-graphs")
def api_experience_graphs_save(body: dict, _: None = Depends(require_api_key)):
    """POST /api/v1/experience-graphs → 保存经验微图（复盘因果链图谱）。"""
    return _resp(_mcp().mcp_save_experience_graph(**body))


# ---- 旧路径 301 重定向到新路径（向后兼容；仅域映射表内的 18 个 GET） ----

def _make_redirect(old_path: str, new_path: str):
    """构造旧路径 301 重定向 handler（保留鉴权，向后兼容）。"""
    def _redirect(_: None = Depends(require_api_key)):
        # 301 永久重定向：旧客户端访问旧 alias 自动到新路径，不破坏调用。
        return RedirectResponse(url=f"/api/v1/{new_path}", status_code=301)
    _redirect.__name__ = f"api_redirect_{old_path.replace('-', '_')}"
    return _redirect


# 循环注册旧路径 301（DRY：避免重复 handler）。
# 路径未变（如 news→news，旧路径即新路径）跳过——自己重定向自己无意义，
# 且会与同路径新路由冲突（FastAPI 重复注册）。
for _old, _new in _PATH_MAP.items():
    if _new == _old:
        continue
    router.add_api_route(
        f"/{_old}", _make_redirect(_old, _new), methods=["GET"],
        name=f"redirect_{_old.replace('-', '_')}",
        description=f"301 → /api/v1/{_new}（向后兼容）",
    )
