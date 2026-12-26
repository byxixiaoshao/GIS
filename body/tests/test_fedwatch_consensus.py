# -*- coding: utf-8 -*-
"""CME FedWatch 接入（§九）的离线 pytest 用例。

验收（§9.5）：
- 缓存命中返回（无网络请求，二次不抓 CME）；
- price_in_pct ≈ hike_25bp_pct；
- 抓取失败（403/超时）→ 降级宏观日历（wscn_macro 判 gap）；
- Price-in（hike>90% + meet）→ 强制反转 + 三段式 + 利空出尽；
- fail-closed：抓取与降级全失败 → blocked（不 LLM 填补）。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_fedwatch_consensus.py -v
"""
import json

import pytest

from body.scheduler import agent_tree as at
from body.core.data_engine import tools_api as t


def _clear_cache():
    conn = t.get_conn("shared")
    try:
        conn.execute("DELETE FROM cache WHERE key=?", (t._FEDWATCH_CACHE_KEY,))
        conn.commit()
    finally:
        conn.close()


def test_fedwatch_cache_hit_no_network(monkeypatch):
    """§9.5：缓存命中直接返回（绝不请求 CME）。"""
    _clear_cache()
    t._consensus_cache_set(t._FEDWATCH_CACHE_KEY,
                           {"status": "ok", "source": "fedwatch",
                            "hike_25bp_pct": 74.6, "hold_pct": 25.4,
                            "next_meeting_date": "27 1月 2027"})
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: (_ for _ in ()).throw(RuntimeError("缓存命中不应抓取 CME")))
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "ok" and r["source"] == "fedwatch"
    assert r["hike_25bp_pct"] == 74.6
    assert "_cache_ts" in r


def test_fedwatch_pricein_equals_hike(monkeypatch):
    """§9.5：price_in_pct ≈ hike_25bp_pct（首次出站成功时）。"""
    _clear_cache()
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: {"next_meeting_date": "27 1月 2027", "hike_25bp_pct": 92.5,
                                 "hold_pct": 6.0, "current_target": "400-425",
                                 "data_as_of": "9 12月 2026"})
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "ok" and r["source"] == "fedwatch"
    assert abs(r["price_in_pct"] - r["hike_25bp_pct"]) < 1e-9
    assert r["hike_25bp_pct"] == 92.5
    assert r["next_meeting_date"] == "27 1月 2027"


def test_fedwatch_fallback_on_fetch_fail(monkeypatch):
    """§9.5.3：抓取失败（403/超时）→ 降级宏观日历（wscn_macro 判 gap，fail-safe）。"""
    _clear_cache()
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: (_ for _ in ()).throw(RuntimeError("403 Forbidden")))
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "ok", "expected_value": 4.125,
                                          "actual_value": 4.125, "consensus_gap": "meet",
                                          "title": "FOMC利率决策(下限)、FOMC利率决策(上限)"})
    # 降级不请求 CME；只走宏观日历
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "ok" and r["source"] == "wscn_macro"
    assert r["consensus_gap"] == "meet" and r["fallback"] == "fedwatch_unavailable"
    assert r["expected_value"] == 4.125 and r["actual_value"] == 4.125


def test_fedwatch_fail_closed_all_fail(monkeypatch):
    """§9.5：抓取与降级全失败 → blocked（绝不 LLM 填补）。"""
    _clear_cache()
    monkeypatch.setattr(t, "_fetch_cme_fedwatch_raw",
                        lambda: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(t, "_consensus_from_macro",
                        lambda rule, et: {"status": "blocked", "reason": "宏观日历不可得"})
    monkeypatch.setattr("body.core.data_engine.macro_data.get_macro_calendar",
                        lambda *a, **k: {"events": []})
    r = json.loads(t.get_cme_fedwatch_consensus())
    assert r["status"] == "blocked" and "均不可得" in r["reason"]


