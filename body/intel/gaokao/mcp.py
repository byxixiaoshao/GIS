"""mcp.py — 高考域 MCP 工具（gaokao）。

对接 monitor/gaokao 移植模块（data/gaokao.db）：学校 → 专业目录 → 选科 →
历年分数线/位次/计划/录取数。确定性读取（typed code），fail-closed（不伪造）。

university 留空 → 学校列表（school_list，limit 截断）；
university 非空 → query_chain 详情（school 卡 + majors/scores/plans 三表）。
"""
from __future__ import annotations

from typing import Optional, Literal

from body._shared.mcp_common import _envelope

try:  # 模块缺失/数据未就绪时降级（fail-closed：blocked，不伪造）
    from .scripts.query_chain import query_chain as _query_chain
    from .ingest import db as _gk_db
    _GAOKAO_READY = True
except Exception:
    _query_chain = None
    _gk_db = None
    _GAOKAO_READY = False


def gaokao(university: str = "", province: str = "", year: str = "", limit: int = 10) -> dict:
    """高考高校数据查询（确定性，非 LLM）。

    university: 学校名（非空 → 详情：学校卡 + 专业目录/院校线/招生计划三表；
        留空 → 学校列表 school_list，limit 截断）。
    province/year: 可选过滤（仅详情查询链生效）。
    limit: 学校列表返回条数上限（>0 截断；0/负 = 全量）。默认 10。
    返回 {status, school, majors, scores, plans, schools, total, missing, coverage, ...}；
    模块缺失/无数据 → blocked（fail-closed，不伪造）。
    """
    if not _GAOKAO_READY or _query_chain is None or _gk_db is None:
        return _envelope({"reason": "gaokao_module_missing"}, 0, 1)
    try:
        if not (university or "").strip():
            conn = _gk_db.connect()
            try:
                cols = ["university_name", "province", "is_985", "is_211",
                        "is_double_first_class", "school_type", "affiliation"]
                rows = conn.execute(
                    "SELECT " + ",".join(cols) + " FROM university ORDER BY university_name"
                ).fetchall()
            finally:
                conn.close()
            schools = [dict(zip(cols, r)) for r in rows]
            total = len(schools)
            lim = int(limit or 0)
            if lim > 0:
                schools = schools[:lim]
            return _envelope({"schools": schools, "total": total,
                              "note": "school_list"}, 1, 1)
        d = _query_chain((university or "").strip(),
                         province=(province or "").strip() or None,
                         year=(year or "").strip() or None)
        if not isinstance(d, dict):
            return _envelope({"error": "unexpected_result"}, 0, 1)
        ok = 1 if d.get("status") == "ok" else 0
        return _envelope({k: v for k, v in d.items() if k != "status"}, ok, 1)
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 高考域 的 1 个 MCP 工具。"""
    for _fn in (gaokao,):
        mcp.tool()(_fn)
    return 1
