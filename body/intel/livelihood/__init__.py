"""intel/livelihood — 民生域（中国民生：失业率/CPI/收入/社零/食品价格）。"""
from .mcp import livelihood, register_mcp
from .module import fetch_livelihood, fetch_livelihood_ingest

__all__ = ["livelihood", "register_mcp", "fetch_livelihood", "fetch_livelihood_ingest"]
