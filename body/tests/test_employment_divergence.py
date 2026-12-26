# -*- coding: utf-8 -*-
"""就业分歧解读（#6/#11）测试：CCSA vs ICSA 方向分歧，方向以持续申请(CCSA)为准。

细则用例：①CCSA↑+ICSA↓→softening_early+"软化早期信号"；②双下行→tightening；③双上行→mixed（不武断）；
数据不足→fail-closed（mixed + 标注）；非美国→不适用。全部用内存库真值驱动，不估算。
"""
import sqlite3

from body.core.data_engine import macro_data as md


def _mem_db(icsa, ccsa):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE macro_series (series_id TEXT, date TEXT, value REAL)")
    for d, v in icsa:
        conn.execute("INSERT INTO macro_series VALUES ('US_ICSA',?,?)", (d, v))
    for d, v in ccsa:
        conn.execute("INSERT INTO macro_series VALUES ('US_CCSA',?,?)", (d, v))
    conn.commit()
    return conn


def _patch(monkeypatch, icsa, ccsa):
    monkeypatch.setattr(md, "get_conn", lambda: _mem_db(icsa, ccsa))


# 每序列两项：(较新 date, value), (较旧 date, value)；查询 ORDER BY date DESC 取最近两点环比
ICSA_DOWN = [("2026-12-01", 180000.0), ("2026-11-24", 200000.0)]
ICSA_UP = [("2026-12-01", 200000.0), ("2026-11-24", 180000.0)]
CCSA_DOWN = [("2026-12-01", 1700000.0), ("2026-11-24", 1800000.0)]
CCSA_UP = [("2026-12-01", 1900000.0), ("2026-11-24", 1800000.0)]


def test_softening_early_ccsa_up_icsa_down(monkeypatch):
    _patch(monkeypatch, ICSA_DOWN, CCSA_UP)
    d = md.get_employment_divergence("us")
    assert d["divergence"] == "softening_early"
    assert d["ccsa_direction"] == "up"
    assert d["icsa_direction"] == "down"
    assert "软化早期信号" in d["direction_note"]
    # 铁律：CCSA 上行时禁止报「韧性尚存」
    assert "韧性尚存" not in d["direction_note"]
    assert d["data_insufficient"] is False


def test_tightening_both_down(monkeypatch):
    _patch(monkeypatch, ICSA_DOWN, CCSA_DOWN)
    d = md.get_employment_divergence("us")
    assert d["divergence"] == "tightening"
    assert "双下行" in d["direction_note"]


def test_both_up_mixed_no_forced_label(monkeypatch):
    _patch(monkeypatch, ICSA_UP, CCSA_UP)
    d = md.get_employment_divergence("us")
    # 双上行不武断贴 softening_early/tightening 标签
    assert d["divergence"] == "mixed"
    assert d["divergence"] != "tightening"
    assert d["divergence"] != "softening_early"


def test_insufficient_data_fail_closed(monkeypatch):
    _patch(monkeypatch, [("2026-12-01", 180000.0)], CCSA_UP)  # ICSA 仅 1 点
    d = md.get_employment_divergence("us")
    assert d["data_insufficient"] is True
    assert d["divergence"] == "mixed"
    assert "数据不足" in d["direction_note"]


def test_non_us_not_applicable(monkeypatch):
    _patch(monkeypatch, ICSA_DOWN, CCSA_UP)
    d = md.get_employment_divergence("jp")
    assert d["data_insufficient"] is True
    assert d["divergence"] == "mixed"
