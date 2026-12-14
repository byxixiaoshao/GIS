"""对外 API v1：供外界程序化调用。

复用 finance_macro.mcp_server 的 MCP 工具函数（全功能：行情/宏观/新闻/政策/
关系矩阵/周期/就业/美联储/模拟盘/经验图谱/vibe），不重复实现取数与判定逻辑。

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

router = APIRouter(prefix="/api/v1")


def _root() -> str:
    # monitor/webapp/api_v1.py -> workspace 根（上三级）
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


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
        for p in (root, os.path.join(root, "finance_macro"), os.path.join(root, "monitor")):
            if p not in sys.path:
                sys.path.insert(0, p)
        import finance_macro.mcp_server as m
        _mcp_mod = m
    return _mcp_mod


# ---- 只读数据（GET，query 参数与 MCP 工具同名） ----

@router.get("/health")
def api_health(_: None = Depends(require_api_key)):
    return _mcp().health()


@router.get("/stock")
def api_stock(symbols: str = "", codes: str = "", hk: str = "",
              _: None = Depends(require_api_key)):
    return _mcp().stock(symbols=symbols, codes=codes, hk=hk)


@router.get("/gold")
def api_gold(_: None = Depends(require_api_key)):
    return _mcp().gold()


@router.get("/fund")
def api_fund(codes: str = "", _: None = Depends(require_api_key)):
    return _mcp().fund(codes=codes)


@router.get("/fx")
def api_fx(base: str = "USD", quote: str = "CNY", days: int = 365,
           _: None = Depends(require_api_key)):
    return _mcp().fx(base=base, quote=quote, days=days)


@router.get("/fx-currencies")
def api_fx_currencies(_: None = Depends(require_api_key)):
    return _mcp().fx_currencies()


@router.get("/relationship-matrix")
def api_relationship_matrix(hours: int = 24, watched: str = "",
                            _: None = Depends(require_api_key)):
    return _mcp().relationship_matrix(hours=hours, watched=watched)


@router.get("/monte-carlo")
def api_monte_carlo(
    asset: str = "GC=F", days: int = 7, simulations: int = 10000,
    current_price: float = 0, prob: float = 0, drift_shift: float = 0,
    vol_multiplier: float = 1, render_chart: int = 0, use_fedwatch: int = 0,
    target_price: float = 0, drift_model: str = "gbm", mean_price: float = 0,
    reversion_speed: float = 0.1, reversion_band: float = 0,
    vol_method: str = "sample", window: int = 120, vol_model: str = "hist",
    jump: str = "", vol_style: str = "scale",
    _: None = Depends(require_api_key)):
    return _mcp().monte_carlo(
        asset=asset, days=days, simulations=simulations,
        current_price=current_price, prob=prob, drift_shift=drift_shift,
        vol_multiplier=vol_multiplier, render_chart=render_chart,
        use_fedwatch=use_fedwatch, target_price=target_price,
        drift_model=drift_model, mean_price=mean_price,
        reversion_speed=reversion_speed, reversion_band=reversion_band,
        vol_method=vol_method, window=window, vol_model=vol_model,
        jump=jump, vol_style=vol_style)


@router.get("/cme-fedwatch")
def api_cme_fedwatch(_: None = Depends(require_api_key)):
    return _mcp().cme_fedwatch()


@router.get("/employment")
def api_employment(country: str = "us", spark_points: int = 40,
                   _: None = Depends(require_api_key)):
    return _mcp().employment(country=country, spark_points=spark_points)


@router.get("/macro-cycle")
def api_macro_cycle(economies: str = "us,eu,jp,cn", with_curves: bool = False,
                    render_chart: bool = False,
                    _: None = Depends(require_api_key)):
    return _mcp().macro_cycle(economies=economies, with_curves=with_curves,
                              render_chart=render_chart)


@router.get("/policy-events")
def api_policy_events(keywords: str = "", hours: int = 24,
                      max_per_source: int = 12, analyze: bool = False,
                      _: None = Depends(require_api_key)):
    return _mcp().policy_events(keywords=keywords, hours=hours,
                                max_per_source=max_per_source, analyze=analyze)


@router.get("/macro-calendar")
def api_macro_calendar(days: int = 7, impact: str = "", limit: int = 60,
                       _: None = Depends(require_api_key)):
    return _mcp().macro_calendar(days=days, impact=impact, limit=limit)


@router.get("/credit-liquidity")
def api_credit_liquidity(_: None = Depends(require_api_key)):
    return _mcp().credit_liquidity()


@router.get("/commodities")
def api_commodities(symbols: str = "", days: int = 0,
                    _: None = Depends(require_api_key)):
    return _mcp().commodities(symbols=symbols, days=days)


@router.get("/ai-tech")
def api_ai_tech(papers: int = 15, chip_papers: int = 8, chip_news: int = 8,
                repos: int = 10, _: None = Depends(require_api_key)):
    return _mcp().ai_tech(papers=papers, chip_papers=chip_papers,
                          chip_news=chip_news, repos=repos)


@router.get("/ai-models")
def api_ai_models(refresh: bool = False, sort: str = "strong",
                  _: None = Depends(require_api_key)):
    return _mcp().ai_models(refresh=refresh, sort=sort)


@router.get("/news")
def api_news(keywords: str = "", max_per_source: int = 8, summarize: bool = False,
             _: None = Depends(require_api_key)):
    return _mcp().news(keywords=keywords, max_per_source=max_per_source,
                       summarize=summarize)


@router.get("/vibe-preview")
def api_vibe_preview(topic: str = "gold_rate", moments: str = "",
                     out_dir: str = "", _: None = Depends(require_api_key)):
    return _mcp().vibe_preview(topic=topic, moments=moments, out_dir=out_dir)


@router.get("/vibe-status")
def api_vibe_status(task_id: str = "", _: None = Depends(require_api_key)):
    return _mcp().vibe_status(task_id=task_id)


@router.get("/experience-graphs/search")
def api_experience_graphs_search(keyword: str = "", limit: int = 10,
                                 _: None = Depends(require_api_key)):
    return _mcp().mcp_get_relevant_graphs(keyword=keyword, limit=limit)


# ---- 动作（POST，body 与 MCP 工具参数同名） ----

@router.post("/sim-trade")
def api_sim_trade(body: dict, _: None = Depends(require_api_key)):
    return _mcp().sim_trade(**body)


@router.post("/vibe-render")
def api_vibe_render(body: dict, _: None = Depends(require_api_key)):
    return _mcp().vibe_render(**body)


@router.post("/experience-graphs")
def api_experience_graphs_save(body: dict, _: None = Depends(require_api_key)):
    return _mcp().mcp_save_experience_graph(**body)
