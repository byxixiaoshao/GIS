"""agriculture域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：AgricultureAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

import json


class AgricultureAgent(BaseSubAgent):
    """农业情报：全球农产品行情 + 食品价格压力 + 美国NASS发布 + 农业政策 + 农业新闻。"""
    role = ("农业情报分析师：跟踪全球农产品（大豆/玉米/小麦/豆粕/豆油/棉花/菜籽）行情、"
            "美国NASS供需发布、中国农业农村部政策与农业新闻，评估食品价格压力与种植/天气风险。")
    tools = ["get_commodities", "search_news"]

    def gather(self, instruction):
        """采集农产品行情 + NASS/农业农村部/USDA 基本面/作物事实真值。"""
        out = {}
        try:
            comm = json.loads(self._allowed("get_commodities")())
            agri_keys = ("soybean", "corn", "wheat", "soymeal", "soyoil", "cotton", "rapeseed")
            out["commodities"] = {"items": {k: comm.get(k) for k in agri_keys if comm.get(k)}}
        except Exception as e:
            out["commodities"] = {"error": str(e)}
        try:
            from body.core.crawler import agriculture_data as ad
            out["nass"] = ad.nass_releases(limit=8)
            out["moa"] = ad.moa_agri_news(limit=8)
            out["fund"] = ad.usda_fundamentals(limit=8)
            out["crop_facts"] = ad.usda_crop_facts()
        except Exception as e:
            out["agri"] = {"error": str(e)}
        return out

    def _rule_summary(self, data):
        """从农产品价格 + 报告计数拼规则摘要。"""
        items = ((data or {}).get("commodities") or {}).get("items") or {}
        parts = []
        for k, label in (("soybean", "大豆"), ("corn", "玉米"), ("wheat", "小麦"),
                         ("soymeal", "豆粕"), ("soyoil", "豆油"), ("cotton", "棉花")):
            it = items.get(k) or {}
            if it.get("price") is not None:
                parts.append("%s %s（%+.2f%%）" % (label, it["price"], it.get("change_pct") or 0.0))
        nass = (data or {}).get("nass") or {}
        n = len(nass.get("items") or []) if nass.get("status") == "ok" else 0
        moa = (data or {}).get("moa") or {}
        m = len(moa.get("items") or []) if moa.get("status") == "ok" else 0
        fund = (data or {}).get("fund") or {}
        f = len(fund.get("items") or []) if fund.get("status") == "ok" else 0
        ftypes = []
        for it in (fund.get("items") or [])[:4]:
            t = it.get("type") or ""
            if t and t not in ftypes:
                ftypes.append(t)
        head = "USDA基本面报告 %d 条（%s）" % (f, "/".join(ftypes)) if f else "USDA基本面暂不可用"
        cf = (data or {}).get("crop_facts") or {}
        cfparts = []
        for it in (cf.get("items") or []):
            c = it.get("crop") or ""
            p = it.get("production_2026")
            if p is not None:
                cfparts.append("%s 产量 %s" % (c.split(",")[0], p))
        if cfparts:
            head += "；" + ";".join(cfparts[:3])
        tail = "NASS发布 %d 条；农业政策 %d 条" % (n, m)
        return "[%s] 农业：%s。%s。%s。" % (self.name, head,
                                         ";".join(parts) if parts else "暂无行情", tail)


