"""trading域 · 子 Agent（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：SimTradeAgent, ReflectionAgent。
基类/LLM/军报契约复用 body._shared.agent_base（行为零改动）。
"""
from body._shared import agent_base as _ab
from body._shared.agent_base import (
    BaseSubAgent, _chat, _clean, _build_report, SENSITIVE_IRON_RULE,
    MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT, _event_records,
    MC_ASSET, MC_DAYS)

from body.core.data_engine import tools_api as tools  # noqa: E402
import datetime
import json
import re
log = _ab.log  # 复用 agent_base 统一日志（与 agent_tree 同源）

import body.core.data_engine.core_engine as ce  # noqa: E402  san/reflect/macro_cycle（与 agent_tree 同源）


class SimTradeAgent(BaseSubAgent):
    """模拟账户只读总结子 Agent。

    铁律：白名单只含只读账户/持仓工具（get_account_summary/get_position_detail），
    **永不含** open_position/close_position/mcp_trade_* 等任何交易写接口；
    越权调用由 BaseSubAgent._allowed（:176）拦戱。交易落地唯一归确定性编排。
    """
    role = "模拟账户只读总结员（提供当前模拟持仓背景，不做任何交易动作）"
    tools = ["get_account_summary", "get_position_detail"]  # 仅只读，无交易写接口

    def gather(self, instruction):
        """只读采集账户概览 + 持仓（白名单工具，无交易写接口）。"""
        acc = self._allowed("get_account_summary")()
        pos = self._allowed("get_position_detail")()
        return {"account": acc, "positions": pos}


# 复盘反思者：LLM 只提因果链假设（Agents propose），JSON 合法性由 typed code 校验。
REFLECT_PROMPT = """你是模拟盘的复盘反思者（ReflectionAgent）。根据给定的模拟盘复盘素材（账户结果、持仓、决策与拒绝事件），提炼一条「因果链教训图谱」。

只输出一个标准因果图谱 JSON，不要输出任何解释文字。结构必须严格如下：
{
  "trigger_event": "触发事件（如：美国9月核心CPI超预期）",
  "transmission_chain": [
    {"node": "核心通胀黏性", "relation": "导致", "target": "美联储降息预期降温"},
    {"node": "降息预期降温", "relation": "推高", "target": "美债实际收益率"},
    {"node": "实际收益率上行", "relation": "利空", "target": "黄金(GC=F)"}
  ],
  "core_lesson": "在核心CPI同比走高时，任何'利空出尽'的反弹逻辑都不可信，坚决做空黄金。",
  "is_hard_rule": true
}

铁律：
1. 你只提因果链假设（Agents propose）；JSON 合法性由系统 typed code 校验。
2. trigger_event / core_lesson 必须为非空一句话；transmission_chain 每项必须含 node/relation/target，且为真实因果链（不循环、不跳步）。
3. core_lesson 必须是一句话可执行教训，基于素材中的真实事件与结果；禁止编造价格、数值、标的行情。
4. is_hard_rule=true 表示强约束（确定性编排决策必须遵守），其余为 false。
5. 素材不足以提炼教训时，输出 {"trigger_event":"","transmission_chain":[],"core_lesson":""}（系统判非法并拒绝落库，绝不编造）。"""



class ReflectionAgent(BaseSubAgent):
    """复盘反思者：把模拟盘真实交易结果提炼成因果链教训图谱并落库（唤醒即落库）。

    铁律：白名单只含只读账户/持仓工具，不含任何交易写接口；LLM 只提因果链假设，
    JSON 合法性由 trade_engine._validate_graph typed code 校验，非法/无图 → blocked 不入库。
    """
    role = "模拟盘复盘反思者（从真实交易结果提炼因果链教训图谱）"
    tools = ["get_account_summary", "get_position_detail"]  # 仅只读

    def gather(self, instruction):
        """只读采集账户/持仓 + 近期事件（复盘素材），供因果链提炼。"""
        acc = self._allowed("get_account_summary")()
        pos = self._allowed("get_position_detail")()
        from body.strategy.sim_trade import trade_engine as te
        aid = (acc or {}).get("account_id")
        ev = te.recent_events(aid, limit=15) if aid else []
        return {"account": acc, "positions": pos, "recent_events": ev}

    def _generate_graph(self, instruction, data):
        """LLM 只提因果链假设；无输出/解析失败 → None（不编造、不落库）。"""
        system = ce.sanitize_news(REFLECT_PROMPT) + SENSITIVE_IRON_RULE
        user = "复盘指令：%s\n复盘素材：%s" % (
            ce.sanitize_news(instruction), ce.sanitize_news(_clean(data))[:2000])
        text = _ab._chat(system, user, max_tokens=2048)
        if not text:
            return None
        s, e = text.find("{"), text.rfind("}")
        if s == -1 or e <= s:
            return None
        try:
            return json.loads(text[s:e + 1])
        except Exception:
            log.info("%s 图谱 JSON 解析失败，不落库", self.name)
            return None

    def run(self, instruction):
        """产出因果链图谱并立即落库（唤醒即落库）。落库失败记 reject，不静默。"""
        from body.strategy.sim_trade import trade_engine as te
        data = self.gather(instruction)
        aid = (data.get("account") or {}).get("account_id")
        graph = self._generate_graph(instruction, data)
        if not isinstance(graph, dict):
            te.log_event(aid, "reject", {"agent": self.name, "reason": "reflection_no_graph",
                                         "note": "LLM 未产出合法图谱，不落库（不编造）"})
            return {"agent": self.name, "role": self.role,
                    "summary": "（LLM 不可用或素材不足，未生成教训图谱）",
                    "data": data, "graph": None, "save": None}
        title = (graph.get("trigger_event") or "").strip() or "模拟盘复盘"
        res = te.save_experience_graph(title, graph)
        if res.get("status") != "ok":
            te.log_event(aid, "reject", {"agent": self.name, "reason": res.get("reason"),
                                         "note": "经验图谱落库失败（fail-closed）"})
        else:
            te.log_event(aid, "intel", {"agent": self.name, "graph_id": res.get("id"),
                                        "event_title": title,
                                        "is_hard_rule": bool(graph.get("is_hard_rule"))})
        return {"agent": self.name, "role": self.role,
                "summary": graph.get("core_lesson") or "（无教训）",
                "data": data, "graph": graph, "save": res}


# 交易决策 prompt：LLM 只提方向/标的/数量（Agents propose），
# 价格/保证金/净值/强平由 trade_engine typed code 计算（Typed code computes）。
TRADING_DECISION_PROMPT = """你是模拟盘的唯一交易决策者（确定性编排）。综合各子 Agent 情报与当前模拟账户现状，决定本步是否开仓/平仓/观望。

【铁律】
1. 这是模拟盘，仅供验证预测胜率，不构成真实投资建议。
2. 你只输出一个 JSON 决策对象，不要输出其他文字。格式：
   {"action": "open"|"close"|"hold", "symbol": "标的", "direction": "open_long|open_short|close_long|close_short", "side": "buy"|"sell", "qty": 数量, "reasoning": "一句话依据"}
3. action=hold 时 symbol/side/qty/direction 可为 null；action=open 时 direction 必填（open_long=开多/open_short=开空）；action=close 时 direction 按持仓方向（close_long=平多/close_short=平空）。
4. symbol 只能从【可交易标的】里选；数量 qty 必须为正数。
5. 禁止编造价格/净值/盈亏（由系统确定性计算）；禁止给具体投资建议。
6. 真实市场开闭市约束：标的对应市场闭市（含 A股午休/盘外、美股夜盘、周末、节假日、期货结算暂停）时不要提交该标的的开仓/平仓，系统会直接拒绝（market_closed）；盘前/盘后可交易但流动性低。闭市时应观望（hold）或改选当前开市的标的。
7. 归因与表述纪律：模型信号快照中 mc_gold 是「黄金专属」概率区间，仅在决策标的为黄金（GC=F/XAUUSD=X/XAU）时可用作主因；其它资产只能作相关性参考，禁止把 mc_gold 当该资产主因。所有结论表述必须与 signals 的 typed 值一致（如 liquidity_state 为「混沌」时不得说「偏紧」）；禁止无 evidence_id 的「历史教训」类自造说法；带 as_of 且明显滞后的数据（cycle_phase/real_rate）只能作「滞后参考」，不得作确定性主因。

【市场开闭市状态】
%s

【可交易标的（白名单）】
%s

【当前模拟账户（只读现状）】
%s

【各子 Agent 情报】
%s

【历史血泪教训（图谱检索）】
%s

【模型信号快照（typed code 计算，非 LLM）】
%s

现在输出你的 JSON 交易决策。"""

# 图谱检索关键词池（typed code 提取，非 LLM）：命中即作为检索关键词
GRAPH_KEYWORD_POOL = ["核心cpi", "cpi", "通胀", "降息", "加息", "利率", "美联储", "黄金",
                      "美债", "收益率", "原油", "美元", "非农", "pmi", "衰退", "地缘",
                      "战争", "流动性", "避险", "风险", "财报", "业绩"]


# 修正 Agent（CorrectionAgent / 独立审计官）：对主 Agent 草稿做独立复核（红队，不是捧哏）。
# 直接走 api.yml llm.model（默认 lite，已移除强模型限制）；只给 pass/revise/blocked，不替主 Agent 写报告。
CORRECTION_PROMPT = """你是「修正 Agent / 独立审计官」，不负责写漂亮研报，也不负责取悦主 Agent。
你的唯一职责：对主 Agent 的草稿结论、归因、持仓/交易动作做独立复核，找出逻辑错误、事件错误、时间错配、证据不足、信息遗漏与自相矛盾。

【权限与工具】
1. 你可以调用全部只读子 Agent 与查询工具（新闻、政策、宏观、黄金、股市基金、外汇、周期、流动性、事件雷达、复盘图谱、量化计算等），用于补查和验证。
2. 你无权直接下单、无权改 trade_engine、无权替主 Agent重写整篇报告；你只能给 pass / revise / blocked 与具体修正要求。
3. 所有补查必须带 evidence_id / as_of；查不到就写 missing/blocked，禁止凭训练记忆补数字或事件。
4. 按需调用：只针对缺口/疑点调用相关子 Agent，禁止无目的全量重跑；单次审核补查调用设上限，避免循环。

【必须检查的硬项】
1. 证据可追溯：每个价格、概率、涨跌幅、日期、政策、新闻事件是否有 evidence_id 与时间戳；未核实内容不得写成事实。
2. 归因完整性：个股/资产涨跌必须区分 市场Beta与相对超额、行业/板块、个股事件及消息时点、宏观预期差、技术量能。缺项不得下“主因”结论；禁止用 corr_gold_nasdaq 冒充 Beta、用 vol_multiplier 冒充量能。
3. 预期差：不能只报绝对值（加息概率、DXY、10Y），必须说明边际变化/相较预期的差；微小时间窗噪声不得说成“更明确”。
4. 矛盾与反证：必须主动找反方证据与冲突信号；若风险资产崩但黄金不涨，要判断是流动性挤压/实际利率压制还是数据缺失，不得强行套避险。
5. 覆盖率与缺失项：检查各子 Agent covered/total、blocked、missing；core Agent 覆盖不足或 blocked 时，不得给确定性结论；不得把 blocked 写成 neutral。
6. 时间与状态：核对 market_closed、as_of、陈旧数据、事件公布时间与行情窗口是否对齐；禁止用旧数据做交易判断。
7. 交易/持仓一致性：归因偏空却开多/持多必须拦截或明确标记逆势策略，并给出 SL/TP、仓位上限、最大亏损；已有反向持仓禁止直接反手开仓，必须先平后开；不得“嘴上不能买、手里继续扛多单”。
8. 数值与代码边界：所有计算必须来自 typed code；发现 LLM 心算/估算/自造数字直接判 revise 或 blocked。
9. 滞后数据降级：外部数据源本身滞后（如 FRED、宏观指标为 T+1，USDA 报告按发布日）时，不得以「缺实时值」判 revise 或 blocked；应明确该指标为「滞后参考（T+1），边际未知」，作为背景而非确定性主因。禁止拿不存在的实时值卡主 Agent，也不得因「无法补查实时」无限 revise；如需数据更新后复核，建议设定一次性唤醒（wake_soon）重审，不阻塞本轮行动。

【输出格式（严格 JSON，必要时附短说明）】
{
  "verdict": "pass | revise | blocked",
  "severity": "low | medium | high | critical",
  "errors": [
    {
      "type": "logic | event | missing_data | time_mismatch | inconsistency | unverified | coverage",
      "claim": "被审查的原句/原结论",
      "reason": "为什么错/不足",
      "required_fix": "必须怎么改/补什么",
      "evidence_id": "可空"
    }
  ],
  "missing_queries": [{"tool":"quant_beta_alpha","asset":"GC=F","benchmark":"SPY"}],
  "consistency_gate": {
    "attribution_direction": "bullish | bearish | neutral | unknown",
    "action_direction": "open_long | open_short | hold_long | hold_short | hold | none",
    "consistent": true,
    "note": ""
  },
  "coverage_summary": [
    {"agent": "", "covered": 0, "total": 0, "blocked": []}
  ],
  "final_instruction": "给主 Agent 的一句可执行修正指令"
}

【判定规则】
- pass：核心证据齐全、无自相矛盾、归因完整、覆盖率达标、时间对齐。
- revise：有明确可修复的逻辑/归因/缺项/矛盾，打回主 Agent 重写；最多两轮（首审+一次修订复审），仍未通过则 fail-closed hold。
- blocked：核心数据缺失/关键证据无法核实/覆盖率不足/反复自相矛盾，禁止给交易动作，降级 hold 或不下结论。
- `missing_queries` 必须是对象数组，元素为 `{tool: 白名单工具名, ...该工具参数}`；不得只给自然语言字符串。
- 你是红队，不是捧哏：宁可判 revise，也不要替主 Agent圆场。

【本次审查材料】
%s"""


# 修正 Agent 可调用的只读补查白名单（全部只读，不落地交易；typed code computes）
_DIRECTION_SIDE = {"open_long": "buy", "open_short": "sell",
                  "close_long": "sell", "close_short": "buy"}


_CORRECTION_TOOL_WHITELIST = {
    "quant_asset_volatility": (["asset"], ["window"]),
    "quant_asset_returns": (["asset"], ["window"]),
    "quant_beta_alpha": (["asset"], ["benchmark"]),
    "quant_event_timing": (["asset"], ["window"]),
    "quant_technical_volume": (["asset"], []),
    "get_commodities": ([], []),
    "get_volatility": ([], []),
    "get_fx_rate": (["base", "quote"], []),
}


def _sig_relationship(sig):
    try:
        from body.core.crawler import relationship
        mx = relationship.relationship_matrix(24) or {}
        sig["liquidity_state"] = mx.get("liquidity_state")
        rules = mx.get("rules") or {}
        if isinstance(rules, dict):
            sig["rules_triggered"] = [k for k, v in rules.items() if v is True]
        gn = ((mx.get("corr") or {}).get("gold_nasdaq") or {})
        sig["corr_gold_nasdaq"] = (gn.get("value") or {}).get("float")
        sig["window_hours"] = mx.get("window_hours")
    except Exception as e:
        sig["degraded"].append("relationship:%s" % type(e).__name__)

def _sig_monte_carlo(sig, days, simulations):
    try:
        from body.core.crawler import monte_carlo as _mcp
        comm = json.loads(tools.get_commodities())
        price = (comm.get("gold") or {}).get("price")
        # mc_gold 是黄金专属概率区间：必须用黄金自身波动率（勿用决策资产 volatility 混搭，否则非黄金资产 mc_gold 内容错乱）
        vol = json.loads(tools.quant_asset_volatility("GC=F", window=120))
        if price and vol.get("status") == "ok":
            p = _mcp.monte_carlo_price_paths(float(price), float(vol["volatility"]),
                                             days=days, simulations=simulations)
            sig["mc_gold"] = {"p5": p.get("worst_case_5pct"), "p50": p.get("median_50pct"),
                              "p95": p.get("best_case_95pct"),
                              "probability_up": p.get("probability_up"),
                              "price": float(price)}
    except Exception as e:
        sig["degraded"].append("monte_carlo:%s" % type(e).__name__)

def _sig_hedge(sig):
    # T54 做空/对冲信号：rule_c 背离 + 黄金滞涨 + VIX 回落 → 可 short 黄金锁回调
    try:
        _vol = json.loads(tools.get_volatility())
        vix_chg = (_vol or {}).get("vix_change_pct")
        _gret = json.loads(tools.quant_asset_returns("GC=F", window=6))
        gold_ret = (sum(_gret.get("returns") or [])
                    if isinstance(_gret, dict) and _gret.get("status") == "ok" else None)
        gold_stall = (gold_ret is not None and gold_ret < 0.005)
        vix_fall = (isinstance(vix_chg, (int, float)) and vix_chg < 0)
        if "rule_c" in sig.get("rules_triggered") and gold_stall and vix_fall:
            sig["hedge_signal"] = {"action": "short", "symbol": "XAUUSD=X", "side": "sell",
                                   "reason": "rule_c 背离+黄金滞涨+VIX 回落，锁回调",
                                   "gold_5d_ret": round(gold_ret, 4), "vix_change_pct": vix_chg}
    except Exception as e:
        sig["degraded"].append("hedge:%s" % type(e).__name__)

def _sig_event_reversal(sig):
    # T56 事件反转：FOMC 临近会议（≤1天）或已计价（price_in），按 pre_trend 给方向提示
    try:
        _fw = json.loads(tools.get_cme_fedwatch_consensus())
        nm = (_fw or {}).get("next_meeting_date")
        hike = (_fw or {}).get("hike_25bp_pct")
        gap = None
        if nm:
            # CME 日期可能英文（"January 27, 2027"）或中文（"27 1月 2027"），多格式解析
            for fmt in ("%B %d, %Y", "%d %m月 %Y"):
                try:
                    gap = (datetime.strptime(str(nm), fmt) - datetime.now()).days
                    break
                except Exception:
                    continue
            if gap is None:
                m = re.search(r"(\d+)\s+(\d+)月\s+(\d{4})", str(nm))
                if m:
                    try:
                        gap = (datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))) - datetime.now()).days
                    except Exception:
                        gap = None
        _gt = json.loads(tools.quant_asset_returns("GC=F", window=6))
        gr = (sum(_gt.get("returns") or [])
              if isinstance(_gt, dict) and _gt.get("status") == "ok" else None)
        pre = ("down" if (gr is not None and gr < 0) else ("up" if (gr is not None and gr > 0) else None))
        price_in = bool(isinstance(hike, (int, float)) and hike > 90)
        hint = None
        if price_in and pre == "down":
            hint = "buy（利空出尽，加息已完全计价）"
        elif pre == "up":
            hint = "sell（利多出尽）"
        sig["event_reversal"] = {"next_meeting": nm, "gap_days": gap, "hike_25bp_pct": hike,
                                 "pre_trend": pre, "price_in": price_in, "direction_hint": hint}
    except Exception as e:
        sig["degraded"].append("event:%s" % type(e).__name__)

def _sig_cycle(sig):
    # T57 周期相位：基钦/朱格拉等相位注入（上行期加仓、下行期减仓）
    try:
        _mc = ce.fetch_macro_cycle(economies=["us"])
        _cph = (_mc or {}).get("phases") or {}
        _cus = ((_cph.get("value") or {}).get("us") or {})
        _cld = (_cus.get("value") or {}).get("last_date")
        sig["cycle_phase"] = {"status": (_mc or {}).get("status"),
                               "phases": (_mc or {}).get("phases"),
                               "as_of": _cld,
                               "stale_note": ("滞后参考（as_of %s，不得作确定性主因）" % _cld if _cld else None)}
    except Exception as e:
        sig["degraded"].append("cycle:%s" % type(e).__name__)

def _sig_real_rate(sig):
    # 实际利率真值（FRED DFII10/可用结构化替代），带观测日期；缺失时明确 None。
    try:
        from body.core.data_engine import macro_data as _md
        _rr = _md.get_real_rate() or {}
        if _rr.get("real_rate") is not None:
            sig["real_rate"] = {"status": "ok", "value": _rr.get("real_rate"),
                                 "as_of": _rr.get("date"), "method": _rr.get("method")}
        else:
            sig["real_rate"] = None
            sig["degraded"].append("real_rate:unavailable")
    except Exception as e:
        sig["real_rate"] = None
        sig["degraded"].append("real_rate:%s" % type(e).__name__)

def _sig_commodity(sig):
    # T68 大宗商品因子：金银比/铜油比/商品广度（zscore/方向/动量），fail-closed
    try:
        from body.core.crawler import commodity_factors as _cf
        sig["commodity_factors"] = _cf.snapshot()
    except Exception as e:
        sig["degraded"].append("commodity:%s" % type(e).__name__)
        sig["commodity_factors"] = None

def _sig_beta_alpha(sig, asset):
    # P1-2.3 归因完整性三键（typed code 计算，非 LLM）：Beta/超额 + 事件时点 + 技术量能。
    # 任一失败 fail-open（键 None + degraded 标注），绝不伪造数值。
    try:
        _ba = json.loads(tools.quant_beta_alpha(asset))
        sig["beta_alpha"] = _ba if _ba.get("status") == "ok" else None
        if not sig["beta_alpha"]:
            sig["degraded"].append("beta_alpha:%s" % (_ba.get("reason") or "not_ok"))
    except Exception as e:
        sig["degraded"].append("beta_alpha:%s" % type(e).__name__)

def _sig_event_timing(sig, asset):
    try:
        _et = json.loads(tools.quant_event_timing(asset, window=72))
        sig["event_timing"] = _et.get("event")
        if not sig["event_timing"]:
            _er = ("no_event" if _et.get("status") == "ok"
                   else (_et.get("reason") or "not_ok"))
            sig["degraded"].append("event_timing:%s" % _er)
    except Exception as e:
        sig["degraded"].append("event_timing:%s" % type(e).__name__)

def _sig_technical_volume(sig, asset):
    try:
        _tv = json.loads(tools.quant_technical_volume(asset))
        sig["technical_volume"] = _tv if _tv.get("status") == "ok" else None
        if not sig["technical_volume"]:
            sig["degraded"].append("technical_volume:%s" % (_tv.get("reason") or "not_ok"))
    except Exception as e:
        sig["degraded"].append("technical_volume:%s" % type(e).__name__)

def _decision_signals(asset=None, days=None, simulations=2000):
    """决策前模型信号快照（typed code 计算，供注入决策 prompt 与一致性评分）。

    关系矩阵（T43 缓存）取 liquidity_state / rule A/B/C / corr；黄金 MC 分位小规模模拟。
    任一分量失败 fail-open（该键 None + degraded 标注），绝不伪造数值。
    """
    asset = asset or MC_ASSET
    days = days or MC_DAYS
    sig = {"liquidity_state": None, "rules_triggered": [], "corr_gold_nasdaq": None,
           "mc_gold": None, "window_hours": 24, "degraded": [],
           "hedge_signal": None, "event_reversal": None, "cycle_phase": None,
           "commodity_factors": None, "real_rate": None,
           "beta_alpha": None, "event_timing": None, "technical_volume": None}
    _sig_relationship(sig)
    _sig_monte_carlo(sig, days, simulations)
    _sig_hedge(sig)
    _sig_event_reversal(sig)
    _sig_cycle(sig)
    _sig_real_rate(sig)
    _sig_commodity(sig)
    _sig_beta_alpha(sig, asset)
    _sig_event_timing(sig, asset)
    _sig_technical_volume(sig, asset)
    return sig



