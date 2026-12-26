"""macro域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：NarrativeAgent, MacroAgent, MacroCycleAgent, IndustryAgent, LiquidityAgent, VolatilityAgent, SupplyDemandAgent。

冗余合并（2026-12-24 重构）：全球流动性专岗已并入流动性因子 Agent（流动性分析保留）；
事件雷达专岗已并入 geo 域事件因子 Agent（事件统计保留）。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared import agent_base as _ab
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

import json
import body.core.data_engine.core_engine as ce  # noqa: E402  san（与 agent_tree 同源）


class NarrativeAgent(BaseSubAgent):
    """长周期叙事分析师：太空经济 / 绿化经济 / 生物科技与长寿。

    监控驱动长期资本开支的结构性叙事热度，牵引资金流向研判；
    数值（热度计数）来自 search_news 真值，不估算。
    """
    role = ("长周期叙事与资本流向分析师：跟踪太空经济、绿化经济（碳中和/电网）、"
            "生物科技与长寿三大结构性叙事，研判长期资本开支与资金迁移方向。")
    tools = ["search_news"]

    NARRATIVE_KEYWORDS = {
        "太空经济": ["太空", "卫星", "航天", "火箭", "轨道", "低轨", "商业航天"],
        "绿化经济": ["碳中和", "电网", "光伏", "风电", "储能", "气候", "新能源", "碳交易"],
        "生物科技与长寿": ["创新药", "临床试验", "基因", "长寿", "生物医药",
                          "AI制药", "mRNA", "医药研发"],
    }

    def gather(self, instruction):
        """检索三大叙事关键词命中计数与样本（search_news 真值，不估算）。"""
        counts, sampled = {}, []
        for theme, kws in self.NARRATIVE_KEYWORDS.items():
            try:
                data = json.loads(self._allowed("search_news")(
                    keywords=" ".join(kws[:3]), limit=20))
            except Exception as e:
                counts[theme] = 0
                sampled.append("· [%s] 检索失败：%s" % (theme, e))
                continue
            counts[theme] = data.get("count", 0)
            for it in (data.get("news") or [])[:2]:
                sampled.append("· [%s] %s" % (theme, it.get("title", "")))
        total = sum(counts.values())
        top = max(counts, key=counts.get) if any(counts.values()) else "无"
        parts = ["长周期叙事热度（近库命中共 %d 条）：" % total
                 + "、".join("%s=%d" % (k, v) for k, v in counts.items())
                 + "；当前最强叙事：%s。" % top]
        parts += sampled[:6]
        parts.append("提示：叙事热度反映长期资本开支与资金迁移方向，仅供研判参考，"
                     "不构成投资建议；计数为工具真值，未做估算。")
        return {"narrative_counts": counts, "samples": sampled[:6],
                "summary_text": "\n".join(parts)}

    def summarize(self, instruction, data):
        """在确定性热度摘要上加 LLM 通俗研判（禁止编造数字）；LLM 不可用退回 base。"""
        # 叙事 Agent 直接用确定性热度摘要，避免 LLM 二次加工丢真值；
        # LLM 可用时在其上补一句通俗研判，仍禁止编造数字。
        base = data.get("summary_text") if isinstance(data, dict) else str(data)
        text = _ab._chat(
            "你是%s。只依据给定叙事热度真值，用中文 2-3 句通俗研判长期资金方向，"
            "禁止编造数字、不给投资建议。\n\n" % ce.sanitize_news(self.role)
            + SENSITIVE_IRON_RULE,
            "用户问题：%s\n叙事热度数据：\n%s"
            % (ce.sanitize_news(instruction), ce.sanitize_news(_clean(base))),)
        return (text.strip() + "\n" + base) if text else base


# ================= 宏观因子层 Agent（SKILL.md §1 七因子，净增 6 个） =================


class MacroAgent(BaseSubAgent):
    """宏观数据因子：CPI/PPI/PMI/利率/社融/LPR 等真实序列（来自 macro_data），
    判断经济周期阶段（美林时钟）与通胀趋势。数值全为工具真值，不估算。
    """
    role = ("宏观数据因子分析师：结合 CPI/PPI/PMI/社融/M2/利率/LPR 等真实宏观序列，"
            "判断经济周期阶段（复苏/过热/滞胀/衰退）与通胀趋势。"
            "在解读任何宏观经济数据或货币政策时，你绝对不能只看数据绝对值的好坏。"
            "你必须区分：符合预期、超预期、不及预期。"
            "判断依据必须是 get_market_consensus 返回的真值；无真值时声明「未获取一致预期，按绝对值解读」，"
            "不得凭训练记忆猜测市场预期。")
    tools = ["get_macro_snapshot", "get_macro_indicators", "get_global_liquidity"]

    def gather(self, instruction):
        """采集宏观快照 + 指标真值（get_macro_snapshot/get_macro_indicators）。"""
        out = {"macro_snapshot": None, "macro_indicators": None}
        try:
            out["macro_snapshot"] = json.loads(self._allowed("get_macro_snapshot")())
        except Exception as e:
            out["macro_snapshot"] = {"error": str(e)}
        try:
            out["macro_indicators"] = json.loads(
                self._allowed("get_macro_indicators")("all"))
        except Exception as e:
            out["macro_indicators"] = {"error": str(e)}
        return out

    def _rule_summary(self, data):
        """从宏观快照提取关键序列最新值 + 实际利率，拼规则摘要。"""
        snap = (data or {}).get("macro_snapshot") or {}
        series = snap.get("series") or {}
        parts = []
        # 优先提取对周期判断关键的几个序列最新值
        for sid, label in (("CPI_YOY_US", "美CPI同比"), ("PCE_YOY_US", "美PCE同比"),
                           ("CN_CPI_YOY", "中CPI同比"), ("CN_PPI_YOY", "中PPI同比"),
                           ("CN_PMI_MFG", "中PMI制造"), ("CN_M2_YOY", "中M2同比"),
                           ("LPR_1Y", "LPR1Y"), ("DFII10", "美实际利率")):
            s = series.get(sid)
            pts = (s or {}).get("points") or []
            if pts:
                parts.append("%s %s" % (label, pts[-1][1]))
        rr = snap.get("real_rate") or {}
        if rr.get("real_rate") is not None:
            parts.append("实际利率 %s%%" % rr["real_rate"])
        base = (";".join(parts) if parts else "（暂无宏观序列真值）")
        return "[%s] 宏观数据：%s。" % (self.name, base)



class MacroCycleAgent(BaseSubAgent):
    """长周期共振：康波/基钦/朱格拉/库兹涅茨/达利欧/普林格多层叠加 + 历史节点宏观状态。
    相位值/共振强度/节点状态由 cycle_calc typed code 算；LLM 只做定性推演与节点状态解读。"""
    role = ("长周期共振分析师：综合康波/基钦/朱格拉/库兹涅茨/达利欧/普林格多层周期相位，"
            "判断未来大级别拐点与共振方向（复苏/过热/滞胀/衰退）。"
            "相位值、共振强度、历史节点宏观状态全部来自 quant_cycle_phase 返回的 typed code 真值；"
            "你只做定性推演与节点状态解读，绝不计算、绝不编造周期日期或指数。")
    tools = ["quant_cycle_phase"]

    def gather(self, instruction):
        """采集多周期相位真值（quant_cycle_phase，typed code 计算）。"""
        out = {}
        try:
            res = json.loads(self._allowed("quant_cycle_phase")())
            self._record_quant("quant_cycle_phase", {"economies": ["us", "eu", "jp"]}, res)
            out["cycle_phase"] = res
        except Exception as e:
            out["cycle_phase"] = {"error": str(e)}
        return out

    def _rule_summary(self, data):
        """从周期相位真值拼共振摘要；非 ok 返回 reason/error。"""
        res = (data or {}).get("cycle_phase") or {}
        if res.get("status") != "ok":
            return "[%s] 周期相位：%s" % (self.name,
                   res.get("reason") or res.get("error") or "无数据")
        parts = []
        for eid, v in res["value"].items():
            val = v.get("value") or {}
            rv = (val.get("resonance") or {}).get("value") or {}
            parts.append("%s %s(强度%s)" % (val.get("name"), rv.get("kind"),
                                            rv.get("strength")))
        return "[%s] 长周期共振：%s。" % (self.name,
               ";".join(parts) if parts else "暂无周期数据")



class IndustryAgent(BaseSubAgent):
    """实体经济因子：非农/PMI/就业/GDP/景气相关新闻 + 宏观序列，判断实体景气。"""
    role = ("实体经济因子分析师：监控非农、PMI、就业、GDP、景气度等实体经济信号，"
            "判断增长动能。数值取工具真值，不估算。")
    tools = ["search_news", "get_macro_snapshot"]

    def gather(self, instruction):
        """采集实体新闻 + PMI 真值（search_news/get_macro_snapshot）。"""
        out = {}
        try:
            r = json.loads(self._allowed("search_news")(
                keywords="非农 PMI GDP 就业 景气 经济增长", limit=8))
            out["industry_news"] = r.get("news") or []
        except Exception as e:
            out["industry_news"] = [{"error": str(e)}]
        try:
            snap = json.loads(self._allowed("get_macro_snapshot")())
            series = snap.get("series") or {}
            out["pmi"] = [series.get(sid) for sid in ("CN_PMI_MFG", "CN_PMI_NONMFG")
                           if series.get(sid)]
        except Exception as e:
            out["pmi"] = [{"error": str(e)}]
        return out

    def _rule_summary(self, data):
        """从实体新闻 + PMI 序列拼规则摘要。"""
        parts = []
        news = (data or {}).get("industry_news") or []
        if news:
            parts.append("实体新闻 %d 条：%s" % (len(news),
                          news[0].get("title", "")[:40] if isinstance(news[0], dict) else str(news[0])))
        for p in (data or {}).get("pmi") or []:
            pts = p.get("points") or []
            if pts:
                parts.append("%s %s" % (p.get("name", "PMI"), pts[-1][1]))
        return "[%s] 实体经济：%s。" % (self.name, ";".join(parts) if parts else "暂无实体数据")



class LiquidityAgent(BaseSubAgent):
    """流动性因子：美元指数/美债收益率/比特币/黄金期货风险偏好 + 资金流（北向/两融）。

    冗余合并（2026-12-24）：原全球流动性专岗 Agent（美元指数、美债
    各期限收益率 2Y/10Y/30Y、比特币与黄金期货，判断流动性松紧与风险偏好）已并入本类，
    其 get_global_liquidity 取数与 risk-on/risk-off 研判职责由本类 gather/_rule_summary 承接。
    """
    role = ("流动性因子分析师：美元指数、美债收益率曲线、比特币、黄金期货等跨资产"
            "风险偏好代理，判断 risk-on / risk-off 与流动性松紧；"
            "并覆盖原全球流动性专岗职责（各期限美债收益率/风险偏好传导推演）。")
    tools = ["get_global_liquidity", "get_macro_indicators", "get_event_tag_counts"]

    def gather(self, instruction):
        """采集流动性 + 事件计数真值（get_global_liquidity/get_event_tag_counts）。"""
        out = {}
        try:
            out["liquidity"] = json.loads(self._allowed("get_global_liquidity")())
        except Exception as e:
            out["liquidity"] = {"error": str(e)}
        try:
            out["events"] = json.loads(self._allowed("get_event_tag_counts")(24))
        except Exception as e:
            out["events"] = {"error": str(e)}
        return out

    def _rule_summary(self, data):
        """从流动性 items + 风险偏好拼规则摘要。"""
        liq = (data or {}).get("liquidity") or {}
        items = liq.get("items") or []
        parts = []
        for it in items:
            if it.get("level") is not None:
                parts.append("%s %s（%s）" % (it["name"], it["level"],
                              it.get("source", "")))
        app = liq.get("risk_appetite")
        return "[%s] 流动性：%s；风险偏好=%s。" % (self.name,
               ";".join(parts) if parts else "（无流动性真值）", app or "未知")



class VolatilityAgent(BaseSubAgent):
    """波动率因子：CBOE VIX 真实序列 + 事件热度，判断恐慌/贪婪与市场波动。"""
    role = ("波动率因子分析师：用 CBOE VIX 真实序列与事件热度判断恐慌/贪婪情绪，"
            "评估市场波动与避险需求。")
    tools = ["get_volatility", "get_event_tag_counts", "quant_vix_percentile"]

    def gather(self, instruction):
        """采集 VIX 真值 + 事件计数 + VIX 历史分位（typed code 计算）。"""
        out = {}
        try:
            out["volatility"] = json.loads(self._allowed("get_volatility")())
        except Exception as e:
            out["volatility"] = {"error": str(e)}
        try:
            out["events"] = json.loads(self._allowed("get_event_tag_counts")(24))
        except Exception as e:
            out["events"] = {"error": str(e)}
        # 确定性计算：VIX 历史分位（恐慌程度），Agent 只提交序列，typed code 算
        out["vix_percentile"] = self._vix_pct()
        return out

    def _vix_pct(self):
        """取近 120 日 VIX 序列交给 quant_calc 算分位；样本不足/零方差则 blocked。"""
        try:
            from body.core.data_engine import macro_data
            ser = macro_data.get_macro_series("VIX", days=120)
            pts = ser.get("points") or []
            vals = [p[1] for p in pts if p[1] is not None]
            if len(vals) < 2:
                return {"status": "blocked", "reason": "VIX 历史样本不足(%d)" % len(vals)}
            res = json.loads(self._allowed("quant_vix_percentile")(vals, window=120))
            self._record_quant("quant_vix_percentile", {"len": len(vals)}, res)
            return res
        except Exception as e:
            return {"status": "blocked", "reason": str(e)}

    def _rule_summary(self, data):
        """从 VIX 值/来源 + 历史分位拼规则摘要。"""
        vol = (data or {}).get("volatility") or {}
        pct = (data or {}).get("vix_percentile") or {}
        pct_txt = ""
        if pct.get("status") == "ok" and pct.get("value"):
            pct_txt = "，VIX 历史分位 %.1f%%（近120日区间 %s~%s）" % (
                pct["value"].get("float") or 0.0,
                pct["value"].get("range", ["?", "?"])[0],
                pct["value"].get("range", ["?", "?"])[1])
        elif pct.get("status") == "blocked":
            pct_txt = "（分位不可算：%s）" % pct.get("reason")
        if vol.get("vix") is not None:
            return "[%s] VIX=%.2f（%+.2f%%），来源 %s%s。" % (self.name,
                   vol["vix"], vol.get("vix_change_pct") or 0.0, vol.get("source"), pct_txt)
        return "[%s] 波动率：%s" % (self.name, vol.get("note") or "（暂无VIX真值）")



class SupplyDemandAgent(BaseSubAgent):
    """供需因子：大宗商品（原油/铜）+ 贵金属供需相关新闻，判断实物供需与去美元化。"""
    role = ("供需因子分析师：跟踪原油、铜等大宗商品与贵金属供需、矿产与实物金、"
            "去美元化信号，判断资源品供需格局。")
    tools = ["get_commodities", "search_news", "search_asset"]

    def gather(self, instruction):
        """采集商品 + 供需新闻真值（get_commodities/search_news）。"""
        out = {}
        try:
            out["commodities"] = json.loads(self._allowed("get_commodities")())
        except Exception as e:
            out["commodities"] = {"error": str(e)}
        try:
            r = json.loads(self._allowed("search_news")(
                keywords="原油 铜 供应 矿产 供需 去美元化 实物金", limit=8))
            out["supply_news"] = r.get("news") or []
        except Exception as e:
            out["supply_news"] = [{"error": str(e)}]
        return out

    def _rule_summary(self, data):
        """从原油/铜价 + 供需新闻数拼规则摘要。"""
        parts = []
        comm = (data or {}).get("commodities") or {}
        for key, label in (("crude_oil", "原油"), ("copper", "铜")):
            c = comm.get(key) or {}
            if c.get("price") is not None:
                parts.append("%s %s（%+.2f%%）" % (label, c["price"],
                              c.get("change_pct") or 0.0))
        news = (data or {}).get("supply_news") or []
        if news:
            parts.append("供需新闻 %d 条" % len(news))
        return "[%s] 供需：%s。" % (self.name, ";".join(parts) if parts else "暂无供需数据")


