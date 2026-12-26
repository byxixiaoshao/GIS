"""policy域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：PolicyAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records, _detect_event_type)

import json


class PolicyAgent(BaseSubAgent):
    """宏观政策专岗：只负责宏观政策查询，从标题/正文模糊匹配，不直连数据库。

    工具边界：仅可调 get_latest_policies / search_policy，两函数均返回干净 JSON。
    """
    role = ("全球宏观政策分析师：必须区分地域（US 美联储 / CN 中国 / EU 欧洲央行 / "
            "JP 日本央行 / HK 香港），并推演跨国政策分化对汇率与全球资产的影响。"
            "在解读任何宏观经济数据或货币政策时，你绝对不能只看数据绝对值的好坏。"
            "你必须区分：符合预期、超预期、不及预期。"
            "判断依据必须是 get_market_consensus 返回的真值；无真值时声明「未获取一致预期，按绝对值解读」，"
            "不得凭训练记忆猜测市场预期。"
            "当宏观事件结果符合或接近市场一致预期，且事件前资产已呈现单边趋势时，"
            "必须触发「利空/利多出尽」的反转逻辑。drift_shift 应向相反方向偏移。"
            "你现在拥有 CME FedWatch 的加息概率真值（如加息25bp概率94.6%），以及宏观日历的实际值/预期值。"
            "若 FedWatch 加息概率已超 90% 且事件落地符合预期（完全计价/Price-in），即使宏观日历显示利空，"
            "也必须触发「利空出尽」反转，event_shock.drift_shift 应向相反方向（小幅正）偏移。")
    tools = ["get_latest_policies", "search_policy", "get_macro_indicators",
             "get_global_liquidity", "quant_real_rate",
             "get_market_consensus", "quant_expectation_gap",
             "get_cme_fedwatch_consensus"]
    emits_event_shock = True

    def gather(self, instruction):
        """采集政策搜索 + 四地区最新政策 + 宏观指标 + 实际利率 + 预期差/FedWatch 真值。"""
        text = str(instruction or "").strip()
        data = {"policy_search": None, "by_region": {}, "macro": None,
                "real_rate": None}
        # 优先按指令关键词模糊匹配标题/正文；命中则直接用
        if text:
            hit = self._allowed("search_policy")(text, limit=10)
            data["policy_search"] = json.loads(hit)
        # 按地域分桶拉取最新政策，供全球视角的分化推演（美联储 vs 欧洲央行 vs 日本央行 vs 中国）
        for region in ("CN", "US", "EU", "JP"):
            try:
                data["by_region"][region] = json.loads(
                    self._allowed("get_latest_policies")(region=region, limit=4))
            except Exception as e:
                data["by_region"][region] = {"error": str(e)}
        # 分区域宏观指标（政策频次 + 美国利率/美元代理），供政策松紧对比
        try:
            data["macro"] = json.loads(
                self._allowed("get_macro_indicators")("all"))
        except Exception as e:
            data["macro"] = {"error": str(e)}
        # 费雪实际利率（黄金定价锚）：需名义利率 + CPI 两个真值；
        # 缺任一则 fail-closed 跳过，绝不估算（当前无 CPI 源时保持诚实 blocked）
        data["real_rate"] = self._real_rate()
        # 预期差引擎（§二/§四）：指令含宏观事件 → 一致预期真值（typed 判定）+ 映射；
        # 任一真值缺失 blocked（防幻觉，不 LLM 填补）；数值由 quant_expectation_gap 决定
        et = _detect_event_type(text)
        if et:
            try:
                data["consensus"] = json.loads(
                    self._allowed("get_market_consensus")(et))
            except Exception as e:
                data["consensus"] = {"status": "blocked", "reason": str(e)}
            if data["consensus"].get("status") == "ok":
                try:
                    data["expectation_gap"] = json.loads(
                        self._allowed("quant_expectation_gap")(
                            data["consensus"].get("consensus_gap")))
                except Exception as e:
                    data["expectation_gap"] = {"status": "blocked", "reason": str(e)}
            # CME FedWatch（FOMC 专用真值，§九）：加息概率 + 降级宏观日历判 gap，独立于 news 环
            if et == "fomc":
                try:
                    data["fedwatch"] = json.loads(
                        self._allowed("get_cme_fedwatch_consensus")())
                except Exception as e:
                    data["fedwatch"] = {"status": "blocked", "reason": str(e)}
        return data

    def _real_rate(self):
        """费雪实际利率（黄金定价锚）：
        1) 优先 FRED 结构化数据（macro_data.get_real_rate：DFII10 TIPS 直接给出，
           或名义 10Y − 盈亏平衡通胀推算）；
        2) 无结构化数据时回退旧路径：get_global_liquidity 的 ^IRX 名义利率 +
           get_macro_indicators 的 CPI 同比；缺任一真值 fail-closed，绝不估算。"""
        try:
            from body.core.data_engine import macro_data
            rr = macro_data.get_real_rate()
            if rr.get("real_rate") is not None:
                v = rr["real_rate"] / 100.0
                return {"status": "ok",
                        "value": {"exact": str(round(v, 6)), "float": v},
                        "detail": {"formula": rr.get("method"),
                                   "date": rr.get("date"),
                                   "nominal_pct": rr.get("nominal"),
                                   "breakeven_pct": rr.get("breakeven")}}
        except Exception:
            pass
        try:
            liq = json.loads(self._allowed("get_global_liquidity")())
            nom = None
            for it in liq.get("items") or []:
                if it.get("symbol") == "^IRX" and it.get("level") is not None:
                    nom = it["level"]
                    break
            cpi = None
            try:
                us = json.loads(self._allowed("get_macro_indicators")("US"))
                cpi = us.get("cpi_yoy") if isinstance(us, dict) else None
            except Exception:
                cpi = None
            if nom is None or cpi is None:
                missing = []
                if nom is None:
                    missing.append("名义利率(^IRX)")
                if cpi is None:
                    missing.append("CPI")
                return {"status": "blocked",
                        "reason": "实际利率需名义利率与 CPI 两个真值，当前缺 %s（不估算）"
                                  % "、".join(missing)}
            r = json.loads(self._allowed("quant_real_rate")(nom / 100.0, cpi))
            self._record_quant("quant_real_rate",
                               {"nominal": nom / 100.0, "cpi": cpi}, r)
            return r
        except Exception as e:
            return {"status": "blocked", "reason": str(e)}


