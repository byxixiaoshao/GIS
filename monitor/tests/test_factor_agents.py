#!/usr/bin/env python3
"""宏观因子层子 Agent（SKILL.md §1）离线单测：注册与规则路由，不联网。

跑法：pytest monitor/tests/test_factor_agents.py -q
验证：6 个因子 Agent 已注册进 ALL_AGENTS 与 ROUTE_RULES，且规则路由能命中。
真实 gather（联网抓取）不在此覆盖；路由正确性用离线规则表断言。
"""
import os
import sys

import pytest

_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _MON)

import agent_tree as at  # noqa: E402

FACTOR_AGENTS = [
    "MacroAgent", "IndustryAgent", "LiquidityAgent",
    "VolatilityAgent", "SupplyDemandAgent", "EventAgent",
]


def test_factor_agents_registered_in_all_agents():
    for name in FACTOR_AGENTS:
        assert name in at.ALL_AGENTS, "缺失注册: %s" % name


def test_factor_agents_in_route_rules():
    names_in_rules = {n for n, _ in at.ROUTE_RULES}
    for name in FACTOR_AGENTS:
        assert name in names_in_rules, "缺失路由规则: %s" % name


def test_factor_agent_tools_whitelist():
    """每个因子 Agent 的 tools 必须是非空白名单，且只含工具名（不直连 DB）。"""
    for name in FACTOR_AGENTS:
        a = at.ALL_AGENTS[name]()
        assert a.tools, "%s tools 为空" % name
        assert isinstance(a.tools, list) and all(
            isinstance(t, str) for t in a.tools), "%s tools 非字符串列表" % name


def test_rule_route_hits_factor_agents():
    """因子相关关键词应经规则路由命中对应因子 Agent。"""
    route = at.ChiefAgent()._rule_route("最近CPI通胀和VIX波动率怎么走？")
    names = {type(a).__name__ for a in route}
    assert "MacroAgent" in names, "CPI 关键词未命中 MacroAgent: %s" % names
    assert "VolatilityAgent" in names, "VIX 关键词未命中 VolatilityAgent: %s" % names


def test_rule_route_default_fallback():
    """无关键词命中时回退默认组合（金融+股票），不触发因子 Agent。"""
    route = at.ChiefAgent()._rule_route("zzz")
    names = {type(a).__name__ for a in route}
    assert names == {"FinanceNewsAgent", "StockFundAgent"}, names


def test_factor_agents_not_in_default_fallback():
    """默认兜底组合不含因子 Agent（避免无差别唤醒拉高成本）。"""
    route = at.ChiefAgent()._rule_route("zzz")
    names = {type(a).__name__ for a in route}
    assert not (set(FACTOR_AGENTS) & names)
