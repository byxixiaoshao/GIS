"""情报慢源落库 + 服务重启 DB 加载兜底（2026-12-17 增）。

验证：fetch_ai_models / fetch_tech_frontier / get_tech_sector_data 抓取成功后
写 tools.db cache 表（snap_ 前缀）快照；内存缓存清空（模拟服务重启）后从 DB
快照加载立即可用（不 blocked）；无快照 + 网络失败仍 fail-closed blocked。
全部网络源打桩，离线可跑。
"""
import os
import sys
import sqlite3

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import body.core.data_engine.core_engine as ce
from body.core.data_engine import tools_api as ta


def _clean_snap(*keys):
    db = os.path.join(ce.ROOT, "data", "tools.db")
    try:
        conn = sqlite3.connect(db, timeout=10)
        try:
            q = ",".join("?" * len(keys))
            conn.execute("DELETE FROM cache WHERE key IN (%s)" % q, list(keys))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    _clean_snap("snap_ai_models", "snap_tech_frontier", "snap_tech_sector")


def test_snapshot_roundtrip():
    v = {"status": "ok", "count": 1, "x": [1, 2, 3]}
    ce._save_snapshot("ai_models", v)
    snap = ce._load_snapshot("ai_models")
    assert snap is not None
    assert snap["value"]["status"] == "ok"
    assert snap["value"]["x"] == [1, 2, 3]


def _patch_ai_sources(monkeypatch, ok=True):
    """打桩 ai_models 五个数据源；ok=False 时全部返回空（网络失败）。"""
    if ok:
        monkeypatch.setattr(ce, "_fetch_openrouter_benchmarks",
                            lambda: [{"model": "M1", "org": "o1", "ai_index": 10}])
        monkeypatch.setattr(ce, "_fetch_ugi",
                            lambda: [{"test": "2026-12-01", "model": "M1", "ai_index": 10}])
        monkeypatch.setattr(ce, "_fetch_aa",
                            lambda: [{"model": "M1", "ai_index": 10}])
        monkeypatch.setattr(ce, "_fetch_lmarena",
                            lambda: [{"model": "M1", "date": "2026-12-01", "elo": 1000}])
    else:
        for fn in ("_fetch_openrouter_benchmarks", "_fetch_ugi", "_fetch_aa", "_fetch_lmarena"):
            monkeypatch.setattr(ce, fn, lambda: [])
    monkeypatch.setattr(ce, "_fetch_llm_stats", lambda: None)
    monkeypatch.setattr(ce, "_fetch_model_news", lambda: [])


def test_fetch_ai_models_restart_from_db(monkeypatch):
    _patch_ai_sources(monkeypatch, ok=True)
    # 首次抓取成功 + 落库
    out1 = ce.fetch_ai_models(refresh=True)
    assert out1["status"] == "ok"
    assert ce._load_snapshot("ai_models") is not None
    # 模拟服务重启：清空内存缓存
    ce._AI_MODELS_CACHE.update({"ts": 0.0, "data": None})
    # 网络源全部失败（验证走 DB 快照而非重新网络）
    _patch_ai_sources(monkeypatch, ok=False)
    out2 = ce.fetch_ai_models()
    assert out2["status"] == "ok"  # 从 DB 快照返回，不 blocked
    assert out2["count"] == out1["count"]


def test_fetch_ai_models_blocked_when_no_snap(monkeypatch):
    _clean_snap("snap_ai_models")
    ce._AI_MODELS_CACHE.update({"ts": 0.0, "data": None})
    _patch_ai_sources(monkeypatch, ok=False)
    out = ce.fetch_ai_models(refresh=True)  # 强制网络，全失败，无快照
    assert out["status"] == "blocked"  # fail-closed 保留


def _patch_tech_sources(monkeypatch, ok=True):
    monkeypatch.setattr(ce, "_arxiv_papers", lambda q, n: [{"title": "t", "id": "1"}] if ok else [])
    monkeypatch.setattr(ce, "_fetch_chip_news", lambda n: [{"title": "cn"}] if ok else [])

    class _Resp:
        status_code = 200

        def json(self):
            return {"items": [{"full_name": "r", "html_url": "u",
                               "description": "d", "stargazers_count": 1,
                               "language": "py"}]} if ok else {"items": []}

    monkeypatch.setattr(ce, "creq", type("_C", (), {"get": lambda *a, **k: _Resp()})())


def test_fetch_tech_frontier_restart_from_db(monkeypatch):
    _patch_tech_sources(monkeypatch, ok=True)
    out1 = ce.fetch_tech_frontier(refresh=True, papers=3, repos=3)
    assert out1["status"] == "ok"
    assert ce._load_snapshot("tech_frontier") is not None
    ce._TECH_CACHE.update({"ts": 0.0, "data": None})
    _patch_tech_sources(monkeypatch, ok=False)
    out2 = ce.fetch_tech_frontier(papers=3, repos=3)
    assert out2["status"] == "ok"  # DB 快照兜底
    assert out2["as_of"] == out1["as_of"]


def test_fetch_tech_frontier_blocked_when_no_snap(monkeypatch):
    _clean_snap("snap_tech_frontier")
    ce._TECH_CACHE.update({"ts": 0.0, "data": None})
    _patch_tech_sources(monkeypatch, ok=False)
    out = ce.fetch_tech_frontier(refresh=True, papers=3, repos=3)
    assert out["status"] == "blocked"  # fail-closed 保留


def _patch_tech_sector(monkeypatch, ok=True):
    def _yf(syms):
        if not ok:
            raise Exception("yf down")
        return {s: {"last": 100.0, "prev": 99.0} for s in syms}

    monkeypatch.setattr(ta, "_yf_batch", _yf)
    monkeypatch.setattr(ta, "_sina_us_quote", lambda s: None)


def test_tech_sector_restart_from_db(monkeypatch):
    _patch_tech_sector(monkeypatch, ok=True)
    out1 = ta.get_tech_sector_data()
    assert "tech_giants" in out1
    assert ce._load_snapshot("tech_sector") is not None
    # 网络失败：应走 DB 快照（返回结构，不抛）
    _patch_tech_sector(monkeypatch, ok=False)
    out2 = ta.get_tech_sector_data()
    assert "tech_giants" in out2 and "tech_etfs" in out2
