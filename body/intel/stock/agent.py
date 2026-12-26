"""stock域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：StockFundAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

from body.core.data_engine import tools_api as tools  # noqa: E402
import json
import re


class StockFundAgent(BaseSubAgent):
    role = ("全球股票与基金行情分析师：覆盖 A股、美股，并结合港股、日股等亚太及"
            "欧洲市场表现，分析全球资金流向。")
    tools = ["search_asset", "get_global_markets", "get_recent_history",
             "get_gold_nasdaq_closes", "quant_corr_30d", "quant_rsi"]

    def gather(self, instruction):
        """抽取指令标的逐个查询 + 全球核心指数 + 黄金纳指相关性/纳指RSI（typed code）。"""
        # 从自然语言指令中抽取提及的标的（代码/名称），逐个查询；
        # 抽不到时把整句交给 search_asset 兜底。
        codes = self._extract_assets(instruction)
        if not codes:
            codes = [instruction]
        results = []
        for c in codes[:5]:  # 最多查 5 个标的，避免过载
            hit = self._allowed("search_asset")(c)
            if hit.get("found"):
                results.append(hit)
        # 全球核心指数（恒生/日经/富时/DAX）+ 港股核心标的，供亚太/全球资金流判断
        try:
            global_mkt = json.loads(self._allowed("get_global_markets")())
        except Exception as e:
            global_mkt = {"error": str(e)}
        out = {"assets": results, "matched": codes, "global_markets": global_mkt}
        # 跨资产联动：黄金 vs 纳指ETF 30 日相关性 + 纳指 RSI 动量
        # （确定性计算，值来自 quant_calc；样本/方差不足时 fail-closed 返回 blocked）
        out["cross_asset"] = self._cross_asset()
        return out

    def _cross_asset(self):
        """黄金/纳指 30 日相关性 + 纳指 RSI；数据不足则 fail-closed。

        T34：统一走 get_gold_nasdaq_closes（yfinance→新浪回退链），不等长由
        rolling_corr_30d 尾部截断对齐（T6 已支持），不再因交易日不齐全 blocked。
        """
        res = {"corr_gold_nasdaq": None, "nasdaq_rsi": None}
        try:
            r = json.loads(self._allowed("get_gold_nasdaq_closes")())
            if r.get("status") != "ok":
                res["corr_gold_nasdaq"] = {"status": "blocked",
                                           "reason": r.get("reason") or "历史样本不足"}
                return res
            gold_a, nas_a = r["gold"], r["nasdaq"]
            c = json.loads(self._allowed("quant_corr_30d")(gold_a, nas_a))
            self._record_quant("quant_corr_30d",
                               {"gold_len": len(gold_a),
                                "nasdaq_len": len(nas_a)}, c)
            res["corr_gold_nasdaq"] = c
            if len(nas_a) >= 15:
                rr = json.loads(self._allowed("quant_rsi")(nas_a))
                self._record_quant("quant_rsi", {"len": len(nas_a)}, rr)
                res["nasdaq_rsi"] = rr
        except Exception as e:
            res["corr_gold_nasdaq"] = res["corr_gold_nasdaq"] or {
                "status": "blocked", "reason": str(e)}
        return res

    @staticmethod
    def _extract_assets(instruction):
        """用 stocks/funds 表的代码与名称反查指令，返回命中的标的标识。"""
        text = str(instruction or "")
        if not text:
            return []
        conn = tools.get_conn()
        found = []
        try:
            # 美股代码（大写字母 1-5 位）直接按词匹配
            for tok in re.findall(r"\b[A-Z]{1,5}\b", text):
                row = conn.execute("SELECT symbol FROM stocks WHERE symbol=?",
                                   (tok,)).fetchone()
                if row and row["symbol"] not in found:
                    found.append(row["symbol"])
            # 名称子串匹配（基金/ETF/中文名），取较长优先
            for table, col in (("stocks", "name"), ("funds", "name")):
                for (nm,) in conn.execute(f"SELECT {col} FROM {table}"):
                    if nm and len(nm) >= 2 and nm in text and nm not in found:
                        found.append(nm)
        finally:
            conn.close()
        return found[:5]


