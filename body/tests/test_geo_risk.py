"""地缘风险指数（率值化重设计）的离线 pytest 用例。

覆盖：
- 时间窗用发布时间 timestamp（入库时间 created_at 因批量导入会失效）；
- 同事件去重（多源报道同标题簇计 1 事件）；
- 词权重（war/军演 > 制裁 > 冲突；warning 不误判 war）；
- 单源贡献封顶（≤ 加权强度 40%，防单一源刷量主导）；
- 率值化区分度（15 条与 71 条分值不同且不封顶 100）；
- 空窗口 / 库缺失的容错。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/test_geo_risk.py -v
"""
import datetime
import os
import sys
import sqlite3

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "..", "finance_macro"))

import body.core.data_engine.core_engine as ce

# 关键词命中样本（标题归一化后前 40 字互不相同，保证去重后为独立事件）
_WAR_TITLES = ["US warns war risk rises across the middle east %d" % i for i in range(71)]
_CONFLICT_TITLE = "中东冲突持续升级，多国呼吁停火"
_SANCTION_TITLE = "美国财政部宣布新一轮对俄制裁"
_DRILL_TITLE = "多国举行联合军演，地区局势紧张"


def _mkdb(path, rows):
    """rows: list of (title, hours_ago, source)。按发布时间写入 news 表。"""
    c = sqlite3.connect(path)
    c.execute("DROP TABLE IF EXISTS news")
    c.execute("CREATE TABLE news ("
              "title TEXT, timestamp TEXT, source TEXT, created_at TEXT)")
    now = datetime.datetime.now()
    for title, hours_ago, source in rows:
        ts = (now - datetime.timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("INSERT INTO news VALUES (?,?,?,?)", (title, ts, source, ts))
    c.commit()
    c.close()


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "news.db")


def test_geo_weight_ordering():
    """词权重：war/军演 > 制裁 > 冲突；warning 不误判 war。"""
    assert ce._geo_weight("war in gaza") > ce._geo_weight("new sanctions on iran") \
        > ce._geo_weight("regional conflict escalates")
    assert ce._geo_weight("联合军演开始") == 1.0
    assert ce._geo_weight("a warning about prices") == 0.0   # warning 不含 war 边界
    assert ce._geo_weight("无风险词汇标题") == 0.0


def test_geo_weight_max_not_sum():
    """命中多词取最大权重，不叠加。"""
    assert ce._geo_weight("war and sanctions both hit") == 1.0


def test_geo_cluster_key_normalize():
    """去重簇键归一化（去符号、转小写、截断 40 字）。"""
    assert ce._geo_cluster_key("【美国】对俄制裁！") == ce._geo_cluster_key("美国对俄制裁")


def test_window_uses_timestamp(db):
    """时间窗按发布时间 timestamp 过滤（created_at 全同也不受影响）。"""
    _mkdb(db, [(_CONFLICT_TITLE, 2, "新浪财经 7x24"),
               (_SANCTION_TITLE, 30, "金十快讯")])
    d = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    assert d["hits"] == 1 and d["total"] == 1


def test_dedup_same_event(db):
    """同一事件多源报道计 1 个事件（hits 计原始条数，events 计簇数）。"""
    _mkdb(db, [(_CONFLICT_TITLE, 1, "源A"),
               (_CONFLICT_TITLE, 1, "源B"),
               (_SANCTION_TITLE, 1, "源C")])
    d = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    assert d["hits"] == 3 and d["events"] == 2


def test_source_cap(db):
    """单源贡献不超过加权强度 40%（防单一源刷量主导）。"""
    _mkdb(db, [(_WAR_TITLES[i], 1, "新浪财经 7x24") for i in range(30)])
    d = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    assert d["weight"] <= d["events"] * 1.0 * ce.GEO_SOURCE_CAP + 1e-6


def test_rate_vs_event_distinction(db):
    """率值化区分度：15 条与 71 条分值不同，且 71 条不封顶 100。"""
    _mkdb(db, [(_WAR_TITLES[i], 1, "源%d" % (i % 8)) for i in range(71)])
    d71 = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    _mkdb(db, [(_WAR_TITLES[i], 1, "源%d" % (i % 8)) for i in range(15)])
    d15 = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    assert 0 < d15["score"] < d71["score"] < 100


def test_empty_window(db):
    """窗口无新闻：window_empty=True 且 score=0（是没数据而非风险低）。"""
    _mkdb(db, [])
    d = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    assert d["score"] == 0 and d["window_empty"] is True


def test_db_missing(tmp_path):
    """库缺失：容错返回 error，不抛出。"""
    d = ce.calculate_geopolitical_risk(hours=24, db_path=str(tmp_path / "nope.db"))
    assert d["score"] == 0 and "error" in d


def test_score_parts_present(db):
    """返回带可解释分量（rate/event 分数与源贡献）。"""
    _mkdb(db, [(_CONFLICT_TITLE, 1, "源A"), (_SANCTION_TITLE, 1, "源B")])
    d = ce.calculate_geopolitical_risk(hours=24, db_path=db)
    assert set(d["score_parts"]) == {"rate", "event"}
    assert d["total"] == 2 and d["rate"] == 1.0
    assert d["source_breakdown"] and 0 < d["score"] < 100