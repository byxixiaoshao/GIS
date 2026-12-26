"""共享层 · Agent 基类与 LLM 客户端（S6 决策层拆分）。

从 monitor/agent_tree.py 迁入：_eid/_load_env/_LLM_*（熔断）/ _retry_after_seconds /
_last_llm_failure / _chat / _clean / SENSITIVE_IRON_RULE / _event_records /
_coverage_state / _build_report / BaseSubAgent / MC_INTENT_KEYWORDS / EVENT_SHOCK_PROMPT。

tools_api 工具白名单访问（BaseSubAgent._allowed）与 apiconfig（LLM 配置）暂委托
monitor 层（工具/配置接口，S7 接口层迁共享）；core_engine（ce.sanitize_news）复用。
行为零改动：agent_tree 保留门面 re-export。
"""
import hashlib
import json
import logging
import random
import threading
import time
from email.utils import parsedate_to_datetime

from body.core.data_engine import tools_api as tools
import body.core.data_engine.core_engine as ce

log = logging.getLogger("_shared.agent_base")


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
        from body.utils import apiconfig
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


# LLM 熔断（后端不可用时不反复提）：失败后冷却期内直接返回 None（不调、不重试）。
# 成功调用解除熔断。sensenova 时好时坏 → 避免每个调用点都独立重试 35s + 反复请求。
_LLM_BLOCKED_UNTIL = 0.0
_LLM_COOLDOWN = 60.0
_LLM_RETRY_WAIT_BUDGET = 30.0
_LLM_RETRY_AFTER_MAX = 86400.0
_LLM_LAST_FAILURE = threading.local()


def _retry_after_seconds(exc):
    """读取 429 响应头 Retry-After（秒/HTTP-date）与常见毫秒变体。"""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    value = headers.get("retry-after-ms") or headers.get("Retry-After-Ms")
    if value is not None:
        try:
            return max(0.0, min(_LLM_RETRY_AFTER_MAX, float(value) / 1000.0))
        except (TypeError, ValueError):
            pass
    value = headers.get("retry-after") or headers.get("Retry-After")
    if value is None:
        return None
    try:
        return max(0.0, min(_LLM_RETRY_AFTER_MAX, float(value)))
    except (TypeError, ValueError):
        try:
            dt = parsedate_to_datetime(str(value))
            return max(0.0, min(_LLM_RETRY_AFTER_MAX, dt.timestamp() - time.time()))
        except Exception:
            return None


def _last_llm_failure():
    """当前线程最近一次 LLM 失败元数据（用于只对可恢复 429 做延迟复审）。"""
    return getattr(_LLM_LAST_FAILURE, "value", None)



def _chat(system, user, max_tokens=4096, retries=3, timeout=60):
    """调用 sensenova，返回纯文本；未配置/最终失败返回 None（调用方降级）。

    注意：sensenova-6.8-flash 是推理模型，会先消耗 reasoning_tokens 再输出 content，
    max_tokens 过小会导致 content 为 None（finish_reason=length）。故默认给足额度。
    统一走 api.yml llm.model（默认 lite）；修正/决策审计不另走强模型（已移除 model_role 分层）。
    timeout=单次请求超时秒（默认 60s，防服务端卡死）；限流（429/tpm）与超时（timeout）
    均按指数退避重试（5/10/20s，最多 retries 次），不阻塞调用方。
    """
    _LLM_LAST_FAILURE.value = None
    env = _load_env()
    if not env.get("API_KEY") or not env.get("BASE_URL"):
        log.info("LLM 未配置（api.yml [llm] 缺 base_url 或 api_key），降级为规则总结")
        return None
    global _LLM_BLOCKED_UNTIL
    # 熔断：后端不可用冷却期内直接返回 None（不调、不重试、不反复提）
    if time.time() < _LLM_BLOCKED_UNTIL:
        remaining = _LLM_BLOCKED_UNTIL - time.time()
        log.info("LLM 后端熔断中（%.0fs 后恢复），跳过调用（不反复提）", remaining)
        _LLM_LAST_FAILURE.value = {"kind": "circuit_open", "retry_after_sec": remaining}
        return None
    try:
        from openai import OpenAI
    except Exception as e:
        log.warning("openai 客户端不可用: %s", e)
        return None
    cli = OpenAI(base_url=env["BASE_URL"].rstrip("/"), api_key=env["API_KEY"],
                 timeout=timeout)
    model = env.get("MODEL", "gpt-4o-mini")
    waited = 0.0
    last_failure = None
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
                _LLM_BLOCKED_UNTIL = 0.0   # 成功调用 → 解除熔断
                return text.strip()
            log.warning("LLM 返回空 content（reasoning 耗尽额度），第 %d/%d 次",
                        attempt + 1, retries)
        except Exception as e:
            msg = str(e)
            _retryable = ("429" in msg or "tpm" in msg.lower()
                           or "timeout" in msg.lower() or "timed out" in msg.lower()
                           or "connect" in msg.lower())
            is_429 = "429" in msg or "rate limit" in msg.lower() or "too many request" in msg.lower()
            retry_after = _retry_after_seconds(e) if is_429 else None
            last_failure = {"kind": "rate_limit" if is_429 else "backend_unavailable",
                            "retry_after_sec": retry_after}
            if _retryable and attempt < retries - 1:
                fallback = 5 * (2 ** attempt)
                base_wait = retry_after if retry_after is not None else fallback
                wait = base_wait + random.uniform(0.0, min(2.0, base_wait * 0.1))
                if waited + wait <= _LLM_RETRY_WAIT_BUDGET:
                    log.warning("LLM 限流/超时（%s），%0.1fs 后重试(%d/%d)",
                                msg[:80], wait, attempt + 1, retries)
                    time.sleep(wait)
                    waited += wait
                    continue
            log.warning("LLM 调用失败: %s", msg)
            if _retryable:
                cooldown = _LLM_COOLDOWN
                if retry_after is not None:
                    cooldown = max(cooldown, min(_LLM_RETRY_AFTER_MAX, retry_after))
                _LLM_BLOCKED_UNTIL = time.time() + cooldown
                last_failure["retry_after_sec"] = max(
                    float(last_failure.get("retry_after_sec") or 0), cooldown)
            _LLM_LAST_FAILURE.value = last_failure
            return None
    _LLM_LAST_FAILURE.value = {"kind": "empty_response", "retry_after_sec": None}
    return None



def _clean(d, max_items=8):
    """把工具返回裁剪为喂给 LLM 的紧凑文本（控制 token，避免过载）。"""

SENSITIVE_IRON_RULE = (
    "警告：你正在生成宏观经济报告。输出中严禁出现任何军事对抗、武装冲突、人员损失类的"
    "直白负面硬表述（此类硬敏感词会被内容安全拦截导致请求报错）。遇到相关事件，"
    "请一律使用「地缘摩擦」、「避险情绪升温」、「全球供应链受到区域性扰动」、"
    "「风险资产承压」等专业金融术语进行替代。"
)


# ================= 基类 =================

def _event_records(data):
    """从工具原文提取事件，不用抓取时间冒充发布时间；缺来源/时间显式未核实。"""
    events = {}
    def visit(node):
        """递归遍历 node，凡含非空 title 的节点记录为事件证据（含 source/time/url/confidence，缺 source/time → unverified）。"""
        if isinstance(node, dict):
            title = node.get("title")
            if isinstance(title, str) and title.strip():
                source = node.get("source") or ""
                when = (node.get("published") or node.get("publish_time")
                        or node.get("time") or node.get("as_of") or node.get("ts") or "")
                url = node.get("url") or ""
                eid = node.get("evidence_id") or _eid("event", title, source, when, url)
                events[str(eid)] = {"evidence_id": str(eid), "title": title,
                                    "source": str(source), "time": str(when), "as_of": str(when),
                                    "url": str(url), "confidence": node.get("confidence"),
                                    "status": "ok" if source and when else "unverified"}
            for child in node.values():
                if isinstance(child, (dict, list, tuple)):
                    visit(child)
        elif isinstance(node, (list, tuple)):
            for child in node:
                visit(child)
    visit(data)
    return sorted(events.values(), key=lambda e: e["time"], reverse=True)[:30]


def _coverage_state(value):

    """(covered|missing|blocked, reason)：未知显式状态及全失败嵌套不能算成功。"""
    if value is None:
        return "missing", None
    if isinstance(value, dict):
        status = value.get("status")
        if value.get("error") or status not in (None, "ok", "partial", "degraded"):
            return "blocked", str(value.get("reason") or value.get("error") or status)
        if status == "ok":
            return "covered", None  # 成功空查询也计查询可用；数据量另计。
        if value.get("found") is False:
            return "missing", None
        if value.get("found") is True:
            return "covered", None
        if isinstance(value.get("count"), int) and not isinstance(value.get("count"), bool) \
                and value["count"] >= 0 and any(
                    isinstance(value.get(k), (list, dict))
                    for k in ("items", "news", "policies", "events", "data")):
            return "covered", None
        meta = {"status", "reason", "error", "as_of", "source", "fetched_at", "degraded"}
        states = [_coverage_state(v) for k, v in value.items() if k not in meta]
    elif isinstance(value, (list, tuple, set)):
        states = [_coverage_state(v) for v in value]
    elif isinstance(value, str):
        return ("covered", None) if value.strip() else ("missing", None)
    elif isinstance(value, (int, float, bool)):
        return "covered", None
    else:
        return "missing", None
    if any(s == "covered" for s, _ in states):
        return "covered", None
    failures = [r for s, r in states if s == "blocked"]
    return ("blocked", "; ".join(failures)[:160]) if failures else ("missing", None)



def _build_report(data):
    """子 Agent 军报（typed code，非 LLM）：按实际返回结构计算顶层字段覆盖。

    支持 status envelope、非空列表/字典、count/items 查询结果和 found 结构；
    error/blocked 明确登记为 blocked，None/空容器登记为 missing。覆盖表示查询有
    可用结果，不代表方向性结论或数据新鲜度；新鲜度由字段自身 as_of/source 表达。
    """
    if not isinstance(data, dict):
        return {"covered": 0, "total": 0, "missing": [], "blocked": [],
                "confidence": "low", "direction": None,
                "conflict_signals": [], "evidence_ids": [], "events": []}
    keys = list(data.keys())
    total = len(keys)
    covered = 0
    missing = []
    blocked = []
    conflict = []
    for k in keys:
        v = data[k]
        state, reason = _coverage_state(v)
        if state == "covered":
            covered += 1
        elif state == "blocked":
            blocked.append({"key": k, "reason": str(reason)[:160]})
        else:
            missing.append(k)
        kl = "%s" % k
        if "conflict" in kl.lower() or "背离" in kl:
            conflict.append(k)
    ratio = (covered / total) if total else 0.0
    if covered == 0 or ratio < 0.5:
        conf = "low"
    elif ratio >= 0.8 and not blocked:
        conf = "high"
    else:
        conf = "medium"
    direction = None
    for dk in ("direction", "verdict"):
        if dk in data:
            direction = data[dk]
            break
    return {"covered": covered, "total": total, "missing": missing,
            "blocked": blocked, "confidence": conf, "direction": direction,
            "conflict_signals": sorted(set(conflict)), "evidence_ids": [],
            "events": _event_records(data)}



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
            """格式化单条资产行为一行：名称/代码/价/涨跌。"""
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
        # 军报（typed code，非 LLM）：把 data 压成可审计结构化契约，供汇总/决策消费
        report = _build_report(data)
        return {"agent": self.name, "role": self.role,
                "summary": summary, "data": data, "report": report}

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


MC_INTENT_KEYWORDS = [
    "未来", "下周", "概率", "推演", "会跌到", "会涨到", "会跌多少", "会涨多少",
    "价格区间", "区间", "模拟", "蒙特卡洛", "monte", "会不会跌", "跌到哪", "涨到哪",
]

# 默认 Monte Carlo 推演参数（原 agent_tree 迁入，供 decision 链/agent 复用）
MC_ASSET = "GC=F"        # 默认推演标的（黄金期货代码，与现货同价）
MC_DAYS = 7             # 默认推演天数
MC_SIMULATIONS = 10000  # 默认模拟路径数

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





# ---- 事件类型识别（原 agent_tree._detect_event_type，S6 迁 decision，S7 上收共享） ----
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
