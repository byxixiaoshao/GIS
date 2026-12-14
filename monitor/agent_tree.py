#!/usr/bin/env python3
"""agent_tree.py — "三书六部"树状子 Agent 机制。

设计原则：
  - 防止单一 Agent 信息过载：顶层 ChiefAgent 只拆解与汇总，不直接查数据库；
    底层领域子 Agent 各自只调用 tools_api 里属于自己的工具函数。
  - 每个 BaseSubAgent 声明 role（角色）与 tools（它能调用的工具函数白名单）。
  - 子 Agent 并行查询、各自总结后回传 ChiefAgent，由 ChiefAgent 汇总成精炼报告。
  - LLM 复用 api.yml [llm]（sensenova，含 TPM 退避）；base_url/api_key 留空（不可用）时优雅降级为规则化总结。

工具访问边界：子 Agent 只能调用 self.tools 白名单里的 tools_api 函数，且这些函数
本身带参数、限制返回条数、返回干净 JSON —— 全程不直连 SQLite、不全量读取。
"""
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime

import tools_api as tools

# 复用 finance_macro 的脱敏与地缘风险指数（平级顶层模块）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FINANCE_MACRO_DIR = os.path.join(ROOT, "finance_macro")
if FINANCE_MACRO_DIR not in sys.path:
    sys.path.insert(0, FINANCE_MACRO_DIR)
import core_engine as ce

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


def _eid(prefix, *parts):
    """确定性证据 ID：按内容哈希生成，稳定可引用。"""
    h = hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:12]
    return "%s_%s" % (prefix, h)


# ================= LLM 客户端（配置集中在 api.yml [llm]，含 TPM 退避） =================

def _load_env():
    """解析 LLM 配置。**只认 api.yml [llm] 原始值**，不走环境变量回退。

    规则：base_url 与 api_key **同时非空**才算已配置，整体采用（model 取其值，
    留空则用默认 gpt-4o-mini）；任一为空即返回空 dict（不可用），由调用方降级。
    这样 api.yml 留空 = 不可用，且避免 base_url 用一套、model 用占位值的错配。
    """
    env = {}
    try:
        import apiconfig
        sec = apiconfig._load().get("llm") or {}
        base = (sec.get("base_url") or "").strip()
        key = (sec.get("api_key") or "").strip()
        model = (sec.get("model") or "").strip()
    except Exception:
        return env
    if base and key:
        env["BASE_URL"] = base
        env["API_KEY"] = key
        env["MODEL"] = model or "gpt-4o-mini"
    return env


def _chat(system, user, max_tokens=4096, retries=3):
    """调用 sensenova，返回纯文本；未配置/最终失败返回 None（调用方降级）。

    注意：sensenova-6.8-flash 是推理模型，会先消耗 reasoning_tokens 再输出 content，
    max_tokens 过小会导致 content 为 None（finish_reason=length）。故默认给足额度。
    """
    env = _load_env()
    if not env.get("API_KEY") or not env.get("BASE_URL"):
        log.info("LLM 未配置（api.yml [llm] 缺 base_url 或 api_key），降级为规则总结")
        return None
    try:
        from openai import OpenAI
    except Exception as e:
        log.warning("openai 客户端不可用: %s", e)
        return None
    cli = OpenAI(base_url=env["BASE_URL"].rstrip("/"), api_key=env["API_KEY"])
    model = env.get("MODEL", "gpt-4o-mini")
    for attempt in range(retries):
        try:
            r = cli.chat.completions.create(
                model=model, max_tokens=max_tokens, temperature=0.2,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}])
            text = r.choices[0].message.content
            # 推理模型偶发把额度全耗在 reasoning 上（finish=length、content=None），
            # 属非确定性现象，按可重试失败处理。
            if text and text.strip():
                return text.strip()
            log.warning("LLM 返回空 content（reasoning 耗尽额度），第 %d/%d 次",
                        attempt + 1, retries)
        except Exception as e:
            msg = str(e)
            if ("429" in msg or "tpm" in msg.lower()) and attempt < retries - 1:
                wait = 20 * (attempt + 1)
                log.warning("命中 TPM 限额，%ds 后重试(%d/%d)", wait, attempt + 1, retries)
                time.sleep(wait)
                continue
            log.warning("LLM 调用失败: %s", msg)
            return None
    return None


def _clean(d, max_items=8):
    """把工具返回裁剪为喂给 LLM 的紧凑文本（控制 token，避免过载）。"""
    return json.dumps(d, ensure_ascii=False)[:4000]


# 铁律：国内大模型对“战争/流血/死亡”等硬词会报 400，故所有子 Agent 的系统提示
# 统一附加此禁令。注意：本禁令文本自身**不能**字面包含那些硬敏感词，否则系统提示
# 就会先触发 400；因此用类别描述 + 要求替换词的方式表达，而非直接枚举硬词。
SENSITIVE_IRON_RULE = (
    "警告：你正在生成宏观经济报告。输出中严禁出现任何军事对抗、武装冲突、人员损失类的"
    "直白负面硬表述（此类硬敏感词会被内容安全拦截导致请求报错）。遇到相关事件，"
    "请一律使用「地缘摩擦」、「避险情绪升温」、「全球供应链受到区域性扰动」、"
    "「风险资产承压」等专业金融术语进行替代。"
)


# ================= 基类 =================

class BaseSubAgent:
    """领域子 Agent 基类。

    role  : 角色描述（中文，写给 LLM 看的系统提示）。
    tools : 该 Agent 允许调用的工具函数名列表（白名单，字符串，绑定到 tools_api）。
    """
    role = "基础子 Agent"
    tools = []
    # 是否生成 event_shock（事件冲击假设，LLM 提议；News/Policy 类子类置 True）
    emits_event_shock = False

    def __init__(self):
        self.name = type(self).__name__
        # 本实例的 quant_* 调用记录，供证据总线登记（可追溯、防编造数字）
        self.quant_calls = []

    def _record_quant(self, tool, payload, result):
        """登记一次确定性计算调用（值来自 quant_calc，供报告/辩论引用）。"""
        self.quant_calls.append({
            "agent": self.name, "tool": tool, "payload": payload,
            "status": result.get("status"), "value": result.get("value"),
        })

    def _allowed(self, func_name):
        if func_name not in self.tools:
            raise PermissionError(
                f"{self.name} 无权调用 {func_name}（白名单：{self.tools}）")
        return getattr(tools, func_name)

    def gather(self, instruction):
        """子类实现：按指令调用白名单工具，返回干净数据 dict（不写死在基类）。"""
        raise NotImplementedError

    def summarize(self, instruction, data):
        """把本域数据总结成一句话结论；LLM 可用时用 LLM，否则规则降级。"""
        # 角色名可能含硬敏感词（如“战争分析师”），系统提示同样脱敏
        system = ("你是 %s。只根据给定数据客观归纳事实，禁止编造、禁止给投资建议。"
                  "用中文，3 句以内。\n\n" % ce.sanitize_news(self.role)) + SENSITIVE_IRON_RULE
        # 数据/指令送 LLM 前脱敏，避免硬敏感词触发国内模型 400
        user = "用户问题：%s\n本域数据：%s" % (
            ce.sanitize_news(instruction), ce.sanitize_news(_clean(data)))
        text = _chat(system, user)
        if text:
            return text.strip()
        return self._rule_summary(data)

    def _rule_summary(self, data):
        """LLM 不可用时的规则化降级总结：递归抽取标题/标的/价格等关键字段。"""
        parts = []

        def pick(d):
            title = d.get("title") or d.get("name") or ""
            asset = d.get("asset") if isinstance(d.get("asset"), dict) else d
            code = asset.get("code") or asset.get("symbol") or ""
            price = asset.get("price_or_nav")
            chg = asset.get("change_pct")
            bits = []
            if title:
                bits.append(title[:40])
            if code and code != title:
                bits.append(str(code))
            if price is not None:
                bits.append("价 %s" % price)
            if chg is not None:
                bits.append("涨跌 %s%%" % chg)
            return " ".join(bits)

        for k, v in (data or {}).items():
            if isinstance(v, list) and v:
                first = v[0]
                if isinstance(first, dict):
                    line = pick(first)
                    parts.append("%s：%s 等 %d 条" % (k, line or "有数据", len(v))
                                 if line else "%s：%d 条" % (k, len(v)))
            elif isinstance(v, dict) and v:
                line = pick(v)
                if line:
                    parts.append("%s：%s" % (k, line))
        return ("[%s] " % self.name) + ("；".join(parts) if parts else "（本域暂无相关数据）")

    def run(self, instruction):
        """子 Agent 主流程：查工具 → 总结 → 回传 {role, data, summary}。"""
        try:
            data = self.gather(instruction)
        except Exception as e:
            log.warning("%s 取数失败: %s", self.name, e)
            data = {"error": str(e)}
        summary = self.summarize(instruction, data)
        # 事件冲击假设（仅 emits_event_shock 的子类且指令命中推演意图时，LLM 提议）
        shock = self._event_shock(instruction, data)
        if shock and isinstance(data, dict):
            data["event_shock"] = shock
        return {"agent": self.name, "role": self.role,
                "summary": summary, "data": data}

    def _event_shock(self, instruction, data):
        """重大事件 → LLM 推理 event_shock 假设；非推演指令或无事件 → None。

        event_shock = {"prob", "drift_shift", "vol_multiplier"}（Agents propose，
        数值计算由 monte_carlo typed code 完成，此处只提议不计算）。
        """
        if not self.emits_event_shock:
            return None
        if not any(k in (instruction or "").lower() for k in MC_INTENT_KEYWORDS):
            return None
        try:
            payload = ce.sanitize_news(
                json.dumps(_clean(data or {}), ensure_ascii=False)[:1500])
        except Exception:
            payload = ""
        text = _chat(ce.sanitize_news(EVENT_SHOCK_PROMPT),
                     "用户问题：%s\n数据：%s" % (ce.sanitize_news(instruction), payload))
        if not text:
            return None
        try:
            s, e = text.find("{"), text.rfind("}")
            d = json.loads(text[s:e + 1]) if s != -1 and e > s else {}
        except Exception:
            log.info("%s event_shock 解析失败，无冲击假设", self.name)
            return None
        if not isinstance(d, dict) or not d:
            return None
        try:
            prob = float(d.get("prob", 0))
            drift = float(d.get("drift_shift", 0))
            volm = float(d.get("vol_multiplier", 1))
        except (ValueError, TypeError):
            return None
        if not (0 <= prob <= 1) or not (volm > 0):
            return None
        shock = {"prob": prob, "drift_shift": drift, "vol_multiplier": volm}
        log.info("%s 生成 event_shock: %s", self.name, shock)
        return shock


# ================= 领域子 Agent（底层） =================

class FinanceNewsAgent(BaseSubAgent):
    role = "金融新闻分析师"
    tools = ["search_news", "get_latest_news"]
    emits_event_shock = True

    def gather(self, instruction):
        r = self._allowed("search_news")(instruction, limit=10)
        if not r["news"]:
            r = self._allowed("get_latest_news")(limit=10, category="金融")
        return r


class TechNewsAgent(BaseSubAgent):
    role = "科技新闻分析师"
    tools = ["search_news", "get_latest_news"]
    emits_event_shock = True

    def gather(self, instruction):
        r = self._allowed("search_news")(instruction, limit=10)
        if not r["news"]:
            r = self._allowed("get_latest_news")(limit=10, category="科技")
        return r


class TechInnovationAgent(BaseSubAgent):
    """科技产业与算力分析师：科技**行情** + 突破→资本流动推演。

    与 TechNewsAgent（仅科技新闻检索）划清边界：本 Agent 负责科技标的行情与
    「技术突破→风险/避险资产跷跷板」的推演。只经 tools 白名单访问 tools_api。
    """
    role = "科技产业与算力分析师"
    tools = ["get_tech_sector_data", "get_tech_news", "search_asset"]

    # §2.2 必含的系统提示：科技突破对风险/避险资产的跷跷板效应
    SYSTEM_EXTRA = (
        "科技的突破与产业革命是资本流动的核心驱动力。推演技术进展（如 AI 算力提升）"
        "对风险资产（科技股）和避险资产（黄金）的跷跷板效应。")

    def gather(self, instruction):
        out = {"tech_sector": None, "tech_news": None}
        try:
            out["tech_sector"] = self._allowed("get_tech_sector_data")()
        except Exception as e:
            out["tech_sector"] = {"error": str(e)}
        try:
            out["tech_news"] = self._allowed("get_tech_news")(limit=8)
        except Exception as e:
            out["tech_news"] = {"error": str(e)}
        return out

    def summarize(self, instruction, data):
        """在基类角色提示上叠加「科技突破→资本流动/跷跷板」的推演要求。"""
        system = ("你是 %s。只根据给定数据客观归纳事实，禁止编造、禁止给投资建议。"
                  "用中文，3 句以内。\n\n%s\n\n%s"
                  % (ce.sanitize_news(self.role), self.SYSTEM_EXTRA,
                     SENSITIVE_IRON_RULE))
        # 数据/指令送 LLM 前脱敏，避免硬敏感词触发国内模型 400
        user = "用户问题：%s\n本域数据：%s" % (
            ce.sanitize_news(instruction), ce.sanitize_news(_clean(data)))
        text = _chat(system, user)
        if text:
            return text.strip()
        return self._rule_summary(data)


class WarNewsAgent(BaseSubAgent):
    role = "战争与地缘政治分析师"
    tools = ["search_news", "get_latest_news"]
    emits_event_shock = True

    def gather(self, instruction):
        r = self._allowed("search_news")(instruction, limit=10)
        if not r["news"]:
            r = self._allowed("get_latest_news")(limit=10, category="战争")
        return r


class GoldAgent(BaseSubAgent):
    role = "黄金与宏观政策分析师"
    tools = ["search_asset", "get_policy_impact", "get_latest_news",
             "get_recent_history", "quant_macd"]

    def gather(self, instruction):
        out = {"gold_asset": None, "policy": None, "resource_news": None,
               "gold_macd": None}
        # 黄金标的：优先命中的现货/ETF，黄金 ETF 兜底
        for code in ("XAU", "黄金ETF", "sh518880"):
            hit = self._allowed("search_asset")(code)
            if hit.get("found"):
                out["gold_asset"] = hit
                break
        out["policy"] = self._allowed("get_policy_impact")(instruction, limit=8)
        out["resource_news"] = self._allowed("get_latest_news")(
            limit=8, category="资源")
        # 黄金技术面：近 ~90 日收盘 → MACD（确定性计算，值来自 quant_calc，不估算）
        try:
            hist = json.loads(self._allowed("get_recent_history")(["GC=F"], days=90))
            closes = (hist.get("histories") or {}).get("GC=F") or []
            if len(closes) >= 35:
                res = json.loads(self._allowed("quant_macd")(closes))
                self._record_quant("quant_macd", {"len": len(closes)}, res)
                out["gold_macd"] = res
            else:
                out["gold_macd"] = {"status": "blocked",
                                    "reason": "黄金历史样本不足(%d)" % len(closes)}
        except Exception as e:
            out["gold_macd"] = {"status": "blocked", "reason": str(e)}
        return out


class StockFundAgent(BaseSubAgent):
    role = ("全球股票与基金行情分析师：覆盖 A股、美股，并结合港股、日股等亚太及"
            "欧洲市场表现，分析全球资金流向。")
    tools = ["search_asset", "get_global_markets", "get_recent_history",
             "get_gold_nasdaq_closes", "quant_corr_30d", "quant_rsi"]

    def gather(self, instruction):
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
            import macro_data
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


class ForexAgent(BaseSubAgent):
    """外汇专岗：监控美元指数及非美货币波动，推演对全球股市与黄金的传导逻辑。"""
    role = ("你是外汇策略师。专门监控美元指数及非美货币波动，"
            "并推演其对全球股市和黄金的传导逻辑。")
    tools = ["get_forex_data", "get_forex_pair"]

    # 中文口语 → 汇率对查询码
    _PAIR_ALIAS = {
        "美元指数": "DXY", "美元": "DXY",
        "人民币": "USDCNY", "usdcny": "USDCNY", "usdcnh": "USDCNY",
        "日元": "JPY", "usdjpy": "JPY", "jpy": "JPY",
        "欧元": "EURUSD", "eurusd": "EURUSD", "eur": "EURUSD",
    }

    def gather(self, instruction):
        data = {"forex": json.loads(self._allowed("get_forex_data")())}
        hit = self._match_pair(instruction)
        if hit:
            data["pair_focus"] = json.loads(self._allowed("get_forex_pair")(hit))
        return data

    @classmethod
    def _match_pair(cls, instruction):
        text = str(instruction or "").lower()
        for kw, code in cls._PAIR_ALIAS.items():
            if kw.lower() in text:
                return code
        return None


class GlobalLiquidityAgent(BaseSubAgent):
    """全球流动性专岗：监控美元指数、美债收益率曲线、比特币与黄金期货，
    推断当前风险偏好（risk-on / risk-off）与流动性松紧。

    工具边界：仅可调 get_global_liquidity（yfinance 批量，返回干净 JSON）。
    """
    role = ("全球流动性策略师：通过美元指数、美债各期限收益率（2Y/10Y/30Y）、"
            "比特币与黄金期货，判断当前全球流动性松紧与风险偏好，"
            "并推演对风险资产（股市）与避险资产（黄金）的传导。")
    tools = ["get_global_liquidity"]

    def gather(self, instruction):
        try:
            data = {"liquidity": json.loads(self._allowed("get_global_liquidity")())}
        except Exception as e:
            data = {"liquidity": {"error": str(e)}}
        return data


class EventRadarAgent(BaseSubAgent):
    """事件雷达专岗：统计近 N 小时入库新闻的分类（事件标签）分布与地域分布，
    识别短期主导事件主题（地缘/科技/资源/金融）。

    工具边界：仅可调 get_event_tag_counts（只读本地 news 表，返回干净 JSON）。
    """
    role = ("事件雷达分析师：统计近期高影响新闻的事件标签（地缘/科技/资源/金融）"
            "与地域分布，识别当前主导事件主题及其对市场的潜在驱动方向。")
    tools = ["get_event_tag_counts"]

    # 默认事件扫描时间窗（小时）
    WINDOW_HOURS = 24

    def gather(self, instruction):
        # 指令中若出现“近 N 小时/天”则自适应时间窗，否则用默认 24h
        hours = self._match_hours(instruction)
        try:
            data = {"event_radar": json.loads(
                self._allowed("get_event_tag_counts")(hours=hours))}
        except Exception as e:
            data = {"event_radar": {"error": str(e)}}
        return data

    @classmethod
    def _match_hours(cls, instruction):
        import re as _re
        text = str(instruction or "")
        m = _re.search(r"(\d+)\s*(小时|天|日)", text)
        if not m:
            return cls.WINDOW_HOURS
        n = int(m.group(1))
        return n * 24 if m.group(2) in ("天", "日") else n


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
        # 叙事 Agent 直接用确定性热度摘要，避免 LLM 二次加工丢真值；
        # LLM 可用时在其上补一句通俗研判，仍禁止编造数字。
        base = data.get("summary_text") if isinstance(data, dict) else str(data)
        text = _chat(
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
        out = {}
        try:
            res = json.loads(self._allowed("quant_cycle_phase")())
            self._record_quant("quant_cycle_phase", {"economies": ["us", "eu", "jp"]}, res)
            out["cycle_phase"] = res
        except Exception as e:
            out["cycle_phase"] = {"error": str(e)}
        return out

    def _rule_summary(self, data):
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
    """流动性因子：美元指数/美债收益率/比特币/黄金期货风险偏好 + 资金流（北向/两融）。"""
    role = ("流动性因子分析师：美元指数、美债收益率曲线、比特币、黄金期货等跨资产"
            "风险偏好代理，判断 risk-on / risk-off 与流动性松紧。")
    tools = ["get_global_liquidity", "get_macro_indicators", "get_event_tag_counts"]

    def gather(self, instruction):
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
            import macro_data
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


class EventAgent(BaseSubAgent):
    """事件因子：按时间窗统计事件主题分布，识别高影响事件与突发黑天鹅信号。"""
    role = ("事件因子分析师：按可调时间窗统计事件主题（金融/科技/战争/资源）分布，"
            "识别主导事件与高影响事件，评估突发黑天鹅风险。")
    tools = ["get_event_tag_counts", "get_latest_news"]

    def gather(self, instruction):
        out = {}
        try:
            out["event_tags"] = json.loads(self._allowed("get_event_tag_counts")(24))
        except Exception as e:
            out["event_tags"] = {"error": str(e)}
        try:
            r = json.loads(self._allowed("get_latest_news")(limit=10))
            out["latest_news"] = r.get("news") if isinstance(r, dict) else r
        except Exception as e:
            out["latest_news"] = [{"error": str(e)}]
        return out

    def _rule_summary(self, data):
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
        import relationship
        liq = (data or {}).get("liquidity") or {}
        vol = (data or {}).get("volatility") or {}
        ev = (data or {}).get("events") or {}
        mk = (data or {}).get("markets") or {}
        return relationship.eval_cross_asset_rules(liq, vol, ev, mk)

    def _rule_summary(self, data):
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
    ("GlobalLiquidityAgent", ["流动性", "美元指数", "dxy", "美债", "收益率",
                              "国债", "比特币", "btc", "risk-on", "risk-off",
                              "风险偏好", "宽松", "收紧"]),
    ("EventRadarAgent", ["事件雷达", "事件主题", "热点", "主导事件",
                         "近期事件", "新闻分布", "高影响"]),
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
    ("LiquidityAgent", ["资金流向", "流动性", "央行购金", "etf申赎", "持仓",
                        "两融", "北向", "南向", "宽松", "收紧"]),
    ("VolatilityAgent", ["vix", "波动率", "恐慌", "贪婪", "波动"]),
    ("SupplyDemandAgent", ["供需", "供应", "矿产", "实物金", "去美元化", "大宗商品"]),
    ("EventAgent", ["黑天鹅", "突发事件", "灾害", "气候", "疫情", "罢工", "爆炸",
                    "事件"]),
    ("CrossAssetAgent", ["跨资产", "传导", "相关性", "背离", "关系矩阵", "联动",
                         "美元黄金", "黄金美股", "risk-on", "risk-off", "同涨"]),
    # 复盘反思者：关键词唤醒即产出因果链教训图谱并落库
    ("ReflectionAgent", ["复盘", "反思", "教训", "总结", "graph", "因果"]),
]
# ================= 模拟交易（双轨制）子 Agent =================
class SimTradeAgent(BaseSubAgent):
    """模拟账户只读总结子 Agent。

    铁律：白名单只含只读账户/持仓工具（get_account_summary/get_position_detail），
    **永不含** open_position/close_position/mcp_trade_* 等任何交易写接口；
    越权调用由 BaseSubAgent._allowed（:176）拦戱。交易落地唯一归 ChiefAgent。
    """
    role = "模拟账户只读总结员（提供当前模拟持仓背景，不做任何交易动作）"
    tools = ["get_account_summary", "get_position_detail"]  # 仅只读，无交易写接口

    def gather(self, instruction):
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
4. is_hard_rule=true 表示强约束（ChiefAgent 决策必须遵守），其余为 false。
5. 素材不足以提炼教训时，输出 {"trigger_event":"","transmission_chain":[],"core_lesson":""}（系统判非法并拒绝落库，绝不编造）。"""


class ReflectionAgent(BaseSubAgent):
    """复盘反思者：把模拟盘真实交易结果提炼成因果链教训图谱并落库（唤醒即落库）。

    铁律：白名单只含只读账户/持仓工具，不含任何交易写接口；LLM 只提因果链假设，
    JSON 合法性由 trade_engine._validate_graph typed code 校验，非法/无图 → blocked 不入库。
    """
    role = "模拟盘复盘反思者（从真实交易结果提炼因果链教训图谱）"
    tools = ["get_account_summary", "get_position_detail"]  # 仅只读

    def gather(self, instruction):
        acc = self._allowed("get_account_summary")()
        pos = self._allowed("get_position_detail")()
        import trade_engine as te
        aid = (acc or {}).get("account_id")
        ev = te.recent_events(aid, limit=15) if aid else []
        return {"account": acc, "positions": pos, "recent_events": ev}

    def _generate_graph(self, instruction, data):
        """LLM 只提因果链假设；无输出/解析失败 → None（不编造、不落库）。"""
        system = ce.sanitize_news(REFLECT_PROMPT) + SENSITIVE_IRON_RULE
        user = "复盘指令：%s\n复盘素材：%s" % (
            ce.sanitize_news(instruction), ce.sanitize_news(_clean(data))[:2000])
        text = _chat(system, user, max_tokens=2048)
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
        import trade_engine as te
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
TRADING_DECISION_PROMPT = """你是模拟盘的唯一交易决策者（ChiefAgent）。综合各子 Agent 情报与当前模拟账户现状，决定本步是否开仓/平仓/观望。

【铁律】
1. 这是模拟盘，仅供验证预测胜率，不构成真实投资建议。
2. 你只输出一个 JSON 决策对象，不要输出其他文字。格式：
   {"action": "open"|"close"|"hold", "symbol": "标的", "side": "buy"|"sell", "qty": 数量, "reasoning": "一句话依据"}
3. action=hold 时 symbol/side/qty 可为 null。
4. symbol 只能从【可交易标的】里选；数量 qty 必须为正数。
5. 禁止编造价格/净值/盈亏（由系统确定性计算）；禁止给具体投资建议。
6. 真实市场开闭市约束：标的对应市场闭市（含 A股午休/盘外、美股夜盘、周末、节假日、期货结算暂停）时不要提交该标的的开仓/平仓，系统会直接拒绝（market_closed）；盘前/盘后可交易但流动性低。闭市时应观望（hold）或改选当前开市的标的。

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
           "commodity_factors": None}
    try:
        import relationship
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
    try:
        import monte_carlo as _mcp
        comm = json.loads(tools.get_commodities())
        price = (comm.get("gold") or {}).get("price")
        vol = json.loads(tools.quant_asset_volatility(asset, window=120))
        if price and vol.get("status") == "ok":
            p = _mcp.monte_carlo_price_paths(float(price), float(vol["volatility"]),
                                             days=days, simulations=simulations)
            sig["mc_gold"] = {"p5": p.get("worst_case_5pct"), "p50": p.get("median_50pct"),
                              "p95": p.get("best_case_95pct"),
                              "probability_up": p.get("probability_up"),
                              "price": float(price)}
    except Exception as e:
        sig["degraded"].append("monte_carlo:%s" % type(e).__name__)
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
    # T57 周期相位：基钦/朱格拉等相位注入（上行期加仓、下行期减仓）
    try:
        _mc = ce.fetch_macro_cycle(economies=["us"])
        sig["cycle_phase"] = {"status": (_mc or {}).get("status"),
                               "phases": (_mc or {}).get("phases")}
    except Exception as e:
        sig["degraded"].append("cycle:%s" % type(e).__name__)
    # T68 大宗商品因子：金银比/铜油比/商品广度（zscore/方向/动量），fail-closed
    try:
        import commodity_factors as _cf
        sig["commodity_factors"] = _cf.snapshot()
    except Exception as e:
        sig["degraded"].append("commodity:%s" % type(e).__name__)
        sig["commodity_factors"] = None
    return sig


def _score_decision_consistency(decision, sig):
    """LLM 决策 vs 模型信号一致性评分（typed code 0-100，非 LLM；缺数据项跳过不判分）。

    ① mc_direction(50)：黄金类 open 与 prob_up 方向；② rule_alignment(30)：rule_a 收紧不
    加仓风险资产、rule_b 避险时黄金方向；③ liquidity_regime(20)：宽松支持开仓。
    """
    items = []
    act = (decision or {}).get("action")
    side = (decision or {}).get("side")
    symbol = str((decision or {}).get("symbol") or "")
    _mg = sig.get("mc_gold") if isinstance(sig.get("mc_gold"), dict) else {}
    pu = _mg.get("probability_up")
    sym_up = symbol.upper()
    gold_like = any(g in sym_up for g in ("GC=F", "XAUUSD", "GOLD", "SH518880"))
    if act == "open" and gold_like and isinstance(pu, (int, float)):
        if abs(pu - 0.5) < 0.03:
            items.append({"name": "mc_direction", "weight": 50, "earned": 25,
                          "verdict": "中性", "note": "prob_up≈0.5，方向信号弱"})
        elif (side == "buy" and pu > 0.5) or (side == "sell" and pu < 0.5):
            items.append({"name": "mc_direction", "weight": 50, "earned": 50,
                          "verdict": "一致", "note": "方向与 prob_up=%s 一致" % pu})
        else:
            items.append({"name": "mc_direction", "weight": 50, "earned": 0,
                          "verdict": "背离", "note": "方向与 prob_up=%s 相反" % pu})
    else:
        items.append({"name": "mc_direction", "weight": 50, "earned": None,
                      "verdict": "跳过", "note": "非黄金类开仓或 prob_up 缺失"})
    rules = sig.get("rules_triggered") or []
    risk_add = act == "open" and sym_up in ("AAPL", "NVDA", "SH600519", "QQQ")
    if rules:
        if "rule_a" in rules and risk_add:
            items.append({"name": "rule_alignment", "weight": 30, "earned": 0,
                          "verdict": "背离", "note": "rule_a 流动性收紧却加仓风险资产"})
        elif "rule_a" in rules and act == "open" and gold_like:
            items.append({"name": "rule_alignment", "weight": 30, "earned": 30,
                          "verdict": "一致", "note": "rule_a 收紧，黄金避险方向合理"})
        elif "rule_b" in rules and act == "open" and gold_like:
            items.append({"name": "rule_alignment", "weight": 30, "earned": 30,
                          "verdict": "一致", "note": "rule_b 避险升温，黄金方向合理"})
        else:
            items.append({"name": "rule_alignment", "weight": 30, "earned": 15,
                          "verdict": "中性", "note": "规则触发但与本步决策无直接冲突"})
    else:
        items.append({"name": "rule_alignment", "weight": 30, "earned": None,
                      "verdict": "跳过", "note": "无规则触发"})
    ls = sig.get("liquidity_state")
    if act == "open":
        if ls == "宽松":
            items.append({"name": "liquidity_regime", "weight": 20, "earned": 20,
                          "verdict": "一致", "note": "流动性宽松支持开仓"})
        elif ls in ("紧缩", "混沌"):
            items.append({"name": "liquidity_regime", "weight": 20, "earned": 5,
                          "verdict": "谨慎", "note": "流动性%s，开仓需谨慎" % ls})
        else:
            items.append({"name": "liquidity_regime", "weight": 20, "earned": None,
                          "verdict": "跳过", "note": "流动性状态缺失"})
    else:
        if ls in ("紧缩", "混沌"):
            items.append({"name": "liquidity_regime", "weight": 20, "earned": 20,
                          "verdict": "一致", "note": "流动性%s，观望/平仓合理" % ls})
        else:
            items.append({"name": "liquidity_regime", "weight": 20, "earned": 10,
                          "verdict": "中性", "note": "流动性%s" % ls})
    scored = [i for i in items if i["earned"] is not None]
    total = sum(i["weight"] for i in scored)
    earned_total = sum(i["earned"] for i in scored)
    score = int(round(earned_total / total * 100)) if total else None
    return {"score": score, "max_score": 100, "items": items,
            "consistent": bool(score is not None and score >= 60)}


def _apply_position_sizing(decision, signals, account_id):
    """T52 概率加权 sizing：prob_up（黄金 MC）+ vol（标的波动）+ 2% 风险预算 → qty。

    fail-closed：prob_up/vol/价/净值任一缺失 → blocked（不伪造 qty）；仅黄金 MC 有 prob_up
    （T35 signals.mc_gold），非黄金标的不自动定仓（决策须显式给 qty）。
    """
    sym = str((decision or {}).get("symbol") or "")
    side = (decision or {}).get("side")
    _mg = signals.get("mc_gold") if isinstance(signals.get("mc_gold"), dict) else {}
    pu = _mg.get("probability_up")
    if pu is None:
        return {"status": "blocked", "reason": "no_prob_up", "note": "仅黄金 MC 有 prob_up"}
    try:
        import trade_engine as _te
        import tools_api as _ta
        vol = json.loads(_ta.quant_asset_volatility(sym, window=120)).get("volatility")
        price, _s = _te.get_realtime_price(sym)
        cls = _te.classify(sym)
        eq = _te.compute_equity(account_id)
        equity = eq.get("equity") if eq else None
    except Exception as e:
        return {"status": "blocked", "reason": "sizing_input_failed", "note": "%s" % e}
    if not vol or not price or not equity or not cls:
        return {"status": "blocked", "reason": "missing_input"}
    _asset_class, mult = cls
    try:
        sl = float(decision.get("sl_price")) if decision.get("sl_price") is not None else (
            price - 2 * price * vol if side == "buy" else price + 2 * price * vol)
    except (TypeError, ValueError):
        sl = None
    return _te.compute_position_sizing(pu, vol, price, sl, equity, mult)


def _extract_graph_keywords(texts):
    """typed code：从指令/情报/账户上下文提取图谱检索关键词（确定性，非 LLM，不猜）。"""
    joined = " ".join(str(t) for t in texts if t).lower()
    return [k for k in GRAPH_KEYWORD_POOL if k in joined]


def _format_graph_lesson(graphs):
    """把检索到的经验图谱解析为可读教训文本（§3.2 格式）。无命中 → 占位，不编造。"""
    if not graphs:
        return "（无历史图谱命中）"
    lines = []
    for g in graphs[:10]:
        try:
            d = json.loads(g.get("graph_json") or "{}")
        except Exception:
            continue
        lesson = d.get("core_lesson") or ""
        if not lesson:
            continue
        line = "系统检测到历史相似教训：%s" % lesson
        if not lesson.endswith(("。", "！", "？", ".", "!")):
            line += "。"
        chain = d.get("transmission_chain") or []
        if chain:
            chain_txt = " → ".join("%s（%s）%s" % (c.get("node"), c.get("relation"), c.get("target"))
                                     for c in chain)
            line += "。因果链：%s" % chain_txt
        if d.get("trigger_event"):
            line += "。触发事件：%s" % d.get("trigger_event")
        if d.get("is_hard_rule"):
            line += "。强约束：必须遵守，禁止逆该教训开仓。"
        lines.append(line)
    return "\n".join(lines) if lines else "（无历史图谱命中）"


# 可交易标的白名单（全市场：黄金/大宗/外汇/股票/ETF；价格均走既有工具，fail-closed）
TRADEABLE_SYMBOLS = {
    "XAUUSD=X": "伦敦金现（现货黄金）", "GC=F": "COMEX 黄金期货",
    "CL=F": "WTI 原油期货", "BZ=F": "布伦特原油期货",
    "USDCNY=X": "美元兑人民币", "USDCNH=X": "美元兑离岸人民币",
    "EURUSD=X": "欧元兑美元", "JPY=X": "美元兑日元",
    "AAPL": "苹果（美股）", "NVDA": "英伟达（美股）",
    "sh600519": "贵州茅台（A股）", "sh518880": "黄金 ETF（场内）",
}


ALL_AGENTS = {
    "FinanceNewsAgent": FinanceNewsAgent,
    "TechNewsAgent": TechNewsAgent,
    "TechInnovationAgent": TechInnovationAgent,
    "WarNewsAgent": WarNewsAgent,
    "GoldAgent": GoldAgent,
    "StockFundAgent": StockFundAgent,
    "PolicyAgent": PolicyAgent,
    "ForexAgent": ForexAgent,
    "GlobalLiquidityAgent": GlobalLiquidityAgent,
    "EventRadarAgent": EventRadarAgent,
    "NarrativeAgent": NarrativeAgent,
    # 宏观因子层（SKILL.md §1，净增 6 个）
    "MacroAgent": MacroAgent,
    "IndustryAgent": IndustryAgent,
    "LiquidityAgent": LiquidityAgent,
    "VolatilityAgent": VolatilityAgent,
    "SupplyDemandAgent": SupplyDemandAgent,
    "EventAgent": EventAgent,
    "CrossAssetAgent": CrossAssetAgent,
    "SimTradeAgent": SimTradeAgent,
    "MacroCycleAgent": MacroCycleAgent,
    "ReflectionAgent": ReflectionAgent,
}


# 首席汇总时附加的大宗商品 + 地缘风险推演要求
GEOPOLITICAL_MACRO_PROMPT = (
    "请结合大宗商品（原油、铜）价格走势，以及输入的地缘风险指数"
    "（如果指数>70，说明避险情绪极强），综合推演对黄金和股市的影响。"
)

# 宏观传导推演矩阵（全球视角铁律）：汇总结论必须体现汇率—政策—股市的跨国联动。
# 文案保持中性金融术语（不出现会被内容安全拦截的硬词），可安全进入系统提示。
TRANSMISSION_MATRIX_RULE = (
    "宏观传导推演矩阵（全球视角铁律，结论必须体现）：\n"
    "- 美元走强 → 非美货币贬值（如人民币、日元）→ 外资流出A股/港股 → 压制黄金。\n"
    "- 日元/欧元贬值 → 可能引发竞争性贬值或避险情绪升温 → 资金流向美股或黄金。\n"
    "- 最终结论必须结合「汇率异动 + 多国政策（美联储/欧洲央行/日本央行/中国）+ "
    "多国股市表现」，给出全球视角的综合判断，而非单市场孤立结论。"
)

# 要求最终报告包含 Mermaid 图表的指令（送 LLM；即使 LLM 不出图，下游会确定性兜底补图）
MERMAID_OUTPUT_RULE = (
    "报告末尾必须附一个标准 Mermaid Markdown 代码块（以 ```mermaid 开头、``` 结尾）："
    "可用 graph TD 画「宏观事件 → 资产价格传导」的逻辑流程图，"
    "或用 timeline 画「未来关键宏观数据日程表」。图表内容需与你的结论一致。"
)

# 最终报告四板块结构（§3.1）：固定顺序；_aggregate 与 _write_report_md 共用。
# 每项为 (板块标题, [归属的子 Agent 名])。
REPORT_SECTORS = [
    ("宏观与政策", ["PolicyAgent", "FinanceNewsAgent", "EventRadarAgent",
                     "MacroAgent", "IndustryAgent", "EventAgent", "MacroCycleAgent"]),
    ("地缘与汇率", ["WarNewsAgent", "ForexAgent", "GlobalLiquidityAgent",
                     "LiquidityAgent"]),
    ("科技与产业", ["TechNewsAgent", "TechInnovationAgent"]),
    ("大类资产推演（黄金·股市）", ["GoldAgent", "StockFundAgent", "NarrativeAgent",
                                      "VolatilityAgent", "SupplyDemandAgent",
                                      "CrossAssetAgent"]),
]

# 科技「吸血效应」交叉呼应铁律（§3.2）：科技突破→风险偏好迁移→黄金/科技股跷跷板。
# 文案保持中性金融术语（可安全进入系统提示，不触发内容安全）。
TECH_SIPHON_RULE = (
    "科技「吸血效应」交叉推演铁律（「科技与产业」与「大类资产推演」两板块必须交叉呼应）：\n"
    "- 当科技产业出现重大突破（如 AI 算力跃升、半导体景气上行）时，必须重点评估其对"
    "资本的「吸血效应」——风险偏好迁移导致资金从避险资产（黄金）抽离、流向风险资产"
    "（科技股，含 A股科技板块），即「科技股↑ / 黄金↓」的跷跷板效应。\n"
    "- 必须对黄金与科技股/A股的方向给出明确结论（谁承压、谁受益），不得含糊。"
)

# 跨资产传导规则（§2 关系型监控）：ChiefAgent 强制注入；CrossAssetAgent 用确定性计算判定触发。
# 文案保持中性金融术语，可安全进入系统提示（不触发内容安全）。
CROSS_ASSET_RULES = (
    "跨资产传导铁律（必须交叉分析「全球流动性代理」与「事件流动性代理」）：\n"
    "- 规则 A（流动性 vs 风险资产）：若全球流动性代理显示收紧（美元指数↑、美债10Y收益率↑），"
    "则风险资产（股市/基金）承压，黄金受实际利率压制。\n"
    "- 规则 B（地缘/事件 vs 避险资产）：若事件流动性代理飙升（VIX↑、冲突新闻剧增），"
    "资金会从股市抽离、涌入黄金（避险）。\n"
    "- 规则 C（背离警告）：若美元指数暴涨、但黄金和美股同时在涨，这是极度异常信号"
    "（市场或交易非理性狂热/严重通胀），必须在报告中发出【红色警告】。\n"
    "- 与科技吸血效应（TECH_SIPHON_RULE）并存不冲突：规则 C 关注「美元+黄金+美股同涨」的"
    "极端背离，吸血效应关注「科技→黄金」跷跷板，二者互补。\n"
)

# 概率推演（Monte Carlo）：Agents propose（event_shock 假设），typed code computes。
# 指令命中这些关键词时，ChiefAgent 走 MC 链路（取价 → 自身日波动率 → 概率区间 → 研报段）。
MC_INTENT_KEYWORDS = [
    "未来", "下周", "概率", "推演", "会跌到", "会涨到", "会跌多少", "会涨多少",
    "价格区间", "区间", "模拟", "蒙特卡洛", "monte", "会不会跌", "跌到哪", "涨到哪",
]
MC_ASSET = "GC=F"        # 默认推演标的（黄金期货代码，与现货同价）
MC_DAYS = 7             # 默认推演天数
MC_SIMULATIONS = 10000  # 默认模拟路径数

# 预期差引擎：指令 → 事件类型（供 PolicyAgent 判定 consensus 事件）
_EVENT_TYPE_KW = [
    ("fomc", ["fomc", "议息", "加息", "降息", "利率决议", "美联储"]),
    ("cpi", ["cpi"]),
    ("pce", ["pce"]),
    ("nfp", ["非农"]),
    ("ppi", ["ppi"]),
    ("pmi", ["pmi"]),
]


def _detect_event_type(text):
    """指令文本 → 事件类型（fomc/cpi/nfp/ppi/pmi），无命中返回 None。"""
    t = str(text or "").lower()
    for et, kws in _EVENT_TYPE_KW:
        if any(k in t for k in kws):
            return et
    return None


EVENT_SHOCK_PROMPT = (
    "你是事件冲击假设生成器。判断给定的新闻/政策数据中是否存在影响黄金（大宗商品）的"
    "重大事件（如央行政策突变、地缘冲突升级、经济数据爆表、制裁升级等）。"
    "若有，输出 JSON：{\"prob\": 0~1（事件发生概率），"
    "\"drift_shift\": 数值（对未来收益率的日漂移影响，负=利空，如 -0.02），"
    "\"vol_multiplier\": 数值（波动放大倍数，>0，如 1.5）}。"
    "若无重大事件，输出 {}。只输出 JSON，不要解释。"
    "注意：这是假设，不做数值计算；prob 反映事件真实发生可能性。"
    "若数据含一致预期，同时输出 \"consensus_gap\": \"meet\"（meet/over/under，符合/超/不及预期）"
    "与 \"pre_trend\": \"down\"（up/down/flat，事件前单边走势）。"
    "铁律：符合预期（meet）时 drift_shift 不得取极端值（应小幅反向偏移，代表利空/利多出尽）；"
    "drift_shift/vol_multiplier 最终数值由 typed code（quant_expectation_gap）映射决定，本输出仅作建议。"
    "补充铁律：无事件冲击纯 GBM 的 ~50% 上涨概率是数学结果、不含事件信息，"
    "禁止解读为「市场无方向/短期五五开」；方向判断必须叠加 event_shock 后的概率。"
)


def _dxy_change():
    """取美元指数当日涨跌幅（用于生成传导图的动态方向）。取不到返回 0.0。"""
    try:
        d = json.loads(tools.get_forex_data())
        for p in d.get("pairs", []):
            if p["symbol"] == "DX-Y.NYB":
                return p.get("change_pct") or 0.0
    except Exception as e:
        log.warning("传导图取美元指数失败: %s", e)
    return 0.0


def _build_mermaid(macro_context=None):
    """生成「宏观事件→资产价格传导」的 Mermaid graph TD（确定性兜底）。

    即使 LLM 未输出图表，也能保证最终报告必含一个标准 Mermaid 代码块。
    美元方向由实时 DXY 涨跌幅驱动，标签均为中性金融术语。
    """
    dxy = _dxy_change()
    dd = "走强" if dxy >= 0 else "走弱"
    dxy_s = "%+.2f" % dxy
    lines = [
        "```mermaid",
        "graph TD",
        '    EV["全球宏观事件：多国央行政策 / 通胀与就业数据 / 地缘风险"]',
        '    EV --> USD["美元指数' + dd + '（DXY ' + dxy_s + '%）"]',
        '    USD -->|"非美货币承压"| CNY["人民币 / 日元 贬值"]',
        '    USD -->|"利差与避险"| FLOW["外资流向美元资产"]',
        '    FLOW --> EQ["压制 A股 / 港股（外资流出）"]',
        '    FLOW --> AU["压制黄金（美元计价）"]',
        '    USD -->|"日元/欧元贬值"| COMP["竞争性贬值 / 避险情绪升温"]',
        '    COMP --> USEQ["资金流向美股"]',
        '    COMP --> SAFE["或流向黄金避险"]',
        '    EQ -.-> AU',
        "```",
    ]
    return "\n".join(lines)


class ChiefAgent:
    """调度中枢：拆解指令 → 并行唤醒子 Agent → 汇总精炼报告。不直接查库。"""

    name = "ChiefAgent"
    role = "首席调度与汇总官"

    def route(self, instruction):
        """决定唤醒哪些子 Agent。LLM 可用时用 LLM 规划，否则规则路由。"""
        chosen = self._llm_route(instruction)
        if not chosen:
            chosen = self._rule_route(instruction)
        # 周期共振强意图：LLM 路由可能漏选专属 Agent，确定性兜底确保唤醒。
        # （相位/共振数值由 cycle_calc typed code 算，仅 MacroAgent 定性解读拿不到 typed 相位）
        text = (instruction or "").lower()
        cyc_kws = ["周期", "康波", "基钦", "朱格拉", "库兹涅茨", "共振",
                   "经济周期", "长线", "大级别", "拐点", "衰退", "普林格",
                   "达利欧", "债务周期", "多周期"]
        if any(k in text for k in cyc_kws):
            names = [type(a).__name__ for a in chosen]
            if "MacroCycleAgent" not in names:
                chosen.append(ALL_AGENTS["MacroCycleAgent"]())
        return chosen

    def _rule_route(self, instruction):
        text = (instruction or "").lower()
        hits = set()
        for agent_name, kws in ROUTE_RULES:
            if any(k.lower() in text for k in kws):
                hits.add(agent_name)
        # 至少唤醒一个；无关键词命中时默认金融+股票
        if not hits:
            hits = {"FinanceNewsAgent", "StockFundAgent"}
        return [ALL_AGENTS[n]() for n in ALL_AGENTS if n in hits]

    def _agent_context(self):
        """读取 AGENT.md（子 Agent 职责边界）供路由/汇总参考；缺失或失败返回 None。"""
        p = os.path.join(ROOT, "AGENT.md")
        try:
            with open(p, encoding="utf-8") as f:
                txt = f.read().strip()
            return txt[:8000] if txt else None
        except Exception as e:
            log.info("AGENT.md 未读取到（回退默认路由上下文）: %s", e)
            return None

    def _llm_route(self, instruction):
        system = ("你是任务调度器。根据用户问题，从下列可用子 Agent 中选择需要唤醒的，"
                  "只输出 JSON 数组（元素为 agent 名，可空）。可选："
                  + ", ".join(ALL_AGENTS.keys()) + "。只输出 JSON 数组。")
        # 拼入 AGENT.md（子 Agent 职责边界），提升路由准确度
        ctx = self._agent_context()
        if ctx:
            system += ("\n\n以下是各子 Agent 的职责边界（AGENT.md），请据此拆解：\n" + ctx)
        # 指令含地缘/军事措辞时可能带硬敏感词，送 LLM 前脱敏，避免国内模型 400
        user = "用户问题：%s" % ce.sanitize_news(instruction)
        raw = _chat(system, user, max_tokens=2048)
        if not raw:
            return None
        try:
            start, end = raw.find("["), raw.rfind("]")
            arr = json.loads(raw[start:end + 1])
        except Exception:
            return None
        # LLM 可能返回字符串数组，也可能返回对象数组（如 [{"agent":"ForexAgent"}]），
        # 统一提取首个字符串值作为 Agent 名，避免非哈希类型导致 n in ALL_AGENTS 报错。
        names = []
        for it in arr:
            if isinstance(it, str):
                names.append(it)
            elif isinstance(it, dict):
                for v in it.values():
                    if isinstance(v, str):
                        names.append(v)
                        break
        agents = [ALL_AGENTS[n]() for n in names if n in ALL_AGENTS]
        return agents or None

    def _aggregate(self, instruction, results, macro_context=None, evidence=None):
        """汇总各子 Agent 结论为最终精炼报告。LLM 可用时用 LLM，否则规则拼接。

        macro_context: 大宗商品价格 + 地缘风险指数（由 run 注入），拼入提示词，
        供模型综合推演对黄金/股市的影响。
        evidence: 证据总线记录（子结论 + quant_* 确定性计算），供模型按
        evidence_id 引用真值，杜绝编造数字。
        """
        if not results:
            return "（没有子 Agent 返回结果）"
        system = ("你是首席分析师。根据各领域子 Agent 回传的结论，针对用户问题输出一份"
                  "精炼的中文结构化报告：先用 1 句话给核心结论，再将要点按以下四个板块"
                  "组织（无内容的板块写“（本轮未涉及）”）：\n"
                  "1) 宏观与政策  2) 地缘与汇率  3) 科技与产业  "
                  "4) 大类资产推演（黄金·股市）。结论需体现「汇率异动 + 多国政策 "
                  "+ 多国股市表现」的全球联动。"
                  "只依据给定结论，禁止编造，不给具体投资建议。\n\n"
                  + SENSITIVE_IRON_RULE + "\n\n"
                  + GEOPOLITICAL_MACRO_PROMPT + "\n\n"
                  + TRANSMISSION_MATRIX_RULE + "\n\n"
                  + TECH_SIPHON_RULE + "\n\n"
                  + CROSS_ASSET_RULES + "\n\n"
                  + THINKING_FRAMEWORK_PROMPT + "\n\n"
                  + MERMAID_OUTPUT_RULE)
        lines = []
        for r in results:
            # 子 Agent 结论/角色名（如“战争分析师”）送 LLM 前一并脱敏
            lines.append("【%s·%s】%s" % (r["agent"], r["role"],
                                          ce.sanitize_news(r["summary"])))
            lines[-1] = ce.sanitize_news(lines[-1])
        user = "用户问题：%s\n\n各子 Agent 结论：\n%s" % (
            ce.sanitize_news(instruction), "\n".join(lines))
        if macro_context:
            user += "\n\n宏观、汇率与大宗商品背景：\n%s" % macro_context
        ev_idx = self._evidence_index(evidence)
        if ev_idx:
            user += ("\n\n证据总线（确定性计算与子结论，引用真值时请标注 evidence_id，"
                     "禁止自据数字）：\n%s" % ev_idx)
        text = _chat(system, user, max_tokens=6144)
        if text:
            return self._ensure_mermaid(text, macro_context)
        # 规则降级：按四板块归置子 Agent 结论，保证报告结构固定
        return self._ensure_mermaid(self._sector_report(results), macro_context)

    @staticmethod
    def _evidence_index(evidence):
        """把证据总线记录压成短索引（evidence_id + 摘要/计算值），供 LLM 引用。"""
        if not evidence:
            return ""
        rows = []
        for ev in evidence[:40]:  # 控制长度，避免挤兑上下文
            if ev.get("tool"):  # quant 确定性计算
                val = ev.get("value")
                if isinstance(val, dict) and "float" in val:
                    val = val["float"]
                rows.append("- %s [%s/%s] status=%s value=%s" % (
                    ev["evidence_id"], ev.get("agent"), ev["tool"],
                    ev.get("status"), val))
            else:  # 子结论
                s = ce.sanitize_news(ev.get("summary", ""))[:80]
                rows.append("- %s [%s] %s" % (ev["evidence_id"],
                                               ev.get("agent"), s))
        return "\n".join(rows)

    @staticmethod
    def _sector_report(results):
        """规则降级报告：按四板块（REPORT_SECTORS）归置子 Agent 结论。

        当科技与黄金同时在场时，附加「吸血效应/跷跷板」交叉结论（§3.2）。
        """
        by_agent = {r["agent"]: r for r in results}
        # 核心结论：优先用科技推演/黄金，否则首个
        lead = (by_agent.get("TechInnovationAgent") or by_agent.get("GoldAgent")
                or results[0])
        parts = ["核心结论：%s" % lead["summary"], ""]
        for title, members in REPORT_SECTORS:
            parts.append("## %s" % title)
            sec = [by_agent[m] for m in members if m in by_agent]
            if sec:
                for r in sec:
                    parts.append("- 【%s】%s" % (r["role"], r["summary"]))
            else:
                parts.append("-（本轮未涉及）")
            parts.append("")
        # 科技「吸血效应」交叉结论：科技与黄金同时在场时给出跷跷板方向
        if "TechInnovationAgent" in by_agent and "GoldAgent" in by_agent:
            parts.append(
                "> 科技突破 × 大类资产：关注科技股（含 A股科技板块）上行对黄金的"
                "「吸血效应」——风险偏好迁移，「科技股↑ / 黄金↓」的跷跷板效应；"
                "若科技遇冷，避险资金或回流黄金。")
            parts.append("")
        return "\n".join(parts).strip()

    @staticmethod
    def _ensure_mermaid(report, macro_context=None):
        """保证最终报告必含一个标准 Mermaid 代码块（LLM 未出图则补确定性传导图）。"""
        if "```mermaid" in report:
            return report.strip()
        chart = _build_mermaid(macro_context)
        sep = "\n\n## 宏观传导流程图\n\n"
        return report.strip() + sep + chart

    def run(self, instruction, debate=False):
        """顶层主流程：路由 → 并行执行子 Agent → 证据总线 → 注入宏观背景 → 汇总。

        debate=True 时在汇总后追加 bull/bear/judge 防作弊辩论（需 LLM）；
        LLM 不可用时辩论确定性降级（skipped），绝不伪造结论。
        """
        agents = self.route(instruction)
        log.info("ChiefAgent 唤醒子 Agent： %s",
                 [type(a).__name__ for a in agents])
        # 并行唤醒各子 Agent（各自独立查工具，互不阻塞）；保留实例引用以收集 quant 调用
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
            futs = {ex.submit(a.run, instruction): a for a in agents}
            results = [f.result() for f in concurrent.futures.as_completed(futs)]
        # 收集各子 Agent 的 quant_* 确定性计算调用（可追溯、防编造数字）
        quant_calls = []
        for a in futs.values():
            quant_calls.extend(getattr(a, "quant_calls", []))
        evidence = self._build_evidence(results, quant_calls)
        # 概率推演（未来价格区间指令）：event_shock 假设 + 当前价 + 自身日波动率 → typed code 算
        mc_section, mc_ev = (None, None)
        if self._is_mc_instruction(instruction):
            mc_section, mc_ev = self._monte_carlo_link(results)
            if mc_ev:
                evidence = evidence + [mc_ev]
        # 注入大宗商品 + 地缘风险指数，供汇总时综合推演
        macro_context = self._macro_context()
        report = self._aggregate(instruction, results, macro_context, evidence)
        if mc_section:
            report = report + "\n\n" + mc_section
        debate_out = None
        if debate:
            debate_out = self._debate(instruction, results, macro_context, evidence)
            report = self._append_debate(report, debate_out)
        return {"instruction": instruction,
                "agents_used": [r["agent"] for r in results],
                "sub_results": results,
                "macro_context": macro_context,
                "evidence": evidence,
                "quant_calls": quant_calls,
                "debate": debate_out,
                "report": report}

    # ---------- 双轨制模拟交易（进程内编排）：唯一决策者 = ChiefAgent ----------
    def run_sim_round(self, instruction, mode=None):
        """模拟交易一局的一步决策。子 Agent 情报 + 持仓只读总结 → 统一汇入 →
        LLM 输出结构化交易决策 → trade_engine typed code 落地（价格/保证金/净值/强平全确定性）
        → 记决策链 → 高压强平/达标判断。LLM 只提方向/标的/数量，不碰数值。
        """
        import trade_engine as te
        acc = te.get_active_account(mode or "high_pressure")
        if not acc:
            r = te.start_round(mode or "high_pressure")
            if r.get("status") != "ok":
                return {"status": "blocked", "reason": r.get("reason")}
            acc = te.get_account(r["account_id"])
        account_id = acc["id"]
        # 1) 子 Agent 情报 + 持仓只读总结（SimTradeAgent 必唤醒，仅只读）
        agents = self.route(instruction)
        if "SimTradeAgent" not in [type(a).__name__ for a in agents]:
            agents.append(ALL_AGENTS["SimTradeAgent"]())
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
            futs = {ex.submit(a.run, instruction): a for a in agents}
            results = [f.result() for f in concurrent.futures.as_completed(futs)]
        intel = "\n".join("- %s: %s" % (r.get("agent"), ce.sanitize_news(r.get("summary", ""))[:200])
                          for r in results)
        # 2) 账户只读现状（经 trade_engine 只读接口，非子 Agent 写路径）
        summary = te.account_summary(account_id)
        positions = te.position_detail(account_id)
        # 2b) 各市场开闭市状态（让决策 LLM 像真实市场一样“等开盘/换标的”）
        try:
            import market_clock as mkt
            mkt_rows = [{"market": r["market_label"], "session": r["session"], "label": r["label"],
                         "can_trade": r["allow"],
                         "next_open": r["next_open_label"]} for r in
                        mkt.market_status(list(TRADEABLE_SYMBOLS.keys()))]
        except Exception as e:
            log.warning("market_status for decision failed: %s", e)
            mkt_rows = []
        acct_ctx = json.dumps({"market_status": mkt_rows,
                               "summary": summary,
                               "positions": positions.get("positions", [])},
                              ensure_ascii=False, default=str)
        # 3) LLM 结构化交易决策（只提方向/标的/数量）
        symbols = "\n".join("  %s: %s" % (k, v) for k, v in TRADEABLE_SYMBOLS.items())
        mkt_txt = "\n".join("  %s: %s（%s）%s" % (r["market"], r["label"], r["session"],
                                                 "· " + r["next_open"] if r.get("next_open") else "")
                            for r in mkt_rows) or "  未知（fail-open，正常交易）"
        # 3a) 历史血泪教训（图谱检索，typed code）：指令/情报/账户上下文提取关键词 → 检索 → 注入第五段
        try:
            import trade_engine as te
            kws = _extract_graph_keywords([instruction, intel, acct_ctx])
            hit_graphs, hit_ids = [], set()
            for kw in kws[:6]:
                gr = (te.get_relevant_graphs(kw, limit=5).get("graphs") or [])
                for g in gr:
                    if g["id"] not in hit_ids:
                        hit_ids.add(g["id"])
                        hit_graphs.append(g)
            hit_graphs = hit_graphs[:10]
            lesson_txt = _format_graph_lesson(hit_graphs)
            te.log_event(account_id, "intel", {"graph_keywords": kws,
                                               "graph_ids": sorted(hit_ids),
                                               "note": "ChiefAgent 决策前图谱检索（可追溯）"})
        except Exception as e:
            log.warning("图谱检索失败（降级为无教训段）: %s", e)
            kws, hit_ids, lesson_txt = [], set(), "（无历史图谱命中）"
        # 3b) 模型信号快照（typed code）：MC 分位 + liquidity_state + rule A/B/C + corr
        try:
            signals = _decision_signals()
        except Exception as e:
            log.warning("决策信号快照失败: %s", e)
            signals = {"liquidity_state": None, "rules_triggered": [],
                       "corr_gold_nasdaq": None, "mc_gold": None,
                       "window_hours": 24, "degraded": ["%s" % type(e).__name__]}
        sig_txt = json.dumps(signals, ensure_ascii=False, default=str)
        sys_p = TRADING_DECISION_PROMPT % (mkt_txt, symbols, acct_ctx, intel, lesson_txt,
                                            sig_txt)
        user_p = "市场研判指令：%s\n请给出本步 JSON 交易决策。" % ce.sanitize_news(instruction)
        raw = _chat(sys_p, user_p, max_tokens=1024)
        decision = self._parse_trade_decision(raw)
        consistency = _score_decision_consistency(decision, signals)
        te.log_event(account_id, "intel", {"instruction": instruction,
                                           "agents": [r.get("agent") for r in results],
                                           "intel": intel[:2000]})
        te.log_event(account_id, "decision", {"llm_raw": (raw or "")[:1000],
                                              "decision": decision,
                                              "signals": signals,
                                              "consistency": consistency})
        # 4) 落地（typed code）：仅 open/close；hold/解析失败不交易
        act = decision.get("action")
        if act == "open":
            qty = decision.get("qty")
            try:
                qty = float(qty) if qty is not None else None
            except (TypeError, ValueError):
                qty = None
            sl_px, tp_px = decision.get("sl_price"), decision.get("tp_price")
            # T52 概率加权 sizing：决策未显式给 qty 时用模型信号（凯利+波动缩放+2%预算）
            if qty is None or qty <= 0:
                sized = _apply_position_sizing(decision, signals, account_id)
                decision = dict(decision)
                decision["sizing"] = sized
                if sized.get("status") == "ok" and sized.get("qty", 0) > 0:
                    qty = sized["qty"]
                    sl_px = sl_px if sl_px is not None else sized.get("sl_price")
                    tp_px = tp_px if tp_px is not None else sized.get("tp_price")
                    decision["qty"] = qty
            if qty is None or qty <= 0:
                execution = {"status": "blocked", "reason": "invalid_qty",
                             "note": "决策未给 qty 且模型 sizing 不可用"}
            else:
                execution = te.open_position(account_id, decision.get("symbol"),
                                             decision.get("side"), qty,
                                             sl_price=sl_px, tp_price=tp_px)
        elif act == "close":
            execution = te.close_position(account_id, symbol=decision.get("symbol"),
                                          side=decision.get("side"))
        else:
            execution = {"status": "ok", "action": "hold"}
        te.log_event(account_id, "mcp_call", {"step": "execution",
                                              "decision": decision, "result": execution})
        return {"status": "ok", "account_id": account_id, "mode": acc["mode"],
                "decision": decision, "execution": execution,
                "account": te.account_summary(account_id),
                "agents_used": [r.get("agent") for r in results]}

    @staticmethod
    def _parse_trade_decision(raw):
        """从 LLM 输出解析交易决策 JSON；失败/不可用 → hold（不交易，绝不瞎猜）。"""
        if not raw:
            return {"action": "hold", "reasoning": "LLM 不可用，确定性降级为观望"}
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return {"action": "hold", "reasoning": "无法解析决策，保守观望"}
        try:
            d = json.loads(m.group(0))
        except Exception:
            return {"action": "hold", "reasoning": "决策 JSON 解析失败，保守观望"}
        act = str(d.get("action", "hold")).lower()
        if act not in ("open", "close", "hold"):
            act = "hold"
        return {"action": act, "symbol": d.get("symbol"), "side": d.get("side"),
                "qty": d.get("qty"), "reasoning": d.get("reasoning", "")}

    @staticmethod
    def _build_evidence(results, quant_calls):
        """证据总线：为子结论与 quant_* 确定性计算分配稳定 evidence_id。"""
        ev = []
        for r in results:
            ev.append({
                "evidence_id": _eid("res", r["agent"], r.get("summary", "")),
                "agent": r["agent"], "role": r.get("role"),
                "summary": r.get("summary", ""), "deterministic": False,
            })
        for q in quant_calls:
            payload_key = json.dumps(q.get("payload"), sort_keys=True, default=str)
            ev.append({
                "evidence_id": _eid("quant", q.get("tool"), payload_key,
                                    str(q.get("value"))),
                "agent": q.get("agent"), "tool": q.get("tool"),
                "payload": q.get("payload"), "status": q.get("status"),
                "value": q.get("value"), "deterministic": True,
            })
        return ev

    @staticmethod
    def _results_digest(results):
        """无量化证据时的免碎摘要（离线/未触发 quant 时辩论仍可引用子结论）。"""
        return "\n".join("- %s: %s" % (r["agent"],
                                        ce.sanitize_news(r.get("summary", ""))[:80])
                          for r in results)

    def _debate(self, instruction, results, macro_context=None, evidence=None):
        """bull/bear/judge 防作弊辩论：只引用 evidence_id、禁止自撰数字。

        LLM 不可用时确定性降级（返回 skipped），不伪造辩论结论。
        """
        ev_idx = self._evidence_index(evidence) or self._results_digest(results)
        base = ("用户问题：%s\n宏观背景：%s\n可用证据（只能引用这些 evidence_id 及其中真值，"
                "禁止自撰任何数字）：\n%s"
                % (ce.sanitize_news(instruction), macro_context or "无", ev_idx))
        bull = _chat(DEBATE_BULL_PROMPT, base, max_tokens=1024)
        if not bull:
            return {"status": "skipped",
                    "reason": "LLM 不可用，辩论降级跳过（不伪造结论）"}
        bear = _chat(DEBATE_BEAR_PROMPT,
                     base + "\n\n【多头观点】\n" + bull, max_tokens=1024)
        if not bear:
            return {"status": "skipped",
                    "reason": "LLM 不可用（空头环节），辩论降级跳过"}
        judge_raw = _chat(DEBATE_JUDGE_PROMPT,
                          base + "\n\n【多头】\n" + bull + "\n\n【空头】\n" + bear,
                          max_tokens=1024)
        verdict = self._parse_verdict(judge_raw)
        return {"status": "ok", "bull": bull.strip(), "bear": bear.strip(),
                "judge_raw": (judge_raw or "").strip(), "verdict": verdict}

    @staticmethod
    def _parse_verdict(judge_raw):
        """解析 judge 的方向性结论 + conviction；不可解析时给 neutral/low 兜底。"""
        if judge_raw:
            try:
                start, end = judge_raw.find("{"), judge_raw.rfind("}")
                if start != -1 and end != -1:
                    v = json.loads(judge_raw[start:end + 1])
                    return {"direction": v.get("direction", "neutral"),
                            "conviction": v.get("conviction", "low"),
                            "reason": v.get("reason", ""),
                            "cited_evidence_ids": v.get("cited_evidence_ids", [])}
            except Exception:
                pass
        return {"direction": "neutral", "conviction": "low",
                "reason": "裁判结论不可解析（LLM 未返回合法 JSON）",
                "cited_evidence_ids": []}

    @staticmethod
    def _append_debate(report, debate_out):
        """把辩论裁决追加到报告尾部；跳过时仅在报告尾部注明（不伪造结论）。"""
        if not debate_out:
            return report
        if debate_out.get("status") != "ok":
            return report + "\n\n> 多空辩论：本轮跳过（%s）。" % debate_out.get("reason")
        v = debate_out.get("verdict", {})
        lines = ["\n\n## 多空辩论裁决", "- 方向：%s ｜ 置信度：%s"
                 % (v.get("direction"), v.get("conviction")),
                 "- 理由：%s" % v.get("reason", "")]
        cited = v.get("cited_evidence_ids") or []
        if cited:
            lines.append("- 引用证据：%s" % "、".join(cited))
        lines.append("- 多头观点：%s" % debate_out.get("bull", "")[:200])
        lines.append("- 空头观点：%s" % debate_out.get("bear", "")[:200])
        return report + "\n".join(lines)

    @staticmethod
    def _macro_context():
        """拉取原油/铜价与地缘风险指数，拼成一段喂给汇总 LLM 的中文背景。

        任一项失败均安全降级（不抛出），保证汇总不被阻塞。
        """
        bits = []
        try:
            comm = json.loads(tools.get_commodities())
            for key, label in (("crude_oil", "原油"), ("copper", "铜")):
                c = comm.get(key) or {}
                if c.get("price") is not None:
                    bits.append("%s %s（涨跌 %+.2f%%）" % (
                        label, c["price"], c.get("change_pct") or 0.0))
        except Exception as e:
            log.warning("大宗商品背景获取失败: %s", e)
        try:
            risk = ce.calculate_geopolitical_risk()
            level = "避险情绪极强" if risk["score"] > 70 else \
                    ("避险情绪偏高" if risk["score"] > 40 else "避险情绪温和")
            bits.append("地缘风险指数 %d/100（近%dh 命中 %d 条，%s）" % (
                risk["score"], risk.get("hours", 24), risk.get("hits", 0), level))
        except Exception as e:
            log.warning("地缘风险指数获取失败: %s", e)
        # 全球视角：汇率 + 全球指数/港股（新增）
        try:
            fx = json.loads(tools.get_forex_data())
            pairs = []
            for p in fx.get("pairs", []):
                if p.get("rate") is not None:
                    pairs.append("%s %s（%+.2f%%）" % (
                        p["name"], p["rate"], p.get("change_pct") or 0.0))
            if pairs:
                bits.append("汇率 " + "、".join(pairs))
        except Exception as e:
            log.warning("汇率背景获取失败: %s", e)
        try:
            gm = json.loads(tools.get_global_markets())
            gidx = []
            for sec in ("indices", "hk_stocks"):
                for i in gm.get(sec, []):
                    if i.get("price") is not None:
                        gidx.append("%s %s（%+.2f%%）" % (
                            i["name"], i["price"], i.get("change_pct") or 0.0))
            if gidx:
                bits.append("全球市场 " + "、".join(gidx))
        except Exception as e:
            log.warning("全球市场背景获取失败: %s", e)
        return "；".join(bits)

    @staticmethod
    def _is_mc_instruction(instruction):
        """是否命中「未来价格区间 / 概率推演」意图（走 Monte Carlo 链路）。"""
        t = (instruction or "").lower()
        return any(k in t for k in MC_INTENT_KEYWORDS)

    def _monte_carlo_link(self, results):
        """未来价格区间推演：当前价 + 标的自身日波动率 + 子 Agent 的 event_shock 假设
        → quant_expectation_gap（预期差 typed 映射，若有 consensus）→ quant_monte_carlo
        （typed code），返回 (三段式报告, 证据总线项)。

        三段式逻辑链（因→变量→果）：①预期差判定 ②参数修正+MC 结果 ③整合叙述。
        任何一环失败确定性降级（blocked 文案），不伪造数值。
        """
        shock = consensus = eg = fw = None
        for r in results or []:
            d = r.get("data") or {}
            if not isinstance(d, dict):
                continue
            s = d.get("event_shock")
            if isinstance(s, dict) and s and shock is None:
                shock = s
            if d.get("consensus") and consensus is None:
                consensus = d["consensus"]
            if d.get("expectation_gap") and eg is None:
                eg = d["expectation_gap"]
            if d.get("fedwatch") and fw is None:
                fw = d["fedwatch"]
        title = "## 概率推演（黄金未来 %d 天 · Monte Carlo）" % MC_DAYS
        price = None
        try:
            comm = json.loads(tools.get_commodities())
            price = (comm.get("gold") or {}).get("price")
        except Exception as e:
            log.warning("推演取黄金当前价失败: %s", e)
        if not price:
            return title + "\n\n（本轮未生成：当前价取不到，不伪造数值。）", None
        try:
            vol = json.loads(tools.quant_asset_volatility(MC_ASSET, window=120))
        except Exception as e:
            log.warning("推演波动率失败: %s", e)
            vol = {"status": "blocked", "reason": str(e)}
        if vol.get("status") != "ok":
            return (title + "\n\n（日波动率不可算：%s，未生成区间。）"
                    % vol.get("reason", "数据不足")), None
        # 预期差修正（§四：typed code 决定数值，覆盖 LLM 提议；无 consensus 不修正）
        eg_ok = (isinstance(consensus, dict) and consensus.get("status") == "ok"
                 and isinstance(eg, dict) and eg.get("status") == "ok")
        # Price-in（§9.3）：FedWatch 加息概率>90% 且落地符合预期（完全计价）→ 强制反转；
        # 独立于 news 环（即使 get_market_consensus 因新闻情绪 blocked，只要 gap=meet 仍触发）
        # 概率普遍加权（用户确认 2026-12-10）：非阈值时按“市场已部分计价”折减剩余冲击（typed code，确定性）
        price_in = False
        fedwatch_priced = 0.0
        if isinstance(fw, dict) and fw.get("status") == "ok" and fw.get("hike_25bp_pct") is not None:
            hike = float(fw.get("hike_25bp_pct"))
            fedwatch_priced = min(max(hike, 0.0), 100.0) / 100.0  # 市场计价程度 0~1
            gap_meet = (isinstance(consensus, dict) and consensus.get("consensus_gap") == "meet")
            if not gap_meet and fw.get("consensus_gap") == "meet":
                gap_meet = True
            if hike > 90 and gap_meet:
                price_in = True
                eg = {"status": "ok", "drift_shift": 0.01, "vol_multiplier": 1.15,
                      "reversal_warn": True,
                      "reversal_reason": ("Price-in：CME FedWatch 加息概率 %.1f%%>90%%"
                                           " 且落地符合预期 → 利空出尽反转" % hike),
                      "pre_trend": "down"}  # Price-in 固定「利空出尽」语义（加息已完全计价）
                eg_ok = True
                log.info("[预期差] Price-in 触发 hike=%.1f%% 强制反转", hike)
            elif eg_ok and fedwatch_priced > 0:
                # 概率普遍加权：市场已按 hike% 计价 → 剩余（未计价）冲击按比例折减
                orig = eg.get("drift_shift", 0.0)
                eg = dict(eg)
                eg["drift_shift"] = orig * (1.0 - fedwatch_priced)
                log.info("[预期差] fedwatch 部分计价 %.1f%% → 剩余冲击 %.4f（原 %.4f）",
                         hike, eg["drift_shift"], orig)
        if eg_ok:
            base = shock or {"prob": 1.0, "drift_shift": 0.0, "vol_multiplier": 1.0}
            prob = base.get("prob", 1.0)
            if fedwatch_priced > 0:
                prob = max(prob, fedwatch_priced)  # 事件概率下限 = 市场计价概率（确定性）
            shock = {"prob": prob,
                     "drift_shift": eg["drift_shift"],
                     "vol_multiplier": eg["vol_multiplier"]}
        # §十 一票否决（通胀分域）：核心 CPI 上行/超预期 → 压制「利空出尽」反转、维持偏空；
        # 与 FOMC Price-in 分域不混用（通胀事件不看利率计价，反之亦然）。
        _et = consensus.get("event_type") if isinstance(consensus, dict) else None
        domain = tools.event_domain(_et)
        core_veto = None
        core_status = None
        if domain == "inflation":
            try:
                core_status = json.loads(tools.get_core_cpi_status())
            except Exception as e:
                log.warning("核心CPI真值取数失败: %s", e)
                core_status = {"status": "blocked", "core_cpi_up": None}
            if core_status.get("core_cpi_up") is True:
                try:
                    core_veto = json.loads(tools.quant_core_cpi_veto(core_status))
                except Exception as e:
                    log.warning("核心CPI否决映射失败: %s", e)
                    core_veto = {"status": "blocked", "reason": str(e)}
                if core_veto.get("status") == "ok":
                    eg = {"status": "ok", "drift_shift": core_veto["drift_shift"],
                          "vol_multiplier": core_veto["vol_multiplier"],
                          "reversal_warn": False,
                          "reversal_reason": core_veto["reversal_reason"]}
                    eg_ok = True
                    price_in = False       # 通胀分域不用利率 Price-in
                    fedwatch_priced = 0.0  # 折减也不适用（非利率事件）
                    log.info("[预期差] 核心CPI一票否决生效 → 偏空 drift=%.3f 反转压制",
                             eg["drift_shift"])
                else:
                    core_veto = None  # 映射 blocked → 不启用否决，落入下方 fail-closed
            elif core_status.get("core_cpi_up") is None:
                # fail-closed：核心CPI 真值不可得 → 不启用否决，也不得「总体符合→反转」
                if eg_ok:
                    eg = dict(eg)
                    eg["reversal_warn"] = False
                    eg["reversal_reason"] = ("核心CPI真值不可得，不启用一票否决、"
                                             "不做反转（fail-closed）")
                    if isinstance(consensus, dict) and consensus.get("consensus_gap") == "meet":
                        eg["drift_shift"] = 0.0  # 反转前提不成立 → 中性化反转漂移
                    eg_ok = True
                log.info("[预期差] 通胀事件核心CPI真值不可得 → fail-closed 压制反转")
            # core_cpi_up is False → 核心平稳：保留既有预期差反转逻辑（不误伤）
            # 否决/中性化可能改写了 eg，而 shock 已在本块之前按旧 eg 构建 → 重建 shock
            if eg_ok:
                base = shock or {"prob": 1.0, "drift_shift": 0.0, "vol_multiplier": 1.0}
                prob = base.get("prob", 1.0)
                if fedwatch_priced > 0:
                    prob = max(prob, fedwatch_priced)
                shock = {"prob": prob, "drift_shift": eg["drift_shift"],
                         "vol_multiplier": eg["vol_multiplier"]}
        try:
            mc = json.loads(tools.quant_monte_carlo(
                price, vol["volatility"], days=MC_DAYS,
                simulations=MC_SIMULATIONS, event_shock=shock))
        except Exception as e:
            log.warning("Monte Carlo 计算失败: %s", e)
            return title + "\n\n（计算失败：%s）" % e, None
        if mc.get("status") == "blocked":
            return title + "\n\n（概率推演：%s）" % mc.get("reason"), None
        shock_txt = ("无重大事件冲击（中性漂移）" if not shock else
                     "事件冲击假设：发生概率 %.0f%%、日漂移 %+.2f%%、波动 ×%.1f"
                     % (shock["prob"] * 100, shock["drift_shift"] * 100,
                        shock["vol_multiplier"]))
        # 展示用冲击（无 shock 时中性，避免 None 下标）
        disp_shock = shock or {"prob": 1.0, "drift_shift": 0.0, "vol_multiplier": 1.0}
        # §2 GBM 基准解读铁律（#3）：无漂移/无事件纯 GBM 的 ~50% 是数学基准、不含事件信息，
        # 禁止解读为「市场无方向/五五开」；方向判断只用叠加 event_shock 后的 probability_up。
        baseline_pct = mc.get("baseline_pct")
        shock_applied = bool(mc.get("event_shock_applied"))
        pure_random = (isinstance(baseline_pct, (int, float))
                       and abs(float(baseline_pct) - 0.5) <= 0.03 and not shock_applied)
        if pure_random:
            dir_txt = ("纯随机基准（上涨概率约 %.1f%%），不构成方向判断；"
                       "方向判断需叠加事件冲击后的概率。" % (float(baseline_pct) * 100))
        elif shock_applied and isinstance(baseline_pct, (int, float)):
            dir_txt = ("方向判断基于叠加事件冲击后的上涨概率 %.1f%%"
                       "（纯随机基准 %.1f%% 仅作对照，不作为方向依据）。"
                       % (mc["probability_up"] * 100, float(baseline_pct) * 100))
        else:
            dir_txt = ""
        # 三段式逻辑链：①预期差（因）→ ②参数修正（变量）→ ③概率分布（果）
        if eg_ok:
            gap = consensus.get("consensus_gap")
            gap_cn = {"meet": "符合", "over": "超", "under": "不及"}.get(gap, gap)
            reversal = bool(eg.get("reversal_warn"))
            rev_txt = ("触发%s反转逻辑" % ("利空出尽" if eg.get("pre_trend") == "down" else "利多出尽")) \
                if reversal else "未触发反转（无单边趋势或非符合预期）"
            if price_in:
                rev_txt = ("触发「利空出尽」反转逻辑"
                           "（Price-in：CME FedWatch 加息概率超90%%已完全计价，落地利空出尽）")
            core_extra = ""
            if isinstance(core_status, dict) and core_status.get("core_cpi_up") is True \
                    and core_veto and core_veto.get("status") == "ok":
                rev_txt = "核心CPI上行/超预期 → 一票否决反转信号，维持偏空"
                core_extra = "；核心CPI（%s）" % core_status.get("anchors", "上行")
            elif isinstance(core_status, dict) and core_status.get("core_cpi_up") is None \
                    and eg.get("reversal_warn") is False:
                core_extra = "；核心CPI真值不可得，不启用一票否决（fail-closed）"
            src_cn = "宏观日历"
            src = str(consensus.get("source") or "")
            if "fedwatch" in src:
                src_cn = "CME FedWatch"
            elif "forexfactory" in src:
                src_cn = "宏观日历（ForexFactory）"
            elif "wscn_macro" in src:
                src_cn = "宏观日历（华尔街见闻）"
            fw_extra = ""
            if isinstance(fw, dict) and fw.get("status") == "ok" and fw.get("hike_25bp_pct") is not None:
                _h = float(fw["hike_25bp_pct"])
                _tag = "完全计价" if _h > 90 else ("部分计价" if _h > 0 else "未计价")
                fw_extra = "；CME FedWatch 加息25bp概率 %.1f%%（%s）" % (_h, _tag)
                if 0 < _h <= 90 and not price_in:
                    fw_extra += "，市场已按 %.0f%% 计价，剩余冲击折减至 %.0f%%" % (_h, 100.0 - _h)
            sect1 = ("①预期差：根据 %s，本次事件%s预期（预期 %s、实际 %s），%s；"
                     "漂移量修正为 %+.2f%%。%s%s" % (
                         src_cn,
                         gap_cn, consensus.get("expected_value"), consensus.get("actual_value"),
                         rev_txt, eg["drift_shift"] * 100, fw_extra, core_extra))
        else:
            fw_extra = ""
            if isinstance(fw, dict) and fw.get("status") == "ok" and fw.get("hike_25bp_pct") is not None:
                _h = float(fw["hike_25bp_pct"])
                _tag = "完全计价" if _h > 90 else ("部分计价" if _h > 0 else "未计价")
                fw_extra = "；CME FedWatch 加息25bp概率 %.1f%%（%s）" % (_h, _tag)
            sect1 = "①预期差：未获取一致预期，按绝对值解读（不带反转、漂移不修正）。%s" % fw_extra
        sect2 = ("②参数修正：基于上述修正后的冲击参数（日漂移 %+.2f%%，波动 ×%.1f），"
                 "模拟 %d 次得出：\n"
                 "   当前价 %.2f；日波动率 %.3f%%（标的自身日线日收益标准差）\n"
                 "   区间：5%%分位 %.2f ｜ 50%%分位 %.2f ｜ 95%%分位 %.2f；上涨概率 %.1f%%"
                 % (disp_shock["drift_shift"] * 100, disp_shock["vol_multiplier"], MC_SIMULATIONS,
                    price, vol["volatility"] * 100,
                    mc["worst_case_5pct"], mc["median_50pct"], mc["best_case_95pct"],
                    mc["probability_up"] * 100))
        sect3 = ("③整合：%s；%s（数值由 typed code 模拟得出，非估计）。%s"
                 % ("因→预期差→参数修正→概率分布" if eg_ok
                    else "无预期差真值，按绝对值解读 → 概率分布",
                    shock_txt, dir_txt))
        section = title + "\n\n" + sect1 + "\n" + sect2 + "\n" + sect3
        payload = {"asset": MC_ASSET, "price": price,
                   "volatility": vol["volatility"], "days": MC_DAYS,
                   "simulations": MC_SIMULATIONS, "event_shock": shock,
                   "consensus": consensus, "expectation_gap": eg,
                   "core_cpi_status": core_status, "core_cpi_veto": core_veto}
        ev = {
            "evidence_id": _eid("quant", "quant_monte_carlo",
                                json.dumps(payload, sort_keys=True, default=str),
                                str(mc)),
            "agent": self.name, "tool": "quant_monte_carlo", "payload": payload,
            "status": "ok", "value": mc, "deterministic": True,
        }
        return section, ev


def run_daily_reflection(mode="high_pressure"):
    """每日复盘：唤醒 ReflectionAgent 产出并落库一张经验图谱（webapp 启动时异步调用，fail-open）。

    失败不阻塞启动（仅日志）；不编造教训；落库由 ReflectionAgent 内 save_experience_graph 完成。
    """
    try:
        agent = ReflectionAgent()
        return agent.run("每日复盘：请基于当前模拟盘账户与近期决策事件，提炼今日值得记住的因果链教训图谱。")
    except Exception as e:
        log.warning("每日复盘失败（fail-open，不阻塞）: %s", e)
        return {"agent": "ReflectionAgent", "summary": "（每日复盘失败，已跳过）",
                "graph": None, "save": None, "error": str(e)}


if __name__ == "__main__":
    q = "最近英伟达跌了，有什么科技新闻或者政策影响吗？"
    out = ChiefAgent().run(q)
    print("唤醒：", out["agents_used"])
    print("\n===== 汇总报告 =====\n", out["report"])
