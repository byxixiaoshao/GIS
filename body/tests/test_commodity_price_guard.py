"""商品实时价合理性校验（fail-closed）测试。

背景（2026-12-18）：新浪外盘 hf_ 接口偶发返回自相矛盾价
（如 GC=F 3689.768 < 当日低 3707），此前 tools_api._commodity_realtime_price
无校验，异常价直接用于持仓 pnl → 误显示亏损（高压模拟盘 account 22）。
修复：读取端加当日 [low,high] 区间 + 昨结偏差校验，异常价返回 None
（fail-closed，不用于交易计算、不伪造；price_ok=False 不据此强平）。
"""
import json

import pytest

from body.core.data_engine import tools_api as ta


def _mk(price, high, low, prev):
    return lambda: json.dumps({"gold": {"price": price, "high": high,
                                        "low": low, "prev": prev}})


@pytest.mark.parametrize("price,high,low,prev", [
    # 异常：price < 当日 low（新浪 hf_GC 自相矛盾，用户报告场景）
    (3689.768, 3718.0, 3707.0, 3734.6),
    # 异常：price > 当日 high
    (3760.0, 3718.0, 3707.0, 3734.6),
    # 异常：昨结偏差 > 5%
    (4000.0, 4100.0, 3700.0, 3734.6),
    # 异常：价格非正
    (-5.0, 3718.0, 3707.0, 3734.6),
])
def test_commodity_realtime_price_rejects_bad(monkeypatch, price, high, low, prev):
    monkeypatch.setattr(ta, "get_commodities", _mk(price, high, low, prev))
    assert ta._commodity_realtime_price("gold") is None


@pytest.mark.parametrize("price,high,low,prev", [
    # 正常：区间内（贴近低点）
    (3714.67, 3718.0, 3707.0, 3734.6),
    # 正常：贴近高点（0.1% 容差内）
    (3718.5, 3718.0, 3707.0, 3734.6),
])
def test_commodity_realtime_price_accepts_good(monkeypatch, price, high, low, prev):
    monkeypatch.setattr(ta, "get_commodities", _mk(price, high, low, prev))
    assert ta._commodity_realtime_price("gold") == price


def test_commodity_realtime_price_no_range_ok(monkeypatch):
    # 无 high/low（盘前/数据缺）→ 不误拦，返回价
    monkeypatch.setattr(ta, "get_commodities", _mk(3714.67, None, None, 3734.6))
    assert ta._commodity_realtime_price("gold") == 3714.67


def test_commodity_realtime_price_none_ok(monkeypatch):
    # 无价 → None（不伪造）
    monkeypatch.setattr(ta, "get_commodities",
                        lambda: json.dumps({"gold": {"price": None}}))
    assert ta._commodity_realtime_price("gold") is None
