#!/usr/bin/env python3
"""就业拓展（2026-12）离线单测：国际序列注册、Eurostat 稀疏解析、多国过滤、akshare NaN 跳过。

跑法：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_employment_extension.py -q
真实抓取不在此覆盖（_http_get / akshare 一律 mock）。
"""
import os
import sys
import types

import pandas as pd
import pytest

_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _MON)

from body.core.data_engine import macro_data as md  # noqa: E402


# ---------- 注册断言 ----------

def test_fred_ids_include_international_employment():
    """FRED_IDS 应含 6 条国际就业序列（实测可达），sid 映射正确。"""
    assert md.FRED_IDS["LRHUTTTTDEM156S"] == ("DE_UNRATE", "德国失业率", "%")
    assert md.FRED_IDS["LRHUTTTTFRM156S"] == ("FR_UNRATE", "法国失业率", "%")
    assert md.FRED_IDS["LRHUTTTTJPM156S"] == ("JP_UNRATE", "日本失业率", "%")
    assert md.FRED_IDS["LRHUTTTTGBM156S"] == ("GB_UNRATE", "英国失业率", "%")
    assert md.FRED_IDS["LRHUTTTTKRM156S"] == ("KR_UNRATE", "韩国失业率", "%")
    assert md.FRED_IDS["LFACTTTTJPM647S"] == ("JP_EMPLOY", "日本就业人数", "人")


def test_employment_ids_grouping_and_regions():
    """EMPLOYMENT_IDS 覆盖 11 个地区分组，地区码用于面板切换。"""
    regions = {reg for _, _, reg in md.EMPLOYMENT_IDS.values()}
    assert regions == {"US", "CN", "DE", "FR", "EU", "JP", "GB", "KR", "AU", "CA", "HK"}
    # 美国/中国原 8+4 口径保留
    assert md.EMPLOYMENT_IDS["US_U6RATE"][2] == "US"
    assert md.EMPLOYMENT_IDS["CN_UNEMP_NONLOCAL"][2] == "CN"
    assert md.EMPLOYMENT_IDS["EU_UNRATE"] == ("欧元区失业率", "%", "EU")
    assert md.EMPLOYMENT_IDS["JP_EMPLOY"] == ("日本就业人数", "人", "JP")


# ---------- 入库/查询（临时库） ----------

@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "tools.db"
    monkeypatch.setattr(md, "DB_PATH", str(db))
    return str(db)


def _fake_http(payload_json=None):
    def fake(url, timeout=md.HTTP_TIMEOUT):
        r = types.SimpleNamespace()
        r.text = ""
        r.json = lambda: payload_json if payload_json is not None else {}
        return r
    return fake


def test_employment_snapshot_multi_country_filter(tmp_db):
    """get_employment_snapshot 按国家过滤；非法值回退 US。"""
    conn = md.get_conn()
    md._upsert_series(conn, [
        ("DE_UNRATE", "2026-09-01", 4.1, "德国失业率", "%"),
        ("US_UNRATE", "2026-09-01", 4.0, "美国失业率", "%"),
        ("CN_UNEMP", "2026-09-01", 5.1, "中国失业率", "%"),
    ], "t")
    de = md.get_employment_snapshot("de")
    assert [e["sid"] for e in de] == ["DE_UNRATE"]
    us = md.get_employment_snapshot("us")
    assert "US_UNRATE" in [e["sid"] for e in us]
    assert "CN_UNEMP" not in [e["sid"] for e in us]
    # 非法地区码回退 US（不返回空）
    assert any(e["sid"] == "US_UNRATE" for e in md.get_employment_snapshot("xx"))
    # spark 为升序数值列表
    assert de[0]["spark"] == [4.1]


def test_ingest_eurostat_sparse_value_dict(tmp_db, monkeypatch):
    """Eurostat value 为稀疏 dict（key=time 位置），反查日期正确入库。"""
    payload = {
        "dimension": {"time": {"category": {"index": {"2026-09": 0, "2026-10": 1}}}},
        "value": {"0": 6.5, "1": 6.6},
    }
    monkeypatch.setattr(md, "_http_get", _fake_http(payload_json=payload))
    n = md.ingest_eurostat_unemployment()
    assert n == 2
    r = md.get_macro_series("EU_UNRATE", days=400)
    assert r["points"] == [["2026-09-01", 6.5], ["2026-10-01", 6.6]]


def test_ingest_eurostat_empty_value_fail_closed(tmp_db, monkeypatch):
    """value 缺失（空 dict）→ 入库 0 点，不抛错。"""
    payload = {"dimension": {"time": {"category": {"index": {"2026-10": 0}}}}, "value": {}}
    monkeypatch.setattr(md, "_http_get", _fake_http(payload_json=payload))
    assert md.ingest_eurostat_unemployment() == 0


def test_ingest_ak_unemployment_nan_skip(tmp_db, monkeypatch):
    """akshare 失业率接口：现值 NaN 跳过，日期按中文年月归一入库。"""
    if md.ak is None:
        pytest.skip("akshare 未安装")
    df = pd.DataFrame({
        "时间": ["2026年09月", "2026年10月", "2026年11月"],
        "前值": [4.7, 4.8, 4.8],
        "现值": [4.8, 4.86, float("nan")],
        "发布日期": ["2026-10-20", "2026-11-19", "2026-12-17"],
    })
    fake_ak = types.SimpleNamespace(macro_australia_unemployment_rate=lambda: df)
    monkeypatch.setattr(md, "ak", fake_ak)
    n = md._ingest_ak_unemployment(
        "macro_australia_unemployment_rate", "AU_UNRATE", "澳大利亚失业率", "AK:unemployment_au")
    assert n == 2  # NaN 现值被剔除
    r = md.get_macro_series("AU_UNRATE", days=400)
    assert r["points"] == [["2026-09-01", 4.8], ["2026-10-01", 4.86]]
