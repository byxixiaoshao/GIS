"""交易白名单配置加载（api.yml ``trade.whitelist``，缺失回退硬编码）。

背景（⑧ 白名单挪配置）：
- 原 `decision.py` 的 ``TRADEABLE_SYMBOLS`` / ``SYMBOL_AGENT_MAP`` 与 `trade_engine.py`
  的 ``_FUTURES_MULTIPLIER`` 均为模块级硬编码，改标的需改代码。
- 统一挪到 api.yml ``trade.whitelist``（数据源/业务配置集中），代码只读配置；
  **配置缺失/非法 → 回退硬编码默认**（fail-closed，不伪造、行为向后兼容）。

配置结构（api.yml）：:

    trade:
      whitelist:
        symbols:            # 可交易标的 {symbol: 名称}
          "XAUUSD=X": "伦敦金现（现货黄金）"
        agents:             # 标的 → 负责子 Agent
          "XAUUSD=X": "GoldAgent"
        futures_multiplier: # 期货合约乘数 {symbol: 每手单位}
          "CL=F": 1000

任一子键缺失/非法 → 回退该子键的默认（部分配置允许，互不影响）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict

import yaml

log = logging.getLogger("trade_config")

# ---- 默认硬编码（向后兼容：api.yml 无 trade.whitelist 时回退）----
# 可交易标的白名单（全市场：黄金/大宗/外汇/股票/ETF；价格均走既有工具，fail-closed）
DEFAULT_TRADEABLE_SYMBOLS: Dict[str, str] = {
    "XAUUSD=X": "伦敦金现（现货黄金）", "GC=F": "COMEX 黄金期货",
    "CL=F": "WTI 原油期货", "BZ=F": "布伦特原油期货",
    "USDCNY=X": "美元兑人民币", "USDCNH=X": "美元兑离岸人民币",
    "EURUSD=X": "欧元兑美元", "JPY=X": "美元兑日元",
    "AAPL": "苹果（美股）", "NVDA": "英伟达（美股）",
    "sh600519": "贵州茅台（A股）", "sh518880": "黄金 ETF（场内）",
    "sh510300": "沪深300ETF（场内）", "sh510500": "中证500ETF（场内）",
}

# 标的 → 负责子 Agent（Q3 用户确认映射）：覆盖门槛据此找负责 Agent 的军报。
DEFAULT_SYMBOL_AGENT_MAP: Dict[str, str] = {
    "XAUUSD=X": "GoldAgent", "GC=F": "GoldAgent", "sh518880": "GoldAgent",
    "CL=F": "CrossAssetAgent", "BZ=F": "CrossAssetAgent",
    "USDCNY=X": "ForexAgent", "USDCNH=X": "ForexAgent",
    "EURUSD=X": "ForexAgent", "JPY=X": "ForexAgent",
    "AAPL": "StockFundAgent", "NVDA": "StockFundAgent", "sh600519": "StockFundAgent",
    "sh510300": "StockFundAgent", "sh510500": "StockFundAgent",
}

# 期货合约乘数规格表（用户确认：严格合约规格，缺失 → unknown_contract）
DEFAULT_FUTURES_MULTIPLIER: Dict[str, float] = {
    "CL=F": 1000.0, "BZ=F": 1000.0, "GC=F": 100.0,
}


def _api_yml_path() -> str:
    """api.yml 路径：monitor/domains/trading → 项目根。"""
    here = os.path.dirname(os.path.abspath(__file__))  # body/strategy/sim_trade
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(here))), "api.yml")


def _load_api_yml() -> Dict[str, Any]:
    """读 api.yml（fail-open：缺失/非法 → {}，回退默认；不抛异常）。"""
    path = _api_yml_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("api.yml 读取失败（回退默认白名单）: %s", exc)
        return {}


def _coerce_dict(value: Any, default: Dict[str, Any], name: str) -> Dict[str, Any]:
    """子键强转 dict；非法（非 dict/空）→ 回退默认（fail-closed，不伪造）。"""
    if isinstance(value, dict) and value:
        return value
    if value is not None:
        log.warning("trade.whitelist.%s 非法（%s），回退默认", name, type(value).__name__)
    return dict(default)


def load_trade_whitelist() -> Dict[str, Dict[str, Any]]:
    """加载交易白名单配置（缺失/非法子键回退默认，互不影响）。

    返回 {symbols, agents, futures_multiplier}，均为 dict。\n
    任一子键配置非法（非 dict/空）→ 该子键回退默认，其余按配置生效。
    """
    whitelist = _load_api_yml().get("trade", {}).get("whitelist", {}) or {}
    return {
        "symbols": _coerce_dict(whitelist.get("symbols"), DEFAULT_TRADEABLE_SYMBOLS, "symbols"),
        "agents": _coerce_dict(whitelist.get("agents"), DEFAULT_SYMBOL_AGENT_MAP, "agents"),
        "futures_multiplier": _coerce_dict(
            whitelist.get("futures_multiplier"), DEFAULT_FUTURES_MULTIPLIER,
            "futures_multiplier"),
    }
