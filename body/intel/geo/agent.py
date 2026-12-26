"""geo域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：WarNewsAgent, EventAgent, CrossAssetAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records)

import json


class WarNewsAgent(BaseSubAgent):
    role = "战争与地缘政治分析师"
    tools = ["search_news", "get_latest_news"]
    emits_event_shock = True

    def gather(self, instruction):
        """检索战争/地缘相关新闻（search_news 优先，回退 get_latest_news）。"""
        r = self._allowed("search_news")(instruction, limit=10)
        if not r["news"]:
            r = self._allowed("get_latest_news")(limit=10, category="战争")
        return r



class EventAgent(BaseSubAgent):
    """事件因子：按时间窗统计事件主题分布，识别高影响事件与突发黑天鹅信号。

    冗余合并（2026-12-24）：原事件雷达专岗 Agent（统计近 N 小时事件标签
    （地缘/科技/资源/金融）与地域分布、识别主导事件主题）已并入本类，其时间窗
    自适应解析（_match_hours）与事件统计职责由本类 gather/_rule_summary 承接。
    """
    role = ("事件因子分析师：按可调时间窗统计事件主题（金融/科技/战争/资源）分布，"
            "识别主导事件与高影响事件，评估突发黑天鹅风险；"
            "并覆盖原事件雷达专岗职责（事件标签/地域分布、短期主导事件主题识别）。")
    tools = ["get_event_tag_counts", "get_latest_news"]

    # 默认事件扫描时间窗（小时，来自原事件雷达专岗）
    WINDOW_HOURS = 24

    def gather(self, instruction):
        """采集近 N 小时事件主题分布（时间窗自适应）+ 最新新闻真值。"""
        out = {}
        hours = self._match_hours(instruction)
        try:
            out["event_tags"] = json.loads(self._allowed("get_event_tag_counts")(hours))
        except Exception as e:
            out["event_tags"] = {"error": str(e)}
        try:
            r = json.loads(self._allowed("get_latest_news")(limit=10))
            out["latest_news"] = r.get("news") if isinstance(r, dict) else r
        except Exception as e:
            out["latest_news"] = [{"error": str(e)}]
        return out

    @classmethod
    def _match_hours(cls, instruction):
        """从指令解析「近 N 小时/天」时间窗；无匹配返回默认 WINDOW_HOURS。"""
        import re as _re
        text = str(instruction or "")
        m = _re.search(r"(\d+)\s*(小时|天|日)", text)
        if not m:
            return cls.WINDOW_HOURS
        n = int(m.group(1))
        return n * 24 if m.group(2) in ("天", "日") else n

    def _rule_summary(self, data):
        """从事件 tag_counts 拼主导主题 + 分布摘要。"""
        et = (data or {}).get("event_tags") or {}
        counts = et.get("tag_counts") or {}
        if counts:
            top = max(counts, key=counts.get)
            return "[%s] 事件主题：近%sh 共 %d 条，主导=%s（%d 条）；%s。" % (
                self.name, et.get("window_hours", 24), et.get("total", 0),
                top, counts[top], "、".join("%s=%d" % (k, v) for k, v in counts.items()))
        return "[%s] 事件因子：暂无事件统计。" % self.name



class CrossAssetAgent(BaseSubAgent):
    """跨资产策略师：全球流动性 + 事件流动性 + 股市/黄金，找相关性异常与逻辑背离。"""
    role = ("跨资产策略师：观察全球流动性、事件流动性、股市、黄金、基金，"
            "找出相关性异常或逻辑背离。")
    tools = ["get_global_liquidity", "get_volatility", "get_event_tag_counts",
             "get_global_markets", "search_asset", "get_recent_history",
             "get_gold_nasdaq_closes", "quant_corr_30d"]

    def gather(self, instruction):
        """采集流动性/波动/事件/市场真值 + 黄金纳指相关性 + 规则 A/B/C（typed code）。"""
        out = {}
        for key, fn, arg in (("liquidity", "get_global_liquidity", None),
                             ("volatility", "get_volatility", None),
                             ("events", "get_event_tag_counts", 24),
                             ("markets", "get_global_markets", None)):
            try:
                out[key] = json.loads(self._allowed(fn)(arg) if arg is not None
                                     else self._allowed(fn)())
            except Exception as e:
                out[key] = {"error": str(e)}
        # 确定性计算：黄金/纳指相关性 + 规则 A/B/C 触发（typed code，非 LLM）
        out["corr"] = self._corr_gold_nasdaq()
        out["rules"] = self._eval_rules(out)
        return out

    def _corr_gold_nasdaq(self):
        """黄金(GC=F)/纳指ETF(QQQ) 30 日相关性（T34：统一回退链；不足则 fail-closed）。"""
        res = {"corr_gold_nasdaq": None}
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
        except Exception as e:
            res["corr_gold_nasdaq"] = res["corr_gold_nasdaq"] or {
                "status": "blocked", "reason": str(e)}
        return res

    def _eval_rules(self, data):
        """规则 A/B/C 确定性判定（typed code，非 LLM；单一来源 relationship.py）。"""
        from body.core.crawler import relationship
        liq = (data or {}).get("liquidity") or {}
        vol = (data or {}).get("volatility") or {}
        ev = (data or {}).get("events") or {}
        mk = (data or {}).get("markets") or {}
        return relationship.eval_cross_asset_rules(liq, vol, ev, mk)

    def _rule_summary(self, data):
        """从规则触发 + 相关性 + 关键资产涨跌拼跨资产摘要。"""
        r = (data or {}).get("rules") or {}
        corr = (data or {}).get("corr") or {}
        cc = corr.get("corr_gold_nasdaq") or {}
        cc_txt = ""
        if cc.get("status") == "ok" and cc.get("value") is not None:
            v = cc["value"]
            cc_txt = "，黄金/纳指30日相关 %.2f" % (v if isinstance(v, (int, float)) else 0.0)
        elif cc.get("status") == "blocked":
            cc_txt = "（相关性不可算：%s）" % cc.get("reason", "样本不足")
        flags = []
        if r.get("rule_a"):
            flags.append("A·流动性收紧")
        if r.get("rule_b"):
            flags.append("B·避险升温")
        if r.get("rule_c"):
            flags.append("C·【红色警告】美元+黄金+美股同涨")
        return ("[%s] 跨资产规则触发：%s%s。DXY %s / 10Y %s / 黄金 %s / 标普 %s / VIX %s。"
                % (self.name, "；".join(flags) if flags else "无（未触发）",
                   cc_txt, r.get("dxy_chg"), r.get("tnx_chg"),
                   r.get("gold_chg"), r.get("spx_chg"), r.get("vix_chg")))


# ================= 调度中枢（顶层） =================

# 指令关键词 → 需唤醒的子 Agent（用于 LLM 不可用时的规则化路由兜底）
ROUTE_RULES = [
    ("StockFundAgent", ["nvda", "英伟达", "特斯拉", "苹果", "微软", "股票", "股价",
                        "基金", "etf", "涨", "跌", "行情", "指数", "沪深", "纳斯达克",
                        "港股", "恒生", "小米", "美团", "日经", "日股", "富时", "dax",
                        "全球", "资金流向", "外资"]),
    ("TechNewsAgent", ["科技", "芯片", "半导体", "ai", "人工智能", "英伟达", "微软",
                       "苹果", "谷歌", "大模型", "算力"]),
    # 科技产业与算力（新增）：算力/产业突破→资本流动/跷跷板推演
    ("TechInnovationAgent", ["算力", "科技突破", "科技产业", "科技股", "半导体",
                             "芯片", "英伟达", "nvidia", "台积电", "tsmc",
                             "openai", "chatgpt", "大模型", "人工智能", "ai",
                             "突破"]),
    ("FinanceNewsAgent", ["金融", "美联储", "降息", "加息", "利率", "通胀", "cpi",
                          "股市", "宏观", "经济", "货币政策", "债券"]),
    ("GoldAgent", ["黄金", "金价", "贵金属", "政策", "美联储", "降息", "加息",
                   "地缘", "避险"]),
    ("PolicyAgent", ["政策", "宏观", "美联储", "降息", "加息", "利率", "关税",
                     "财政", "央行", "货币", "cpi", "通胀", "制裁", "白宫",
                     "欧洲央行", "欧央行", "日本央行", "ecb", "boj",
                     "federal reserve", "决议", "会议纪要"]),
    ("ForexAgent", ["汇率", "外汇", "美元", "美元指数", "人民币", "日元", "欧元",
                    "usdcny", "usdjpy", "eurusd", "dxy", "forex", "fx",
                    "贬值", "升值", "非美"]),
    ("WarNewsAgent", ["战争", "地缘", "军事", "俄乌", "乌克兰", "以色列", "中东",
                      "冲突", "交火"]),
    # 冗余合并（2026-12-24）：全球流动性专岗并入流动性因子、事件雷达并入事件因子
    # （关键词已并入下方对应条目）
    ("NarrativeAgent", ["太空", "卫星", "航天", "低轨", "碳中和", "电网", "光伏",
                        "风电", "储能", "生物科技", "长寿", "创新药",
                        "叙事", "长线资金", "资本开支", "结构性"]),
    # 宏观因子层（SKILL.md §1）：非农/PMI/波动率/供需/突发事件 等
    ("MacroAgent", ["cpi", "通胀", "ppi", "pmi", "社融", "m2", "lpr", "利率",
                     "gdp", "经济数据", "宏观数据"]),
    # 长周期共振（宏观周期研究室，2026-12-10 增）：周期/康波/长线/共振/大级别
    ("MacroCycleAgent", ["周期", "康波", "基钦", "朱格拉", "库兹涅茨", "共振",
                         "经济周期", "长线", "大级别", "拐点", "衰退", "普林格",
                         "达利欧", "债务周期", "多周期"]),
    ("IndustryAgent", ["非农", "就业", "景气", "实体经济", "gdp", "制造业",
                       "消费", "pmi"]),
    # 流动性分析（原全球流动性专岗关键词并入）：美元/美债/比特币/风险偏好
    ("LiquidityAgent", ["资金流向", "流动性", "央行购金", "etf申赎", "持仓",
                        "两融", "北向", "南向", "宽松", "收紧",
                        "美元指数", "dxy", "美债", "收益率", "国债",
                        "比特币", "btc", "risk-on", "risk-off", "风险偏好"]),
    ("VolatilityAgent", ["vix", "波动率", "恐慌", "贪婪", "波动"]),
    ("SupplyDemandAgent", ["供需", "供应", "矿产", "实物金", "去美元化", "大宗商品"]),
    # 事件统计（原事件雷达专岗关键词并入）：事件雷达/主导事件/高影响
    ("EventAgent", ["黑天鹅", "突发事件", "灾害", "气候", "疫情", "罢工", "爆炸",
                    "事件", "事件雷达", "事件主题", "热点", "主导事件",
                    "近期事件", "新闻分布", "高影响"]),
    ("CrossAssetAgent", ["跨资产", "传导", "相关性", "背离", "关系矩阵", "联动",
                         "美元黄金", "黄金美股", "risk-on", "risk-off", "同涨"]),
    # 复盘反思者：关键词唤醒即产出因果链教训图谱并落库
    ("ReflectionAgent", ["复盘", "反思", "教训", "总结", "graph", "因果"]),
]
# ================= 模拟交易（双轨制）子 Agent =================
