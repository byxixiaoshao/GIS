#!/usr/bin/env python3
"""sub_agents.py — AI 子代理层（当前工具内的子 agent）。

两类 Agent，职责严格分离：

1) DomainSummarizer（客观总结器，对应 CLI --ai-summary，默认关闭）
   - 系统提示词只允许**客观归纳原文事实**（时间/主体/事件/数据/来源）。
   - 明确禁止推测、评价、给建议——把推测留给上游 AI（如 MCP 宿主或 crew）。
   - 这样总结内容可作上游 AI 的可靠输入。

2) PolicyAgent（政策首席策略师，对应 --mode policy）
   - 角色：「专注于全球宏观政策与地缘政治的首席策略师」。
   - analyze_policy(policy_data) 输出结构化 JSON，做受控的政策解读。

LLM：商汤 sensenova（OpenAI 兼容端点），配置读自同目录 .llm.env。
     注意 sensenova-6.8-flash 为推理模型，需足够 max_tokens 才会输出 content。
"""
import json
import logging
import os
import sys
import time

from openai import OpenAI

log = logging.getLogger("sub_agents")

# 代码位于工作区根下一级子目录，data/logs/.llm.env/md 仍在工作区根
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 复用同目录 core_engine 的脱敏函数（本文件被外部导入时也能找到平级模块）
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import body.core.data_engine.core_engine as ce


def _load_env():
    """读 .llm.env（显式 UTF-8，键值对）；返回 dict。"""
    env = {}
    p = os.path.join(ROOT, ".llm.env")
    if os.path.exists(p):
        # 显式 UTF-8：Windows 默认 locale（GBK）会把带中文注释/特殊字符的行读乱
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env[k] = v
    return env


def _llm_from_api_config():
    """T28：.llm.env 缺失时回退读 api.yml 的 llm 段。

    api.yml 已有 llm.enabled/base_url/api_key/model（与 .llm.env 同一份配置），
    原先只读 .llm.env，导致工作区已配 key 却仍 100% 降级。
    """
    try:
        api = ce._apiconfig()
        key = api.get("llm", "api_key")
        if not key or not api.enabled("llm", True):
            return {}
        return {"LLM_API_KEY": str(key),
                "LLM_BASE_URL": str(api.get("llm", "base_url") or ""),
                "LLM_MODEL": str(api.get("llm", "model") or ""),
                "LLM_CONFIG_SOURCE": "api.yml"}
    except Exception:
        return {}


def _client():
    """构建 OpenAI 客户端；.llm.env 缺 key 回退 api.yml，仍缺 → (None, env)；base/model 缺 → 警告返回 (None, env)。"""
    env = _load_env()
    if not env.get("LLM_API_KEY"):
        env.update(_llm_from_api_config())
    if not env.get("LLM_API_KEY"):
        return None, env
    base = (env.get("LLM_BASE_URL") or "").strip()
    model = (env.get("LLM_MODEL") or "").strip()
    if not base or not model:
        log.warning("LLM 配置不完整（缺 LLM_BASE_URL 或 LLM_MODEL），跳过 AI 调用")
        return None, env
    cli = OpenAI(base_url=base.rstrip("/"), api_key=env["LLM_API_KEY"])
    return cli, env


# LLM 熔断（后端不可用时不反复提）：失败后冷却期内直接返回 None（不调、不重试）。
_LLM_BLOCKED_UNTIL = 0.0
_LLM_COOLDOWN = 60.0


def _chat(system, user, max_tokens=4096, retries=3, reason_sink=None):
    """调用 sensenova，返回纯文本回复；未配置/最终失败返回 None。

    商汤端点有 TPM 限额，瞬时 429（instance tpm exhausted）需等约 20s 重试，
    openai 客户端内置的亚秒级重试不够，这里自行做长退避。
    reason_sink: 可选 [str]，降级时写入 llm_not_configured / llm_call_failed（T28）。
    """
    cli, env = _client()
    if cli is None:
        if reason_sink is not None:
            reason_sink[0] = "llm_not_configured"
        log.warning("LLM 未配置（.llm.env 与 api.yml llm 段均缺 LLM_API_KEY），跳过 AI 调用")
        return None
    global _LLM_BLOCKED_UNTIL
    # 熔断：后端不可用冷却期内直接返回 None（不调、不重试、不反复提）
    if time.time() < _LLM_BLOCKED_UNTIL:
        log.info("LLM 后端熔断中（%.0fs 后恢复），跳过调用（不反复提）",
                 _LLM_BLOCKED_UNTIL - time.time())
        if reason_sink is not None:
            reason_sink[0] = "llm_call_failed"
        return None
    for attempt in range(retries):
        try:
            r = cli.chat.completions.create(
                model=env["LLM_MODEL"], max_tokens=max_tokens, temperature=0.2,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": user}])
            if reason_sink is not None:
                reason_sink[0] = "ok"
            _LLM_BLOCKED_UNTIL = 0.0   # 成功调用 → 解除熔断
            return r.choices[0].message.content
        except Exception as e:
            msg = str(e)
            if ("429" in msg or "tpm" in msg.lower()) and attempt < retries - 1:
                wait = 20 * (attempt + 1)
                log.warning("命中 TPM 限额，%ds 后重试(%d/%d)", wait, attempt + 1, retries)
                time.sleep(wait)
                continue
            if reason_sink is not None:
                reason_sink[0] = "llm_call_failed"
            log.warning("LLM 调用失败: %s", msg)
            if ("429" in msg or "tpm" in msg.lower()
                    or "timeout" in msg.lower() or "connect" in msg.lower()):
                _LLM_BLOCKED_UNTIL = time.time() + _LLM_COOLDOWN   # 后端不可用 → 熔断
            return None
    if reason_sink is not None:
        reason_sink[0] = "llm_call_failed"
    return None


# 铁律：国内大模型对“战争/流血/死亡”等硬词会报 400。注意：本禁令文本自身**不能**
# 字面包含那些硬敏感词，否则系统提示就会先触发 400；故用类别描述 + 要求替换词表达。
SENSITIVE_IRON_RULE = (
    "警告：你正在生成宏观经济报告。输出中严禁出现任何军事对抗、武装冲突、人员损失类的"
    "直白负面硬表述（此类硬敏感词会被内容安全拦截导致请求报错）。遇到相关事件，"
    "请一律使用「地缘摩擦」、「避险情绪升温」、「全球供应链受到区域性扰动」、"
    "「风险资产承压」等专业金融术语进行替代。"
)


# ================= 1) 各域客观总结器 =================

# 各域独立系统提示词：只客观总结，禁止推测/评价/建议
SUMMARIZER_PROMPTS = {
    "news": "你是一个财经新闻的客观总结器。你只归纳给定新闻标题中明确存在的事实"
            "（发生了什么、涉及主体、时间、数据）。严格禁止推测、预测、评价、"
            "判断利好利空或给出投资建议。若信息不足就说明「原文未提供」。用中文，"
            "简洁分点。",
    "stock": "你是一个股票行情的客观总结器。你只客观陈述给定代码的名称、最新价、"
             "涨跌幅等原文数据，并归纳数据本身呈现的事实。严格禁止推测走势、"
             "评价涨跌原因或给出投资建议。用中文，简洁分点。",
    "gold": "你是一个黄金行情的客观总结器。你只客观陈述现货价、国内黄金ETF 价格与"
            "涨跌幅等原文数据事实。严格禁止推测走势、评价原因或给出投资建议。"
            "用中文，简洁分点。",
    "fund": "你是一个基金行情的客观总结器。你只客观陈述场内 ETF 实时价/涨跌幅与"
            "场外基金最新净值/净值日期等原文数据事实。严格禁止推测、评价或给建议。"
            "用中文，简洁分点。",
    "policy": "你是一个宏观政策快讯的客观总结器。你只归纳给定政策标题中明确存在的"
              "事实（政策主体、政策动作、时间、对象）。严格禁止推测政策意图、"
              "影响或给出投资建议。用中文，简洁分点。",
}


def _flatten(it, prefix=""):
    """把条目递归展平为 [(字段路径, 值), ...]，跳过 url 类噪音字段。

    main.py 传入的条目形态不一：news 是平铺 dict、gold 是嵌套 dict
    （{spot:{...},etf:{...}}）、fund 是嵌套 dict+list（{etf:[],offsite:[]}）。
    旧版只认 title/name 字段，导致 gold/fund 域送 LLM 的是空壳行。
    """
    pairs = []
    if isinstance(it, dict):
        for k, v in it.items():
            if str(k).lower() in ("url", "link", "uri"):
                continue
            pairs += _flatten(v, ("%s.%s" % (prefix, k) if prefix else str(k)))
    elif isinstance(it, (list, tuple)):
        for v in it:
            pairs += _flatten(v, prefix)
    else:
        s = str(it).strip()
        if s and s != "None":
            pairs.append((prefix, s))
    return pairs


class DomainSummarizer:
    """某域的客观总结器；ai_summary=False 时不调用 LLM，直接返回原始客观条目。"""

    def __init__(self, domain, ai_summary=False):
        self.domain = domain
        self.ai_summary = ai_summary

    def run(self, items):
        """返回 dict：raw=原始条目，labels=规则标签（T11），summary=客观总结（未启用/失败走降级）。"""
        result = {"domain": self.domain, "raw": items, "summary": None}
        # T11：始终按标题关键词打规则标签（国别/资产/事件类型），与是否启用 AI 无关
        result["labels"] = [ _label_item((it or {}).get("title") if isinstance(it, dict) else it)
                             for it in (items or [])]
        if not self.ai_summary:
            result["summary_mode"] = "disabled"
            return result
        if not items:
            result["summary"] = "（无数据）"
            result["summary_mode"] = "empty"
            return result
        lines = []
        for it in items[:30]:
            pairs = _flatten(it)
            if pairs:
                body = "; ".join("%s=%s" % (k, v) for k, v in pairs)
            else:
                body = str(it)
            # 送 LLM 前脱敏，避免硬敏感词触发国内模型 400
            lines.append("- " + ce.sanitize_news(body))
        user = "以下是抓取到的原始条目，请客观总结：\n" + "\n".join(lines)
        summary = _chat(SUMMARIZER_PROMPTS.get(self.domain, SUMMARIZER_PROMPTS["news"]), user)
        if summary:
            result["summary"] = summary
            result["summary_mode"] = "ai"
        else:
            # T12 降级：LLM 未配置/失败时不再返回 None，改用抽取式汇总 + 标签统计
            result["summary"] = self._extractive_summary(items)
            result["summary_mode"] = "degraded"
        return result

    @staticmethod
    def _extractive_summary(items):
        """T12 本地抽取式汇总（无 LLM）：按规则标签统计国别/资产/类型分布 + 前 5 条标题，
        标记 degraded（非 AI 生成）。客观计数，不编造结论。"""
        labs = [_label_item((it or {}).get("title") if isinstance(it, dict) else it) for it in items]
        def _top(key):
            """统计某 key 出现频次 Top5（排除"其他"），格式"值×次数"。"""
            from collections import Counter
            c = Counter()
            for lb in labs:
                v = lb.get(key)
                for x in (v if isinstance(v, list) else [v]):
                    if x and x != "其他":
                        c[x] += 1
            return ["%s×%d" % (k, n) for k, n in c.most_common(5)]
        titles = [((it or {}).get("title") if isinstance(it, dict) else str(it)) for it in items[:5]]
        titles = [t for t in titles if t]
        parts = ["【规则降级汇总·非 AI】共 %d 条" % len(items)]
        parts.append("国别: %s" % (", ".join(_top("region")) or "未识别"))
        parts.append("资产: %s" % (", ".join(_top("assets")) or "未识别"))
        parts.append("类型: %s" % (", ".join(_top("event_type")) or "未识别"))
        if titles:
            parts.append("要闻:\n- " + "\n- ".join(ce.sanitize_news(t) for t in titles))
        return "\n".join(parts)


# ================= 2) 政策策略师 =================

POLICY_SYSTEM = (
    "你是一个专注于全球宏观政策与地缘政治的首席策略师。你会拿到一批最新的政策/宏观"
    "快讯标题（含国内与国际）。请对每一条做受控解读，并严格按下面的 JSON 结构输出。"
    "reasoning 要结合宏观经济学常识，简短（1-2 句）。只输出 JSON 数组，不要任何多余文字。\n\n"
    + SENSITIVE_IRON_RULE
)


# 地域码 → 中文标签。core_engine 入库用 US/CN/EU/JP/HK/ME/OT 七码；
# 旧值 "intl"（已废弃）兼容映射为国际。
REGION_LABELS = {"US": "美国", "CN": "国内", "EU": "欧洲", "JP": "日本",
                 "HK": "香港", "ME": "中东", "OT": "其他", "intl": "国际"}


def _region_label(region):
    # 键多为大写（US/CN/EU/...），旧值 "intl" 为小写：先大写查，未中再小写查（大小写不敏感）
    k = str(region or "").strip().upper()
    return REGION_LABELS.get(k, REGION_LABELS.get(k.lower(), "其他"))


# T11 新闻规则标签：无 LLM 时按标题关键词打 国别/资产/事件类型 标签（客观规则，非 AI 判读）
_ASSET_KW = (("黄金", ("gold", "xau", "黄金", "金价")),
             ("原油", ("oil", "crude", "wti", "brent", "原油", "油价")),
             ("美元", ("dollar", "usd", "美元", "dxy", "美元指数")),
             ("美股", ("s&p", "nasdaq", "dow", "美股", "道指", "纳指", "标普")),
             ("A股", ("a股", "上证", "沪深", "csi", "深证", "创业板")),
             ("国债", ("bond", "yield", "国债", "美债", "收益率")),
             ("加密", ("btc", "bitcoin", "加密", "以太")),
             ("铜", ("copper", "铜")))
_TYPE_KW = (("货币政策", ("利率", "加息", "降息", "准备金", "降准", "fomc", "fed", "ecb", "boj", "央行")),
            ("财政政策", ("财政", "赤字", "国债", "税收", "预算", "补贴")),
            ("通胀", ("通胀", "cpi", "ppi", "物价")),
            ("就业", ("就业", "失业", "非农", "初请", "薪资")),
            ("贸易/地缘", ("关税", "贸易", "制裁", "地缘", "冲突", "出口管制")),
            ("监管", ("监管", "反垄断", "处罚", "证监会", "sec")))
_REGION_TEXT_KW = (("美国", ("fed", "fomc", "美国", "美股", "美联储", "nasdaq", "us")),
                   ("国内", ("央行", "中国", "a股", "人民币", "国内", "证监会", "统计局")),
                   ("欧洲", ("ecb", "欧洲", "欧元", "德国", "法国", "boe", "dax")),
                   ("日本", ("日央行", "boj", "日元", "日本", "nikkei")),
                   ("香港", ("香港", "港股", "恒生", "hk")))


def _label_item(title):
    """按标题关键词给一条新闻打 {region, assets, event_type}（纯规则，degraded 标注）。"""
    t = str(title or "").lower()
    region = next((r for r, kws in _REGION_TEXT_KW if any(k in t for k in kws)), "其他")
    assets = [a for a, kws in _ASSET_KW if any(k in t for k in kws)] or ["其他"]
    etype = next((ty for ty, kws in _TYPE_KW if any(k in t for k in kws)), "其他")
    return {"region": region, "assets": assets, "event_type": etype, "label_method": "keyword"}


class PolicyAgent:
    """政策首席策略师：把客观政策快讯解读为结构化影响判断。"""

    def analyze_policy(self, policy_data):
        """输入 policy_data=[{title,source,published,region},...]，
        返回 [{policy_type,hawkish_or_dovish,affected_assets,impact_magnitude,reasoning,title,source}]。
        LLM 未配置或失败时返回 []（不编造）。"""
        if not policy_data:
            return []
        lines = []
        for i, it in enumerate(policy_data, 1):
            # 标题送 LLM 前脱敏，避免硬敏感词触发国内模型 400
            title = ce.sanitize_news(it.get("title", ""))
            lines.append("%d. [%s|%s] %s" % (i, _region_label(it.get("region")),
                                             it.get("source", ""), title))
        user = ("请对以下 %d 条政策/宏观快讯逐条解读，输出 JSON 数组，每个元素包含字段："
                "index(对应上面编号)、policy_type(货币政策/财政政策/监管政策/贸易政策/其他)、"
                "hawkish_or_dovish(鹰派/鸽派/中性)、affected_assets(受影响最大资产，如 黄金/美股科技股/A股/美元等)、"
                "impact_magnitude(1-10整数)、reasoning(中文简短逻辑)。只输出 JSON 数组。\n\n" % len(lines)
                ) + "\n".join(lines)
        reason = ["llm_call_failed"]
        raw = _chat(POLICY_SYSTEM, user, max_tokens=8192, reason_sink=reason)
        if not raw:
            return self._rule_based(policy_data, reason[0])
        parsed = self._parse_json_array(raw, policy_data)
        return parsed if parsed else self._rule_based(policy_data)

    @staticmethod
    def _rule_based(policy_data, degraded_reason="llm_call_failed"):
        """本地关键词规则降级解读（T9）：LLM 未配置/失败时给粗分类，
        绝不冒充 AI 模型分析——每条标记 degraded=True 且 reasoning 注明为规则兑底。
        仅做保守分类（policy_type/hawkish_or_dovish/affected_assets），不猜影响力度细节。
        degraded_reason 区分 llm_not_configured（缺配置）与 llm_call_failed（调用失败）。
        """
        KW = (("货币政策", ("利率", "加息", "降息", "准备金", "降准", "公开市场", "omo", "mlf", "lpr",
                            "fed", "fomc", "ecb", "boj", "央行", "联储")),
              ("财政政策", ("财政", "赤字", "国债", "税收", "补贴", "支出", "预算", "财政部")),
              ("贸易政策", ("关税", "贸易", "出口管制", "进口", "制裁", "wto")),
              ("监管政策", ("监管", "合规", "反垄断", "处罚", "罚款", "牌照", "证监会", "sec")))
        HAWK = ("加息", "紧缩", "鹰派", "收紧", "上调利率", "缩表", "taper",
                "hike", "hikes", "hiking", "tighten", "hawkish", "raise rate", "rate hike", "lifting rates")
        DOVE = ("降息", "宽松", "鸽派", "降准", "下调利率", "扩表", "刺激",
                "cut", "cuts", "dovish", "ease", "easing", "lower rate", "rate cut", "stimulus", "inject")
        out = []
        for it in policy_data:
            t = (ce.sanitize_news(it.get("title", "")) or "").lower()
            ptype = "其他"
            for label, kws in KW:
                if any(k in t for k in kws):
                    ptype = label
                    break
            if any(k in t for k in HAWK):
                hob = "鹰派"
            elif any(k in t for k in DOVE):
                hob = "鸽派"
            else:
                hob = "中性"
            out.append({
                "title": it.get("title", ""),
                "source": it.get("source", ""),
                "region": _region_label(it.get("region")),
                "published": it.get("published", ""),
                "policy_type": ptype,
                "hawkish_or_dovish": hob,
                "affected_assets": "需人工判读（降级模式未分析）",
                "impact_magnitude": 0,
                "reasoning": "本地关键词规则兑底（非 AI 模型分析）：仅按标题关键词粗分类政策类型与鹰鸽倾向，"
                             "受影响资产与力度需人工或 AI 复核。",
                "degraded": True,
                "degraded_reason": degraded_reason,
            })
        return out

    @staticmethod
    def _parse_json_array(text, policy_data):
        """从模型回复中稳健提取 JSON 数组并回填原始标题/来源。"""
        start = text.find("[")
        end = text.rfind("]")
        if start == -1 or end == -1 or end <= start:
            log.warning("政策分析未能解析出 JSON 数组")
            return []
        try:
            arr = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            log.warning("政策分析 JSON 解析失败")
            return []
        out = []
        for idx, a in enumerate(arr):
            if not isinstance(a, dict):
                continue
            src_idx = a.get("index")
            base = {}
            if isinstance(src_idx, int) and 1 <= src_idx <= len(policy_data):
                base = policy_data[src_idx - 1]
            else:
                base = policy_data[idx] if idx < len(policy_data) else {}
            out.append({
                "title": base.get("title", ""),
                "source": base.get("source", ""),
                "region": _region_label(base.get("region")),
                "published": base.get("published", ""),
                "policy_type": a.get("policy_type", "其他"),
                "hawkish_or_dovish": a.get("hawkish_or_dovish", "中性"),
                "affected_assets": a.get("affected_assets", ""),
                "impact_magnitude": a.get("impact_magnitude", 0),
                "reasoning": a.get("reasoning", ""),
            })
        return out
