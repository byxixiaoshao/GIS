"""外汇历史（任意币种对 + 三角换算 + 本地缓存）的离线 pytest 用例。

覆盖：
- _fx_usd_secid：CNY 走人民币中间价 120.USDCNYC，其余为 119.USDXxx；
- fx_history：以美元为中介的三角换算（base=USD / quote=USD / 一般 A/B 三种方向）；
- fx_history：base==quote 返回 []、days 受 FX_MAX_DAYS 上限约束；
- _fx_usd_series：命中新鲜缓存不发请求，不新鲜时只补拉一次并写入 fx.db；
- fx_currencies：usable 含 USD/CNY，all 为板块内全部币种；
- MCP fx 工具与 deps.fx_pair_chart 的返回结构。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_fx_history.py -v
"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "..", "finance_macro"))
sys.path.insert(0, os.path.join(_HERE, "..", ".."))

import body.core.data_engine.core_engine as ce

# 美元基准 mock 序列：USD/CNY=7.06、USD/EUR=0.92、USD/JPY=160.76
_SEQ = {
    "CNY": [("2026-12-07", 7.05), ("2026-12-08", 7.06)],
    "EUR": [("2026-12-07", 0.925), ("2026-12-08", 0.920)],
    "JPY": [("2026-12-07", 160.30), ("2026-12-08", 160.76)],
}


@pytest.fixture(autouse=True)
def _fx_isolate(monkeypatch, tmp_path):
    """隔离本地缓存与远端列表：fx.db 指向 tmp，货币清单固定为 mock。"""
    monkeypatch.setattr(ce, "FX_DB", str(tmp_path / "fx.db"))
    monkeypatch.setattr(ce, "_FX_MEM", {})
    monkeypatch.setattr(ce, "_fx_em_list", lambda: {"USDCNYC": "美元人民币中间价",
                                                  "USDEUR": "美元兑欧元",
                                                  "USDJPY": "美元兑日元"})


@pytest.fixture
def mock_series(monkeypatch):
    """把美元基准序列固定为 _SEQ（不打网络），需要它的用例声明本 fixture。"""
    monkeypatch.setattr(ce, "_fx_usd_series",
                        lambda code, days=3000: _SEQ.get(code.upper(), []))


def test_usd_secid():
    """CNY 走中间价 secid，其余走 119.USD<CCY>。"""
    assert ce._fx_usd_secid("CNY") == "120.USDCNYC"
    assert ce._fx_usd_secid("EUR") == "119.USDEUR"
    assert ce._fx_usd_secid("cny").lower() == "120.usdcnyc"


def test_fx_history_base_is_usd(monkeypatch, mock_series):
    """base=USD 时直接取美元基准序列（USDCNY）。"""
    h = ce.fx_history("USD", "CNY", days=10)
    assert [round(v, 4) for _, v in h] == [7.05, 7.06]


def test_fx_history_quote_is_usd(monkeypatch, mock_series):
    """quote=USD 时取 1/USDXxx（JPYUSD）。"""
    h = ce.fx_history("JPY", "USD", days=10)
    assert [round(v, 5) for _, v in h] == [round(1 / 160.30, 5), round(1 / 160.76, 5)]


def test_fx_history_triangular(monkeypatch, mock_series):
    """一般 A/B 用 B_usd / A_usd 换算（EURJPY = 160.76 / 0.92）。"""
    h = ce.fx_history("EUR", "JPY", days=10)
    assert h, "三角换算应产出序列"
    assert abs(h[-1][1] - 160.76 / 0.92) < 1e-9
    assert h[0][1] == pytest.approx(160.30 / 0.925)
    assert h[0][0] == "2026-12-07"


def test_fx_history_same_currency_empty(monkeypatch, mock_series):
    """base == quote 无意义，返回空序列。"""
    assert ce.fx_history("USD", "USD") == []


def test_fx_history_days_clamped(monkeypatch, mock_series):
    """days 不得超过 FX_MAX_DAYS（东财日频 K 线上限）。"""
    h = ce.fx_history("EUR", "JPY", days=10 ** 6)
    assert 0 < len(h) <= ce.FX_MAX_DAYS


def test_fx_history_unknown_currency_empty(monkeypatch, mock_series):
    """无美元基准序列的币种返回空，不抛异常。"""
    assert ce.fx_history("USD", "ZZZ") == []


def test_fx_spot_uses_latest_close(monkeypatch, mock_series):
    """fx_spot 取序列最新收盘价。"""
    assert ce.fx_spot("EUR", "JPY") == pytest.approx(160.76 / 0.92)


def test_fx_currencies_shape(monkeypatch):
    """fx_currencies 输出 usable/all/pairs/max_days。"""
    monkeypatch.setattr(ce, "_fx_em_list",
                        lambda: {"USDEUR": "美元兑欧元", "USDCNYC": "美元人民币中间价"})
    d = ce.fx_currencies()
    assert "USD" in d["usable"] and "CNY" in d["usable"]
    assert "EUR" in d["all"]
    assert d["max_days"] == ce.FX_MAX_DAYS
    assert d["pairs"]["USDEUR"] == "美元兑欧元"


def test_fx_series_cache_and_refill(monkeypatch, tmp_path):
    """新鲜缓存不发远端请求；过期后只补拉一次并落库。"""
    monkeypatch.setattr(ce, "FX_DB", str(tmp_path / "fx2.db"))
    monkeypatch.setattr(ce, "_FX_MEM", {})
    calls = []

    def fake_klines(secid, lmt=ce.FX_MAX_DAYS):
        calls.append(secid)
        return [("2026-12-07", 7.05, 7.07, 7.03, 7.06),
                (ce._fx_last_trading_day(), 7.06, 7.08, 7.04, 7.07)]

    monkeypatch.setattr(ce, "_fx_em_klines", fake_klines)
    first = ce._fx_usd_series("CNY", days=2)
    assert len(first) == 2 and calls == ["120.USDCNYC"]
    # 库内最新日期=昨日且条数已满足 → 第二次调用不再请求
    second = ce._fx_usd_series("CNY", days=2)
    assert second == first and len(calls) == 1
    # 落库可查
    import sqlite3
    n = sqlite3.connect(str(tmp_path / "fx2.db")).execute(
        "SELECT COUNT(*) FROM fx_daily").fetchone()[0]
    assert n == 2
    # 请求更长区间（want 变大）时只补拉一次
    third = ce._fx_usd_series("CNY", days=3000)
    assert len(third) == 2 and len(calls) == 2


def test_tools_api_fx_history_json(monkeypatch, mock_series):
    """Agent 工具返回 JSON 字符串且字段完整。"""
    from body.core.data_engine import tools_api as ta
    data = json.loads(ta.get_fx_history("EUR", "JPY", days=10))
    assert data["found"] is True
    assert data["pair"] == "EUR/JPY"
    assert data["hist"] and data["days"] == 2
    assert data["rate"] == pytest.approx(160.76 / 0.92)
    assert data["from"] == "2026-12-07" and data["to"] == "2026-12-08"


def test_tools_api_fx_history_empty(monkeypatch, mock_series):
    """无数据时返回 found=False 而非异常。"""
    from body.core.data_engine import tools_api as ta
    data = json.loads(ta.get_fx_history("USD", "ZZZ", days=10))
    assert data["found"] is False


def test_mcp_fx_tool(monkeypatch, mock_series):
    """MCP fx 工具返回统一信封（status + 平铺数据），空数据为 blocked。"""
    from body.external.mcp import mcp_server as ms
    r = ms.fx(base="EUR", quote="JPY", days=10)
    assert r["status"] == "ok" and r["pair"] == "EUR/JPY"
    assert r["rate"] == pytest.approx(160.76 / 0.92)
    r2 = ms.fx(base="USD", quote="ZZZ", days=10)
    assert r2["status"] == "blocked" and "error" in r2


def test_mcp_fx_days_clamped(monkeypatch, mock_series):
    """MCP fx 的 days 不得超过 FX_MAX_DAYS。"""
    from body.external.mcp import mcp_server as ms
    r = ms.fx(base="EUR", quote="JPY", days=10 ** 6)
    assert r["points"] == len(_SEQ["EUR"])


def test_deps_fx_pair_chart_spec(monkeypatch, mock_series):
    """WebUI 图表规格：xType=time + 单序列 + 区间统计。"""
    sys.path.insert(0, os.path.join(_HERE, "..", "external", "webui"))
    import deps
    deps._cache.clear()
    d = deps.fx_pair_chart("EUR", "JPY", days=10)
    spec = d["spec"]
    assert spec["xType"] == "time"
    assert spec["series"][0]["name"] == "EUR/JPY"
    assert spec["series"][0]["data"][-1][1] == pytest.approx(round(160.76 / 0.92, 6))
    assert d["spec"]["from"] == "2026-12-07"
    assert d["max_days"] == ce.FX_MAX_DAYS
    assert "EUR" in d["currencies"]["usable"]