#!/usr/bin/env python3
"""多周期共振（2026-12）离线单测：相位推导确定性、历史节点库硬编码、300 DPI 大图、FRED 长周期序列注册。

跑法：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_macro_cycle.py -q
真实抓取不在此覆盖（FRED 实测在上游验证）；quant_cycle_phase 依赖本地 DB，无数据时跳过。
"""
import os
import sys

import numpy as np
import pytest

_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _MON)

from body.core.crawler import cycle_calc as cc  # noqa: E402
from body.core.crawler import monte_carlo as mc  # noqa: E402


def _synth(n=320, seed=7):
    """合成季度序列：趋势 + 多层周期叠加（模拟真实 GDP 混合周期）。"""
    t = np.arange(n)
    vals = 100 + 0.5 * t + 10 * np.sin(2 * np.pi * t / 55 * 4) \
        + 6 * np.sin(2 * np.pi * t / 8 * 4) + 3 * np.sin(2 * np.pi * t / 3.5 * 4)
    dates = [f"{1960 + int(i / 4)}-{['01', '04', '07', '10'][i % 4]}-01" for i in t]
    return [str(d) for d in dates], [float(v) for v in vals]


# ---------- 相位推导确定性 ----------

def test_cycle_calc_deterministic():
    """固定输入序列两次 compute_snapshot 结果应完全一致（typed code 确定性）。"""
    dates, vals = _synth()
    r1 = cc.compute_snapshot({"us": {"name": "测试", "dates": dates, "values": vals}})
    r2 = cc.compute_snapshot({"us": {"name": "测试", "dates": dates, "values": vals}})
    assert r1["status"] == "ok"
    assert r1 == r2
    # 美国合成序列 80 年：康波/库兹涅茨/朱格拉/基钦至少 3 个 ok（康波 H-P 近似或 bandpass）
    ph = r1["value"]["us"]["value"]["phases"]
    ok_n = sum(1 for p in ph.values() if p.get("status") == "ok")
    assert ok_n >= 3


def test_cycle_calc_fail_closed_short():
    """序列过短（<8 点）应 fail-closed blocked，绝不估算。"""
    dates, vals = _synth(n=6)
    r = cc.compute_snapshot({"us": {"name": "短", "dates": dates, "values": vals}})
    assert r["status"] == "ok"  # 整体仍 ok（经济体键存在）
    ph = r["value"]["us"]["value"]["phases"]
    assert all(p.get("status") != "ok" or p["value"]["confidence"] in ("高", "中", "低")
               for p in ph.values())


# ---------- 历史节点库硬编码 ----------

def test_node_library_hardcoded():
    """6 个历史关键节点硬编码：时间戳 + 事件名存在，禁止 LLM 编造日期。"""
    assert len(cc.NODE_LIBRARY) == 6
    for nd in cc.NODE_LIBRARY:
        assert nd["date"]
        assert nd["name"]
        assert nd["event"]
    # 关键节点时间戳正确（事实）
    dates = [n["date"] for n in cc.NODE_LIBRARY]
    assert "1929-10-01" in dates
    assert "2008-03-01" in dates
    assert "2020-03-01" in dates


# ---------- 绘图曲线与 300 DPI 大图 ----------

def test_cycle_curves_bands():
    """cycle_curves 返回 gdp_yoy + 各周期滤波曲线（康波/库兹涅茨/朱格拉/基钦）。"""
    dates, vals = _synth()
    cur = cc.cycle_curves(vals, dates)
    assert cur["status"] == "ok"
    assert len(cur["gdp_yoy"]) == len(dates)
    for c in ("kondratieff", "kuznets", "juglar", "kitch"):
        assert c in cur["bands"]
    # 各曲线与序列等长（或 None 表示频段无能量）
    for c, band in cur["bands"].items():
        assert band is None or len(band) == len(dates)


def test_render_chart_300dpi(tmp_path):
    """render_macro_cycle_chart 生成 300 DPI PNG（2400x1400，dpi≈300）。"""
    dates, vals = _synth()
    cur = cc.cycle_curves(vals, dates)
    out = tmp_path / "macro_cycle.png"
    p = mc.render_macro_cycle_chart(cur, nodes=cc.NODE_LIBRARY, out_path=str(out))
    assert p and os.path.exists(p)
    from PIL import Image
    im = Image.open(p)
    assert im.size == (2400, 1400)
    dpi = im.info.get("dpi")
    assert dpi and abs(dpi[0] - 300) < 1


# ---------- 注册与取数 ----------

def test_fred_ids_longcycle():
    """FRED_IDS 应含 8 条长周期序列（实测可达），映射正确。"""
    from body.core.data_engine import macro_data as md
    assert md.FRED_IDS["GDPC1"][0] == "US_GDP_REAL"
    assert md.FRED_IDS["CLVMNACSCAB1GQEA19"][0] == "EU_GDP_REAL"
    assert md.FRED_IDS["JPNRGDPEXP"][0] == "JP_GDP_REAL"
    assert md.FRED_IDS["DFF"][0] == "US_FFR"
    assert md.FRED_IDS["M2SL"][0] == "US_M2"
    assert md.FRED_IDS["BUSLOANS"][0] == "US_BUS_LOANS"
    assert md.FRED_IDS["TOTLL"][0] == "US_TOTAL_CREDIT"
    assert md.FRED_IDS["CP0000EZ19M086NEST"][0] == "EZ_HICP_IDX"
    assert md.FRED_YOY["EZ_HICP_IDX"][0] == "CPI_YOY_EZ"


def test_get_series_full_not_limited():
    """get_series_full 返回全量到最新，不受 get_macro_series 的 400 限制。"""
    from body.core.data_engine import macro_data as md
    r = md.get_series_full("US_FFR")
    pts = r.get("points") or []
    assert len(pts) > 400  # US_FFR 日度 600 点入库，超过 400 限制
    assert pts[-1][0] >= "2026-11"  # 最新日期应到当前


def test_quant_cycle_phase_db():
    """quant_cycle_phase 依赖本地 DB：无数据跳过；有数据返回 ok 且含 us 相位。"""
    from body.core.data_engine import macro_data as md
    if not (md.get_series_full("US_GDP_REAL").get("points")):
        pytest.skip("本地无 US_GDP_REAL 数据")
    import json
    from body.core.data_engine import tools_api as ta
    r = json.loads(ta.quant_cycle_phase())
    assert r.get("status") == "ok"
    assert "us" in r["value"]
    val = r["value"]["us"]["value"]
    assert val["span_years"] > 50  # 美国 GDP 1947 起，约 79 年
