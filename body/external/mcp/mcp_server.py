#!/usr/bin/env python3
"""mcp_server.py — 财经宏观 MCP server（接口层聚合：各域 register_mcp 统一注册）。

每个 tool 默认只返回**客观抓取数据**（ai/analyze/summarize 默认 False），
便于上游 AI 宿主自行解读；显式传 True 时才调用商汤子 agent 做客观总结或政策解读。
所有 tool 统一携带 status（ok/partial/blocked）/fetched_at/error 信封，
宿主可据此判断数据新鲜度与部分失败，而不是把缺数据当成零值。

本文件只做**聚合**：创建 FastMCP 实例，调用各域 register_mcp(mcp) 注册工具。
工具实现全部位于 monitor/domains/*/mcp.py（业务域）与 finance_macro/_shared/mcp_interface.py
（共享接口层：monte_carlo/health），行为与聚合前完全一致。

运行（stdio 传输）：
  python mcp_server.py
客户端配置示例（MCP stdio）：
  {"mcpServers": {"finance-macro": {"command": "/root/monitor-venv/bin/python",
                                     "args": ["/root/workspace/finance_macro/mcp_server.py"]}}}

依赖：core_engine.py + sub_agents.py；LLM 配置读工作区根 .llm.env（仅 analyze/summarize 需要）。
"""
import datetime
import logging
import os
import sys

# MCP 宿主以绝对路径启动本脚本，CWD 不一定在项目根。
# body/external/mcp/mcp_server.py -> workspace 根（上四级），
# 使 body/finance_macro/monitor 作为顶层包可导入（import body.* / finance_macro.* / monitor.*）。
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_FIN_DIR = os.path.join(_ROOT, "finance_macro")
if _FIN_DIR not in sys.path:
    sys.path.insert(0, _FIN_DIR)

import body.core.data_engine.core_engine as ce  # noqa: F401  预加载数据层
from body.subagents import sub_agents as sa  # noqa: F401  预加载解读层
from mcp.server.fastmcp import FastMCP

# stdio 传输下 stdout 只能承载 JSON-RPC；core/sub_agents 日志走 stderr，
# 这里压到 WARNING 减少噪声，避免 INFO 刷屏干扰调试。
logging.getLogger("core_engine").setLevel(logging.WARNING)
logging.getLogger("sub_agents").setLevel(logging.WARNING)

# streamable_http_path="/"：让 streamable_http_app() 的 HTTP route 为根路径，
# 便于 main server（main.py）mount 到 /mcp 后 strip 前缀即命中（Starlette mount 剥前缀）。
# stdio 传输（mcp.run() 默认 stdio）不读该路径，独立运行不受影响。
mcp = FastMCP("finance-macro", streamable_http_path="/")

# S1 共享层：确保审查依赖注入。agent_tree 模块级自注册 _shared.review_framework
# （set_review_runner/set_wake_register），MCP 启动/import 时预加载即注入，供
# core_engine.fetch_trade(correction_review) 使用。失败降级（runner 未注入 → hold）。
_MON_DIR = os.path.join(_ROOT, "body")
if _MON_DIR not in sys.path:
    sys.path.insert(0, _MON_DIR)
try:
    from body.scheduler import agent_tree  # noqa: F401  触发 _inject_review_deps
except Exception as _e:
    logging.getLogger("mcp_server").warning("agent_tree 预加载失败（审查依赖未注入）: %s", _e)


def _register_all() -> int:
    """聚合注册：各业务域 + 共享接口层，返回注册工具总数。"""
    total = 0
    # 业务域（monitor/domains/）
    from body.intel.news.mcp import register_mcp as _news
    from body.intel.policy.mcp import register_mcp as _policy
    from body.intel.stock.mcp import register_mcp as _stock
    from body.intel.gold.mcp import register_mcp as _gold
    from body.intel.commodities.mcp import register_mcp as _commodities
    from body.intel.agriculture.mcp import register_mcp as _agriculture
    from body.intel.ai.mcp import register_mcp as _ai
    from body.intel.macro.mcp import register_mcp as _macro
    from body.intel.fund.mcp import register_mcp as _fund
    from body.intel.fx.mcp import register_mcp as _fx
    from body.intel.geo.mcp import register_mcp as _geo
    from body.strategy.sim_trade.mcp import register_mcp as _trading
    from body.intel.gaokao.mcp import register_mcp as _gaokao
    from body.intel.employment.mcp import register_mcp as _employment
    from body.intel.livelihood.mcp import register_mcp as _livelihood
    for _reg in (_news, _policy, _stock, _gold, _commodities, _agriculture,
                 _ai, _macro, _fund, _fx, _geo, _trading, _gaokao, _employment, _livelihood):
        total += _reg(mcp)
    # 共享接口层（monte_carlo/health）
    from body._shared.mcp_interface import register_mcp as _interface
    total += _interface(mcp)
    return total


_REGISTERED = _register_all()


# 兼容门面（薄留，B8）：把各域工具函数 re-export 到本模块命名空间，
# 供既有调用方（monitor/tests 等）以 mcp_server.<tool> 直接调用；
# 工具实现已迁入 monitor/domains/*/mcp.py 与 finance_macro/_shared/mcp_interface.py。
from body.intel.news.mcp import news  # noqa: E402
from body.intel.policy.mcp import policy_events  # noqa: E402
from body.intel.stock.mcp import stock  # noqa: E402
from body.intel.gold.mcp import gold  # noqa: E402
from body.intel.commodities.mcp import commodities  # noqa: E402
from body.intel.agriculture.mcp import agriculture  # noqa: E402
from body.intel.ai.mcp import ai_tech, ai_models  # noqa: E402
from body.intel.macro.mcp import (  # noqa: E402
    macro_calendar, credit_liquidity, cme_fedwatch, employment, macro_cycle, domestic)
from body.intel.fund.mcp import fund  # noqa: E402
from body.intel.fx.mcp import fx, fx_currencies  # noqa: E402
from body.intel.geo.mcp import relationship_matrix  # noqa: E402
from body.strategy.sim_trade.mcp import (  # noqa: E402
    sim_trade, correction_review, correction_review_status,
    mcp_save_experience_graph, mcp_get_relevant_graphs)
from body.intel.gaokao.mcp import gaokao  # noqa: E402
from body.intel.employment.mcp import employment_data  # noqa: E402
from body.intel.livelihood.mcp import livelihood  # noqa: E402
from body._shared.mcp_interface import (  # noqa: E402
    monte_carlo, health)


if __name__ == "__main__":
    import os as _os
    import sys as _sys
    _MON = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))), "body")
    if _MON not in _sys.path:
        _sys.path.insert(0, _MON)
    from utils.license_notice import print_license_notice
    print_license_notice()
    mcp.run()
