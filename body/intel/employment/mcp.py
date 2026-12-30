"""mcp.py — 就业域 MCP 工具（employment_data）。

对接 monitor/employment 移植模块（data/jobs.db）：政策/行业/职业/专业/岗位/
区域产业/就业质量。确定性检索（typed code），fail-closed（不伪造）。

kind=summary|link|recruitment|major|industry|occupation|policy|regional|quality_gate；
search_* 返回列表 → {items, count}；summary/link/quality_gate 返回 dict 原样。
注意：与宏观域 employment（11 国就业指标快照）不同名，避免混淆。

【微观情报维度】国内就业政策/行业趋势/职业技能/专业就业/岗位招聘/区域产业/就业质量，
用于就业与高考/专业选择指导；与宏观指标 employment（11 国官方统计）互补，不重叠、不冲突。
"""
from __future__ import annotations

from typing import Optional, Literal

from body._shared.mcp_common import _envelope

try:  # 模块缺失/数据未就绪时降级（fail-closed：blocked，不伪造）
    from .ingest import query as _emp_query
    from .ingest import db as _emp_db
    _EMP_READY = True
except Exception:
    _emp_query = None
    _emp_db = None
    _EMP_READY = False


def employment_data(kind: str = "summary", keyword: str = "", major: str = "",
                    occupation: str = "", industry: str = "", region: str = "",
                    recruit_type: str = "", major_type: str = "") -> dict:
    """就业情报数据查询（确定性，非 LLM）。

    kind: summary|link|recruitment|major|industry|occupation|policy|regional|quality_gate。
      - summary: 模块概览（各表计数 + 数据源健康 + blocked 清单 + 质量门禁）
      - link: 只读联查（专业↔职业↔行业↔区域产业↔就业质量 + 覆盖率/样本偏差/缺映射）
      - recruitment/major/industry/occupation/policy/regional: 对应表检索（列表）
      - quality_gate: 数据质量门禁快照
    keyword/major/occupation/industry/region/recruit_type/major_type: 过滤条件。
    返回 {status, fetched_at, ...}；search_* 为 {items, count}；
    模块缺失 → blocked（fail-closed，不伪造）；无匹配 → 空列表（count=0，非 blocked）。
    """
    if not _EMP_READY or _emp_query is None or _emp_db is None:
        return _envelope({"reason": "employment_module_missing"}, 0, 1)
    try:
        conn = _emp_db.connect()
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    try:
        if kind == "link":
            r = _emp_query.link(conn, major=major or None, occupation=occupation or None,
                                industry=industry or None, region=region or None)
        elif kind == "recruitment":
            r = _emp_query.search_recruitment(conn, keyword=keyword,
                                              recruit_type=recruit_type, region=region)
        elif kind == "major":
            r = _emp_query.search_major_outcome(conn, keyword=keyword, major_type=major_type)
        elif kind == "industry":
            r = _emp_query.search_industry(conn, industry=industry, keyword=keyword)
        elif kind == "occupation":
            r = _emp_query.search_occupation(conn, keyword=keyword, region=region)
        elif kind == "policy":
            r = _emp_query.search_policy(conn, keyword=keyword, region=region, industry=industry)
        elif kind == "regional":
            r = _emp_query.search_regional(conn, keyword=keyword, region=region, industry=industry)
        elif kind == "quality_gate":
            r = _emp_query.quality_gate(conn)
        else:
            r = _emp_query.summary(conn)
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    finally:
        conn.close()
    if isinstance(r, list):  # search_* 返回列表 → 包装 items/count
        return _envelope({"items": r, "count": len(r)}, 1, 1)
    if isinstance(r, dict):  # summary/link/quality_gate 返回 dict 原样
        return _envelope(r, 1, 1)
    return _envelope({"error": "unexpected_result"}, 0, 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 就业域 的 1 个 MCP 工具。"""
    for _fn in (employment_data,):
        mcp.tool()(_fn)
    return 1
