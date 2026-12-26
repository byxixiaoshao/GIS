#!/usr/bin/env python3
"""macro_data 离线单测：解析函数 + 入库/查询（mock HTTP，不联网）。

跑法：pytest monitor/tests/test_macro_data.py -q
真实抓取不在此覆盖（_http_get 一律 mock）；实测以 __main__ 直跑为准。
"""
import datetime
import os
import sys
import types

import pandas as pd
import pytest

_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _MON)

from body.core.data_engine import macro_data as md  # noqa: E402


# ---------- 解析函数 ----------

def test_parse_fred_csv_basic_and_missing():
    text = ("observation_date,DFII10\n"
            "2026-12-01,1.85\n"
            "2026-12-02,.\n"
            "2026-12-03,1.92\n")
    assert md._parse_fred_csv(text, 10) == [
        ("2026-12-01", 1.85), ("2026-12-02", None), ("2026-12-03", 1.92)]


def test_parse_fred_csv_max_rows_tail():
    text = "observation_date,X\n" + "".join(
        "2020-01-%02d,%d\n" % (d, d) for d in range(1, 11))
    out = md._parse_fred_csv(text, 5)
    assert len(out) == 5 and out[-1] == ("2020-01-10", 10)


def test_parse_vix_csv_filter_and_bad_rows():
    since = datetime.date(2026, 12, 1)
    text = ("DATE,OPEN,HIGH,LOW,CLOSE\n"
            "12/1/2026,27,28,26,27.5\n"
            "badrow\n"
            "12/2/2026,27.5,28,27,27.1\n"
            "11/1/2026,20,21,19,20.5\n")
    assert md._parse_vix_csv(text, since) == [
        ("2026-12-01", 27.5), ("2026-12-02", 27.1)]


def test_month_to_date_forms():
    assert md._month_to_date("2026年10月") == "2026-10-01"
    assert md._month_to_date("2026年10月份") == "2026-10-01"
    assert md._month_to_date("202604") == "2026-04-01"
    assert md._month_to_date("") is None
    assert md._month_to_date("abc") is None


# ---------- 入库/查询（临时库） ----------

@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "tools.db"
    monkeypatch.setattr(md, "DB_PATH", str(db))
    return str(db)


def _fake_http(payload_text=None, payload_json=None):
    """构造 _http_get 的替身（带 .text/.json）。"""
    def fake(url, timeout=md.HTTP_TIMEOUT):
        r = types.SimpleNamespace()
        r.text = payload_text if payload_text is not None else ""
        r.json = lambda: payload_json if payload_json is not None else {}
        return r
    return fake


def test_upsert_series_idempotent_and_value_filter(tmp_db):
    conn = md.get_conn()
    n1 = md._upsert_series(conn, [("S", "2026-01-01", 1.0, "n", "%")], "t")
    n2 = md._upsert_series(conn, [("S", "2026-01-01", 2.0, "n", "%")], "t")
    n3 = md._upsert_series(conn, [("S", "2026-01-02", None, "n", "%")], "t")
    assert (n1, n2, n3) == (1, 1, 0)  # 幂等 + NaN 剔除
    assert md.get_macro_series("S", days=400)["points"] == [["2026-01-01", 2.0]]


def test_get_macro_series_window_and_empty(tmp_db):
    conn = md.get_conn()
    md._upsert_series(conn, [
        ("S", "2025-01-01", 1.0, "n", "%"),
        ("S", "2026-12-01", 2.0, "n", "%")], "t")
    r = md.get_macro_series("S", days=30)
    assert r["points"] == [["2026-12-01", 2.0]]
    assert md.get_macro_series("NOPE", days=30).get("error") == "无数据"


def test_get_real_rate_dfii10_priority(tmp_db):
    conn = md.get_conn()
    today = datetime.date.today()
    md._upsert_series(conn, [
        ("DFII10", today.isoformat(), 1.9, "实际利率", "%"),
        ("T10YIE", today.isoformat(), 2.1, "盈亏平衡", "%"),
        ("DGS10", today.isoformat(), 4.0, "名义", "%")], "t")
    rr = md.get_real_rate()
    assert rr["real_rate"] == 1.9 and rr["method"] == "DFII10(TIPS直接)"


def test_get_real_rate_stale_dfii10_falls_back_to_diff(tmp_db):
    conn = md.get_conn()
    stale = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
    md._upsert_series(conn, [
        ("DFII10", stale, 9.9, "旧实际利率", "%"),
        ("T10YIE", datetime.date.today().isoformat(), 2.1, "盈亏平衡", "%"),
        ("DGS10", datetime.date.today().isoformat(), 4.0, "名义", "%")], "t")
    rr = md.get_real_rate()
    assert rr["real_rate"] == pytest.approx(1.9)  # 4.0 - 2.1
    assert rr["method"] == "名义10Y−盈亏平衡通胀"


def test_get_real_rate_empty_fail_closed(tmp_db):
    rr = md.get_real_rate()
    assert rr["real_rate"] is None and "缺" in rr["reason"]


def test_ingest_fred_mock(tmp_db, monkeypatch):
    fred_csv = ("observation_date,CPIAUCSL\n" + "".join(
        "%04d-%02d-01,%d\n" % (2025 + (m - 1) // 12, (m - 1) % 12 + 1, 100 + m)
        for m in range(1, 26)))
    monkeypatch.setattr(md, "_http_get", _fake_http(payload_text=fred_csv))
    n = md.ingest_fred(ids=["CPIAUCSL"], max_rows=100)
    assert n > 0
    pts = md.get_macro_series("CPI_IDX_US", days=4000, limit=100)["points"]
    yoy = md.get_macro_series("CPI_YOY_US", days=4000, limit=100)["points"]
    assert pts and yoy  # 指数 + 同比双序列都落库


def test_ingest_vix_mock(tmp_db, monkeypatch):
    d = datetime.date.today().strftime("%m/%d/%Y")
    monkeypatch.setattr(
        md, "_http_get", _fake_http(payload_text="DATE,OPEN,HIGH,LOW,CLOSE\n%s,27,28,26,27.5\n" % d))
    n = md.ingest_vix(days=7)
    assert n == 1 and md.get_macro_series("VIX", days=7)["points"][0][1] == 27.5


def test_ingest_macro_calendar_mock(tmp_db, monkeypatch):
    # 事件日期动态生成（明天，UTC），避免硬编码日期滑出 get_macro_calendar 的窗口
    _d = (datetime.datetime.now() + datetime.timedelta(days=1)
          ).strftime("%Y-%m-%dT08:30:00+00:00")
    cal = [{"title": "US CPI", "country": "USD", "impact": "high",
            "date": _d, "forecast": "0.2%", "previous": "0.1%"},
           {"title": "", "country": "EUR", "impact": "low", "date": _d},
           {"title": "X", "country": "EUR", "impact": "low", "date": "not-a-date"}]
    monkeypatch.setattr(md, "_http_get", _fake_http(payload_json=cal))
    assert md.ingest_macro_calendar() == 1  # 只有完整条目入库
    ev = md.get_macro_calendar(days=30)["events"]
    assert len(ev) == 1 and ev[0]["title"] == "US CPI" and ev[0]["impact"] == "high"
    # 重跑幂等
    monkeypatch.setattr(md, "_http_get", _fake_http(payload_json=cal))
    assert md.ingest_macro_calendar() == 0


def test_ingest_employment_mock(tmp_db, monkeypatch):
    df = pd.DataFrame([
        {"date": 202610, "item": "全国城镇调查失业率 ", "value": 5.1},
        {"date": 202610, "item": "全国城镇25—59岁劳动力失业率 ", "value": 4.4},
        {"date": 202610, "item": "全国城镇本地户籍劳动力失业率 ", "value": 5.0},
        {"date": 202610, "item": "全国城镇外来户籍劳动力失业率 ", "value": 4.9},
        {"date": 202609, "item": "全国城镇调查失业率 ", "value": 5.2},
        {"date": 202609, "item": "其他口径 ", "value": 9.9},
    ])
    monkeypatch.setattr(md, "ak", types.SimpleNamespace(
        macro_china_urban_unemployment=lambda: df,
        # BUG-7：补 3 国际失业率函数（空 df）——否则 ingest_employment 循环 3 源
        # getattr(ak, fn) 抛 AttributeError，记录 error 到真实 source_health 表（污染）。
        macro_australia_unemployment_rate=lambda: pd.DataFrame(
            columns=["时间", "前值", "现值", "发布日期"]),
        macro_canada_unemployment_rate=lambda: pd.DataFrame(
            columns=["时间", "前值", "现值", "发布日期"]),
        macro_china_hk_unemployment_rate=lambda: pd.DataFrame(
            columns=["时间", "前值", "现值", "发布日期"])))
    assert md.ingest_employment() == 5  # 4 个口径全入库（item 尾随空格/长破折号归一化），未知口径剔除
    pts = md.get_macro_series("CN_UNEMP", days=4000)["points"]
    assert pts == [["2026-09-01", 5.2], ["2026-10-01", 5.1]]
    assert md.get_macro_series("CN_UNEMP_2559", days=4000)["points"] == [["2026-10-01", 4.4]]
    emp = md.get_employment_snapshot("cn")
    assert [e["sid"] for e in emp][:2] == ["CN_UNEMP", "CN_UNEMP_2559"]
    assert emp[0]["spark"] == [5.2, 5.1]
    assert md.get_employment_snapshot("us") == []  # 临时库无美国数据


def test_snapshot_shape(tmp_db):
    conn = md.get_conn()
    md._upsert_series(conn, [("VIX", "2026-12-01", 23.0, "VIX", "点")], "t")
    snap = md.get_macro_snapshot()
    assert set(snap) == {"series", "employment", "real_rate", "calendar_next",
                        "updated_at"}
    assert snap["series"]["VIX"]["latest"] == 23.0
    assert "prev" not in snap["series"]["VIX"]  # 单点无前值键


def test_wscn_items_mock(monkeypatch):
    payload = {"data": {"items": [
        {"title": "美联储降息", "uri": "https://x/1", "display_time": 1765000000},
        {"content_text": "黄金突破历史新高。后续内容", "display_time": None},
        {"title": "", "content_text": ""},
    ]}}
    monkeypatch.setattr(md, "_http_get", _fake_http(payload_json=payload))
    items = md.wscn_items(10)
    assert len(items) == 2
    assert items[0]["title"] == "美联储降息" and items[0]["source"] == "华尔街见闻"
    assert items[1]["title"] == "黄金突破历史新高"  # content_text 首句兜底
