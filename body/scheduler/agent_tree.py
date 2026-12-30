#!/usr/bin/env python3
"""agent_tree.py — "三书六部"树状子 Agent 机制。

设计原则：
  - 防止单一 Agent 信息过载：顶层确定性编排只拆解与汇总，不直接查数据库；
    底层领域子 Agent 各自只调用 tools_api 里属于自己的工具函数。
  - 每个 BaseSubAgent 声明 role（角色）与 tools（它能调用的工具函数白名单）。
  - 子 Agent 并行查询、各自总结后回传编排层，由编排层汇总成精炼报告。
  - LLM 复用 api.yml [llm]（sensenova，含 TPM 退避）；base_url/api_key 留空（不可用）时优雅降级为规则化总结。

工具访问边界：子 Agent 只能调用 self.tools 白名单里的 tools_api 函数，且这些函数
本身带参数、限制返回条数、返回干净 JSON —— 全程不直连 SQLite、不全量读取。
"""
import concurrent.futures
import hashlib
import json
import logging
import os
import random
import re
import sys
import threading
import time

from datetime import datetime
from email.utils import parsedate_to_datetime

from body.core.data_engine import tools_api as tools

# 复用 finance_macro 的脱敏与地缘风险指数（平级顶层模块）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # body/scheduler → workspace
# 工作区根入 path，使 `import finance_macro`（包）可解析；finance_macro 目录也入 path
# 使 `import core_engine`（finance_macro 内平级模块）可解析。
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
FINANCE_MACRO_DIR = os.path.join(ROOT, "finance_macro")
if FINANCE_MACRO_DIR not in sys.path:
    sys.path.insert(0, FINANCE_MACRO_DIR)
import body.core.data_engine.core_engine as ce

# S1 共享层：审查依赖注入（清 core_engine ↔ agent_tree/trade_engine 循环依赖）。
# 任何进程 import agent_tree（mcp_server/worker/webapp）时自动注册；失败降级不阻塞加载。
from body._shared import review_framework as _rf  # noqa: E402


def _inject_review_deps():
    """注入审查执行器与唤醒注册，供 _shared.review_framework 使用。
    runner 用 lambda（延迟求值 CorrectionAgent，模块加载后才可调用）；
    wake_register 函数内 import trade_engine（延迟，避免模块级循环）。"""
    try:
        from body.strategy.sim_trade.decision.agent import CorrectionAgent  # 延迟 import（避免模块级循环）
        _rf.set_review_runner(lambda ctx: CorrectionAgent().review(ctx))
    except Exception as e:
        log.warning("set_review_runner 失败: %s", e)
    try:
        def _wake_register(**kw):
            from body.strategy.sim_trade import trade_engine as te
            return te.register_wake(**kw)
        _rf.set_wake_register(_wake_register)
    except Exception as e:
        log.warning("set_wake_register 失败: %s", e)


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("agent_tree")


# 四大高阶思维框架：注入最终报告生成（_aggregate），要求隐式运用、输出用通俗中文。
THINKING_FRAMEWORK_PROMPT = (
    "【高阶思维框架（隐式运用，输出用通俗中文）】\n"
    "1) 美林时钟：结合 GDP 增速与 CPI 判断经济周期阶段（复苏/过热/滞胀/衰退），据此推演大类资产方向；\n"
    "2) 达利欧债务周期：评估央行扩表/缩表对流动性拐点的影响，识别短期债务周期位置；\n"
    "3) 二阶导（预期差）：重点分析“数据 vs 市场预期”的差值，而非绝对好坏"
    "（如 CPI 上涨但低于预期应推演为利好）；\n"
    "4) 地缘博弈论：对冲突事件用纳什均衡思维推演各方底线，判断是“极限施压”还是“真实升级”，而非盲目恐慌。\n"
    "所有数字必须来自工具真值，禁止自行计算或编造。")

# 防作弊辩论（bull/bear/judge）：双方只能引用 evidence_id、禁止自撰数字、
# 禁止凑数反转证据；judge 必须给方向性结论 + conviction。
DEBATE_BULL_PROMPT = (
    "你是多头分析师。只能引用下方给出的证据（evidence_id）及其中的真实数字，"
    "**禁止自撰任何数字、禁止调用未提供的计算**。给出看多理由，每条理由后用方括号标出引用的 evidence_id。")
DEBATE_BEAR_PROMPT = (
    "你是空头分析师。只能引用下方给出的证据（evidence_id）及其中的真实数字，"
    "**禁止自撰数字、禁止把中性证据凑数说成利空**。给出看空理由，每条理由后用方括号标出引用的 evidence_id。")
DEBATE_JUDGE_PROMPT = (
    "你是裁判。基于多头/空头论点与证据，必须给出方向性结论，并用 conviction 表达不确定性。"
    "禁止编造数字，只依据证据。只输出 JSON："
    "{\"direction\":\"bullish|bearish|neutral\",\"conviction\":\"high|medium|low\","
    "\"reason\":\"<通俗中文一句>\",\"cited_evidence_ids\":[\"...\"]}")


from body._shared.agent_base import (
    _eid, _load_env, _LLM_BLOCKED_UNTIL, _LLM_COOLDOWN, _LLM_RETRY_WAIT_BUDGET,
    _LLM_RETRY_AFTER_MAX, _LLM_LAST_FAILURE, _retry_after_seconds, _last_llm_failure,
    _chat, _clean, SENSITIVE_IRON_RULE, _event_records, _coverage_state, _build_report,
    BaseSubAgent, MC_INTENT_KEYWORDS, EVENT_SHOCK_PROMPT,
    MC_ASSET, MC_DAYS, MC_SIMULATIONS)



def _review_wake(account_id=None, tag="审查"):
    """审查开始时注册唤醒任务（监控相同逻辑：wake_tasks 表 + register_wake）。

    返回 task_id 或 None（失败降级，不阻塞、不抛错）。AI 可查
    sim_trade(action='wake_list') 按 title 定位本任务；审查期间用
    sim_trade(action='wake_cancel', task_id=<本任务>) **手动终止**无限重试。
    """
    try:
        from body.strategy.sim_trade import trade_engine as te
        r = te.register_wake(
            instruction=("%s进行中（%s）：如需手动终止本轮无限重试，用 "
                         "sim_trade(action='wake_cancel', task_id=<本任务 id>)；"
                         "查 sim_trade(action='wake_list') 按 title 定位。" % (tag, account_id or "")),
            in_seconds=86400, title="%s-%s" % (tag, account_id or "?"), trigger_type="time")
        return r.get("task_id") if r.get("status") == "ok" else None
    except Exception:
        return None


def _review_aborted(wake_id):
    """手动终止检查：对应 wake_tasks 被 wake_cancel → True（终止无限重试）。

    fail-closed：无 task_id / 查不到 / 异常 → False（继续重试，不误终止）。
    """
    if not wake_id:
        return False
    try:
        from body.strategy.sim_trade import trade_engine as te
        wt = te.get_wake(wake_id)
        return bool(wt and wt.get("status") == "cancelled")
    except Exception:
        return False


def _review_done(wake_id, result_instruction=None, title="审查结果处理"):
    """审查结束：标记唤醒任务完成（fire_wake 幂等）+ 预建「审查结果处理」唤醒。

    决策执行侧骨架 §3.3 / §9.4（④）：审查**出结果**时，除 fire_wake（标记完成）外，
    再 register_wake 一个「审查结果处理」唤醒（instruction=审查结论指令），
    工具端 Agent 查 wake_due 发现后处理（机制同 _schedule_review_retry，用于正常出结果）。

    result_instruction 非空时注册一次性唤醒（默认 5 秒后到期，AI 查 wake_due 处理）；
    任一环节失败忽略（fail-open 仅此通知环节，不误伤已完成审查、不阻塞、不抛错）。
    返回注册的唤醒结果（含 task_id）或 None。
    """
    from body.strategy.sim_trade import trade_engine as te
    try:
        if wake_id:
            te.fire_wake(wake_id)
    except Exception:
        pass
    try:
        if result_instruction and str(result_instruction).strip():
            return te.register_wake(
                instruction=str(result_instruction).strip(),
                in_seconds=5, title=title or "审查结果处理", trigger_type="time")
    except Exception:
        return None
    return None


def _schedule_review_retry(instruction, retry_after, tag="审查"):
    """暂时限流后只安排一次重新取数/重审，不缓存旧价格或旧市场状态。"""
    try:
        from body.strategy.sim_trade import trade_engine as te
        delay = max(60, min(86400, int(float(retry_after or 60))))
        return te.register_wake(
            instruction=("%s遇到暂时限流/后端不可用，当前结论已安全降级。请按原指令重新运行：%s。"
                         "重新采集情报、价格和账户状态后完整重审，不沿用旧快照。"
                         % (tag, ce.sanitize_news(instruction or ""))),
            in_seconds=delay, title="%s限流后补审" % tag, trigger_type="time")
    except Exception as e:
        log.warning("注册限流后补审唤醒失败: %s", type(e).__name__)
        return None


def _correction_note(verdict, reason=None, errors=None):
    """诚实审校标注（fail-closed，不冒充“已过审”）：

    typed 确认方向 ✓ / LLM 环节未跑通（原因）。
    - typed 硬项命中 → 不确认方向（typed 层面也拦截）；
    - LLM 不可用 / revise（要求更多证据）/ 非法输出 → typed 确认方向（无硬项）+ LLM 环节未跑通。
    """
    n = len(errors or [])
    _e = "（%d 条修正要求见审校链）" % n if n else ""
    if reason == "typed_hard_item":
        return "typed 硬项拦截（覆盖/归因/矛盾），不确认方向、不冒充已过审" + _e
    if reason == "llm_unavailable":
        return "typed 确认方向（typed code，无硬项）✓ / LLM 环节未跑通（模型不可用/超时/限流）" + _e
    if verdict == "revise":
        return "typed 确认方向（typed code，无硬项）✓ / LLM 环节未跑通（要求更多证据细节/修正）" + _e
    if verdict == "blocked":
        return "typed 确认方向（typed code，无硬项）✓ / LLM 环节未跑通（输出非法/无法核实）" + _e
    return "LLM 审查未跑通（%s），不冒充已过审" % verdict + _e


# 铁律：国内大模型对“战争/流血/死亡”等硬词会报 400，故所有子 Agent 的系统提示
# 统一附加此禁令。注意：本禁令文本自身**不能**字面包含那些硬敏感词，否则系统提示
# 就会先触发 400；因此用类别描述 + 要求替换词的方式表达，而非直接枚举硬词。
# ================= 子 Agent 门面 re-export（S6 分域：各域 agent.py 定义） =================
# 22 个子 Agent 已迁至各域 agent.py，agent_tree 保留门面 re-export（兼容旧 import）。
from body.intel.news.agent import FinanceNewsAgent, TechNewsAgent
from body.intel.ai.agent import TechInnovationAgent
from body.intel.geo.agent import WarNewsAgent, EventAgent, CrossAssetAgent
from body.intel.gold.agent import GoldAgent
from body.intel.stock.agent import StockFundAgent
from body.intel.policy.agent import PolicyAgent
from body.intel.fx.agent import ForexAgent
from body.intel.macro.agent import (
    NarrativeAgent, MacroAgent,
    MacroCycleAgent, IndustryAgent, LiquidityAgent, VolatilityAgent,
    SupplyDemandAgent)
from body.intel.agriculture.agent import AgricultureAgent
from body.strategy.sim_trade.agent import SimTradeAgent, ReflectionAgent


def run_daily_reflection(instruction=None):
    """每日复盘：触发 ReflectionAgent（只读采集账户/持仓/近期事件 → LLM 因果链图谱 → 落库）。

    body 化迁移丢失的入口函数，专项恢复：等价于直接运行 ReflectionAgent.run()。
    返回 agent 运行结果（含 save 字段，main_server 记录用）；fail-open：异常返回 dict 不抛。
    注意：仅只读 + 落库经验图谱（fail-closed，非法/无图不入库），不触交易写接口。
    """
    try:
        agent = ReflectionAgent()
        ins = instruction or (
            "每日复盘：从今日模拟盘账户结果/持仓/近期事件，提炼一条因果链教训图谱，"
            "标注触发事件、传导链与核心教训（is_hard_rule 若适用）。")
        res = agent.run(ins)
        if not isinstance(res, dict):
            res = {"agent": "ReflectionAgent", "summary": str(res), "save": None}
        log.info("每日复盘完成: %s", (res.get("save") or {}).get("id") if isinstance(res.get("save"), dict) else res.get("save"))
        return res
    except Exception as e:
        log.warning("run_daily_reflection 失败（fail-open）: %s", e)
        return {"agent": "ReflectionAgent", "summary": "复盘失败（fail-open）", "save": None, "error": str(e)}

# 交易决策 prompt：LLM 只提方向/标的/数量（Agents propose），
# 价格/保证金/净值/强平由 trade_engine typed code 计算（Typed code computes）。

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

TRADING_DECISION_PROMPT = """你是模拟盘的唯一交易决策者（独立决策编排）。综合各子 Agent 情报与当前模拟账户现状，决定本步是否开仓/平仓/观望。

【铁律】
1. 这是模拟盘，仅供验证预测胜率，不构成真实投资建议。
2. 你只输出一个 JSON 决策对象，不要输出其他文字。格式：
   {"action": "open"|"close"|"hold", "symbol": "标的", "direction": "open_long|open_short|close_long|close_short", "side": "buy"|"sell", "qty": 数量, "reasoning": "一句话依据"}
3. action=hold 时 symbol/side/qty/direction 可为 null；action=open 时 direction 必填（open_long=开多/open_short=开空）；action=close 时 direction 按持仓方向（close_long=平多/close_short=平空）。
4. symbol 只能从【可交易标的】里选；数量 qty 必须为正数。
5. 禁止编造价格/净值/盈亏（由系统确定性计算）；禁止给具体投资建议。
6. 真实市场开闭市约束：标的对应市场闭市（含 A股午休/盘外、美股夜盘、周末、节假日、期货结算暂停）时不要提交该标的的开仓/平仓，系统会直接拒绝（market_closed）；盘前/盘后可交易但流动性低。闭市时应观望（hold）或改选当前开市的标的。
7. 归因与表述纪律：模型信号快照中 mc_gold 是「黄金专属」概率区间，仅在决策标的为黄金（GC=F/XAUUSD=X/XAU）时可用作主因；其它资产只能作相关性参考，禁止把 mc_gold 当该资产主因。所有结论表述必须与 signals 的 typed 值一致（如 liquidity_state 为「混沌」时不得说「偏紧」）；禁止无 evidence_id 的「历史教训」类自造说法；带 as_of 且明显滞后的数据（cycle_phase/real_rate）只能作「滞后参考」，不得作确定性主因。
   **reasoning 必须引用 signals 对象字段名**（如 beta_alpha、technical_volume、mc_gold、event_reversal、liquidity_state、real_rate），**禁止自造/杜撰证据 ID**；**预期差**：加息概率、涨跌幅等必须说明边际变化（相较前值/预期），禁止只报绝对值；**反方证据**：必须主动提及不利/冲突信号（如地缘、衰退、通胀争议），说明为何不改变结论；**若结论与 typed 归因方向不一致（如归因中性却开空）**，必须明确标记为逆势策略并给出 SL/TP、仓位上限、最大亏损；**归因必须区分**：市场 Beta 与相对超额（beta_alpha）、消息时点（event_timing）、技术量能（technical_volume）、宏观预期差、流动性/实际利率——禁止混用。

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
        # BUG-1③ 口径标注：corr_gold_nasdaq=关系矩阵实时相关（背景参考），
        # 与 beta_alpha（120d 日收益 OLS 回归，归因）窗口/方法不同，用途不同，非矛盾。
        sig["corr_gold_nasdaq_note"] = (
            "corr_gold_nasdaq=关系矩阵 %s 小时窗口实时相关（背景参考）；"
            "beta_alpha=120 交易日日收益 OLS 回归（归因）。两者口径不同、用途不同，非矛盾。"
            % (mx.get("window_hours") or 24))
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
        if sig["beta_alpha"]:
            # BUG-1③ 口径标注（消除 LLM 误判“双值矛盾”）：beta_alpha=120d 日收益 OLS 回归（归因）
            sig["beta_alpha"]["window_days"] = 120
            sig["beta_alpha"]["method"] = "OLS_daily_return_regression"
            sig["beta_alpha"]["purpose"] = "归因（主因 Beta/超额）"
        else:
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
        if sig["technical_volume"]:
            # BUG-1④ 口径标注：RSI(14) 用资产自身收盘，单窗口/单资产
            sig["technical_volume"]["rsi_window"] = 14
            sig["technical_volume"]["purpose"] = "技术量能（归因）"
        else:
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


# ---- PEP 562 模块级 __getattr__：惰性 re-export（打破 decision↔agent_tree 循环导入）----
# agent_tree 模块加载时不 import decision（decision 模块级 import agent_tree 的 Agent 类，
# 若 agent_tree 再模块级 import decision 会循环/部分初始化）。这些名字改为按需从 decision
# 惰性导入（PEP 562），模块加载零 cost；L50 的 CorrectionAgent lambda 与外部
# `from agent_tree import run_sim_round / CorrectionAgent` 在运行时经 __getattr__ 解析。
# SimTradeAgent/ReflectionAgent 已在 L217 从 agent.py import（模块 dict），不触发 __getattr__。
_DECISION_REEXPORTS = {
    "_score_decision_consistency", "_open_gates", "CorrectionAgent",
    "run_sim_round", "_sim_route", "ALL_AGENTS",
    "_extract_graph_keywords", "_format_graph_lesson",
}


# 模块定义全就绪后注入审查依赖（此时 log/CORRECTION_PROMPT 均已定义，延迟 import CorrectionAgent 无循环）。
_inject_review_deps()


def __getattr__(name):
    if name in _DECISION_REEXPORTS:
        from body.strategy.sim_trade import decision as _d
        return getattr(_d, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
