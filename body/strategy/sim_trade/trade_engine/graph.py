"""模拟交易引擎 · graph 模块（trade_engine/ 包拆分，行为零改动）。"""

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta


log = logging.getLogger("trade_engine")

def _pkg():
    """经包查找：测试 monkeypatch te.X 时调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.trade_engine as _t
    return _t


def save_experience_graph(event_title, graph_json):
    """保存经验微图（模拟盘复盘）。graph_json 可为 dict 或 JSON 字符串。

    校验失败（非法 JSON / 缺字段）→ blocked invalid_graph:<原因>，不写入、不静默。
    成功 → {"status":"ok","id":...}。仅 ReflectionAgent / 每日复盘 / 决策链调用。
    """
    if not (event_title and isinstance(event_title, str) and event_title.strip()):
        return {'status': 'blocked', 'reason': 'invalid_graph:缺少 event_title'}
    if isinstance(graph_json, str):
        try:
            graph = json.loads(graph_json)
        except Exception as e:
            return {'status': 'blocked', 'reason': 'invalid_graph:graph_json 非法 JSON: %s' % e}
    elif isinstance(graph_json, dict):
        graph = graph_json
    else:
        return {'status': 'blocked', 'reason': 'invalid_graph:graph_json 必须为对象或 JSON 字符串'}
    err = _validate_graph(graph)
    if err:
        return {'status': 'blocked', 'reason': 'invalid_graph:%s' % err}
    conn = _pkg()._conn()
    try:
        cur = conn.execute('INSERT INTO experience_graphs(event_title, graph_json, created_at) VALUES(?,?,?)', (event_title, json.dumps(graph, ensure_ascii=False), _pkg()._now()))
        conn.commit()
        return {'status': 'ok', 'id': cur.lastrowid}
    finally:
        conn.close()

def get_relevant_graphs(keyword, limit=10):
    """按关键词检索经验微图（大小写不敏感，event_title / graph_json LIKE）。

    空关键词 → blocked；无命中 → {"status":"ok","graphs":[]}（不编造图谱）。
    按 created_at 倒序返回 [{id,event_title,graph_json,created_at}]。
    """
    if not (keyword and isinstance(keyword, str) and keyword.strip()):
        return {'status': 'blocked', 'reason': 'invalid_keyword'}
    try:
        limit = int(limit or 10)
    except Exception:
        limit = 10
    if limit < 1:
        limit = 10
    like = '%' + keyword.strip() + '%'
    conn = _pkg()._conn()
    try:
        rows = conn.execute('SELECT id,event_title,graph_json,created_at FROM experience_graphs WHERE event_title LIKE ? OR graph_json LIKE ? COLLATE NOCASE ORDER BY created_at DESC, id DESC LIMIT ?', (like, like, limit)).fetchall()
        graphs = [{'id': r['id'], 'event_title': r['event_title'], 'graph_json': r['graph_json'], 'created_at': r['created_at']} for r in rows]
        return {'status': 'ok', 'graphs': graphs}
    finally:
        conn.close()

def list_experience_graphs(limit=50):
    """最近经验图谱（只读，无关键词过滤）：供 /trade-journal 页面与每日复盘日期判断。"""
    try:
        limit = int(limit or 50)
    except Exception:
        limit = 50
    if limit < 1:
        limit = 50
    conn = _pkg()._conn()
    try:
        rows = conn.execute('SELECT id,event_title,graph_json,created_at FROM experience_graphs ORDER BY created_at DESC, id DESC LIMIT ?', (limit,)).fetchall()
        return {'status': 'ok', 'graphs': [{'id': r['id'], 'event_title': r['event_title'], 'graph_json': r['graph_json'], 'created_at': r['created_at']} for r in rows]}
    finally:
        conn.close()

def _validate_graph(graph):
    """校验微图 JSON 结构（typed code，fail-closed）。合法返回 None，非法返回原因字符串。"""
    if not isinstance(graph, dict):
        return 'graph 必须为 JSON 对象'
    if not (graph.get('trigger_event') and isinstance(graph.get('trigger_event'), str)):
        return '缺少非空 trigger_event'
    chain = graph.get('transmission_chain')
    if not isinstance(chain, list) or not chain:
        return 'transmission_chain 必须为非空列表'
    for i, item in enumerate(chain):
        if not isinstance(item, dict):
            return 'transmission_chain[%d] 必须为对象' % i
        if not (item.get('node') and item.get('relation') and item.get('target')):
            return 'transmission_chain[%d] 需含 node/relation/target' % i
    if not (graph.get('core_lesson') and isinstance(graph.get('core_lesson'), str)):
        return '缺少非空 core_lesson'
    return None

__all__ = ['save_experience_graph', 'get_relevant_graphs', 'list_experience_graphs', '_validate_graph']
