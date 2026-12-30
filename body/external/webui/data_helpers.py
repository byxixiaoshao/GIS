#!/usr/bin/env python3
"""webapp 数据读取助手：从 SQLite 读新闻/事件（纯逻辑，不依赖 Streamlit）。

从原 ui.py 提取（deps.py 依赖这些函数；Streamlit 已删除，FastAPI 不再需要 ui.py）。
只依赖 sqlite3 + news_engine.DB_PATH，无 UI 框架耦合。
"""
import sqlite3
import sys
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # noqa: F841 (保留供兼容，实际未用)
# 注意：不把 body/external 插入 sys.path（body/external/mcp 会遮蔽真正 mcp 库，
# 导致 `from mcp.server.fastmcp import FastMCP` 失败）。用 body.* 绝对路径即可。

from body.intel.news.engine import DB_PATH  # noqa: E402


def load_events(limit=200):
    """读取高影响事件（magnitude>5 且 core_event 非空）。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            "SELECT core_event, affected_assets, direction, magnitude, reasoning, "
            "created_at FROM analysis WHERE core_event IS NOT NULL "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,)).fetchall()
    finally:
        conn.close()


# D 改造：区间/相关性/可信度等新维度（仅展示用；前 6 列与 load_events 一致，
# 便于复用现有方向/影响度统计逻辑）。老事件（迁移前）新列为 NULL。
HORIZON_LABELS = {
    "day_0": "当日", "day_1_3": "次日~3日", "week_1": "1周",
    "month_1": "1月", "quarter_1": "1季",
}


def load_events_full(limit=200):
    """高影响事件 + 影响区间/相关性/可信度等新维度（D 展示）。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            "SELECT core_event, affected_assets, direction, magnitude, reasoning, "
            "created_at, impact_horizon, horizon_days, relevance, confidence, "
            "decay_profile, event_category "
            "FROM analysis WHERE core_event IS NOT NULL "
            "ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()


def load_news(limit=200, hours=None):
    """从 SQLite 读取最新新闻；hours 给定时只取近 N 小时（本地口径窗口）。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        if hours:
            return conn.execute(
                "SELECT title, url, source, timestamp, tone_score "
                "FROM news WHERE timestamp >= datetime('now', 'localtime', ?) "
                "ORDER BY timestamp DESC, id DESC LIMIT ?",
                ("-%d hours" % int(hours), limit)).fetchall()
        return conn.execute(
            "SELECT title, url, source, timestamp, tone_score "
            "FROM news ORDER BY timestamp DESC, id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()


def news_count(hours=24):
    """近 N 小时新闻总数（不受 load_news 的 limit 截断影响）。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM news "
            "WHERE timestamp >= datetime('now', 'localtime', ?)",
            ("-%d hours" % int(hours),)).fetchone()[0]
    finally:
        conn.close()
