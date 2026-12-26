#!/usr/bin/env python3
"""macro 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

MacroModule 收拢 monitor/domains/macro/collect.py 的宏观采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data   输入（I端 收，对接现有 fetch_macro_calendar/fetch_credit_liquidity/
                  fetch_employment/fetch_macro_cycle）
  ② clean_data   清洗（格式归一 + 去重，逐条 _adapt；从 fetch 返回结构抽出适配）
  ③ store_data   存库（落库，委托 macro_data.ingest_*；返回入库数）
  ④ output_data  输出（O端 给，对接现有 fetch_* 的查询/最新——与 mcp/routes 同源）
  ⑤ request      请求（统一 _http_get，委托 macro_data._http_get 限流/重试）
  _adapt        特殊适配（macro 特有：事件/就业条目字段归一 + 去重键）

向后兼容：不改变现有 collect.fetch_* / macro_data.get_* 的语义与签名
（MacroModule 只是收拢引用，不复制逻辑）；fail-closed：请求失败/数据不足
→ 由调用方按 blocked 处理（本骨架不伪造任何数值/标题/日期）。

对外：MacroModule（fetch_data/clean_data/store_data/output_data/request/_adapt）

注意：macro 数据形态为 dict（{status, events/entries, ...}），与 news 的 list[dict] 不同；
本骨架方法按 macro 现有 dict 结构收拢（fetch_data 返回现有 fetch_* 的输出，行为不变），
clean_data 对其中 events/entries 列表逐条 _adapt + 去重。
"""
from . import collect as _col

# 魔数收敛：查询默认条数（与 collect.fetch_macro_calendar 默认值对齐，避免散落魔数）。
_DEFAULT_CALENDAR_DAYS = 7
_DEFAULT_CALENDAR_LIMIT = 60


def _http_get(url, **kwargs):
    """macro 域统一 GET（委托 macro_data._http_get：curl_cffi UA 伪装 + 指数退避重试）。

    macro 域现有 HTTP 数据源（FRED/VIX/FF 日历/欧统）均经 macro_data._http_get 拉取；
    本函数作为 MacroModule.request 的统一入口，接入同一实现（不复制逻辑）。
    返回 response（有 .text/.json()）；连接类瞬时错误重试，HTTP 4xx/5xx 确定性失败直接抛。
    """
    md = _col._load_macro_data()
    if md is None:
        raise RuntimeError("macro_data 加载失败，无法统一请求")
    return md._http_get(url, **kwargs)


class MacroModule:
    """宏观情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, kind="calendar", **kwargs):
        """从数据源抓取原始数据。

        kind:
          calendar（默认）→ fetch_macro_calendar（宏观数据日历，FF 本周 + macro_events 落库）
          credit          → fetch_credit_liquidity（信用/流动性深度 FRED CSV）
          employment      → fetch_employment（就业指标快照 11 国/地区）
          cycle           → fetch_macro_cycle（多周期共振相位）
        返回现有 fetch_* 的 dict（行为不变，含 status/events/entries 等）；
        数据源全部不可用 → status=blocked（调用方 fail-closed，不伪造）。
        收拢不重复：直接委托 collect.fetch_*（现有逻辑不变）。
        """
        if kind == "credit":
            return _col.fetch_credit_liquidity()
        if kind == "employment":
            return _col.fetch_employment(**kwargs)
        if kind == "cycle":
            return _col.fetch_macro_cycle(**kwargs)
        return _col.fetch_macro_calendar(**kwargs)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw, kind="calendar"):
        """脏数据/格式/去重/归一。

        raw 为 fetch_data 返回的 dict（{status, events/entries, ...}）。
        对其中 events（calendar）或 entries（employment）逐条 _adapt + 去重
        （去重键与 macro_events unique(source,event_time,title) / 就业 sid 同口径）；
        重算 count；不改 status/as_of；非事件/就业结构（credit/cycle）返回原样。
        空条目丢弃（与 ingest 层一致）。返回清洗后 dict。
        """
        if not isinstance(raw, dict):
            return raw
        out = dict(raw)
        if kind == "calendar":
            events = out.get("events") or []
            cleaned, seen = [], set()
            for it in events:
                it = self._adapt(it)
                if not it.get("time") or not it.get("title"):
                    continue  # 与 ingest 层一致：缺时间/标题不入库，清洗层即丢弃
                key = (str(it.get("time") or ""), str(it.get("title") or ""))
                if key in seen:
                    continue
                seen.add(key)
                cleaned.append(it)
            out["events"] = cleaned
            if "count" in out:
                out["count"] = len(cleaned)
        elif kind == "employment":
            entries = out.get("entries") or []
            cleaned, seen = [], set()
            for it in entries:
                it = self._adapt(it)
                sid = str(it.get("sid") or "")
                if not sid:
                    continue
                if sid in seen:
                    continue
                seen.add(sid)
                cleaned.append(it)
            out["entries"] = cleaned
            if "count" in out:
                out["count"] = len(cleaned)
        return out

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned, kind="calendar"):
        """落库，返回入库数（新增条数）。

        委托 macro_data.ingest_macro_calendar（calendar）/ ingest_employment（employment），
        幂等（INSERT OR IGNORE + unique 约束）；credit/cycle 为实时计算无独立落库 → 返回 0。
        收拢不重复：委托 macro_data 现有 ingest（逻辑不变）。cleaned 参数预留
        （当前 ingest 为抓取+落库一体，本方法独立落库入口；行为不变）。
        """
        md = _col._load_macro_data()
        if md is None:
            return 0
        try:
            if kind == "calendar":
                return md.ingest_macro_calendar()
            if kind == "employment":
                return md.ingest_employment()
        except Exception:
            return 0
        return 0

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新（WebUI/api_v1/mcp 调）。

        与 mcp.py 同源：委托 collect.fetch_*（日历/信用/就业/周期）。
        query 含 kind（默认 calendar）+ 透传 days/impact/limit/country 等。
        收拢不重复：委托 collect.fetch_*（现有逻辑不变）。
        """
        kind = query.pop("kind", "calendar") or "calendar"
        if kind == "credit":
            return _col.fetch_credit_liquidity()
        if kind == "employment":
            return _col.fetch_employment(**query)
        if kind == "cycle":
            return _col.fetch_macro_cycle(**query)
        query.setdefault("days", _DEFAULT_CALENDAR_DAYS)
        query.setdefault("limit", _DEFAULT_CALENDAR_LIMIT)
        return _col.fetch_macro_calendar(**query)

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一 _http_get（委托 macro_data._http_get，限流/重试）。

        连接类瞬时错误（curl 7/28/超时）指数退避重试；HTTP 4xx/5xx 确定性失败直接抛。
        收拢不重复：委托 macro_data._http_get（现有逻辑不变）。
        """
        return _http_get(url, **kwargs)

    # ---------- 特殊适配（macro 特有） ----------
    def _adapt(self, item):
        """单条宏观条目特殊适配：字段归一（去空白/转 str/数值 round）。

        事件条目（calendar）：time/currency/impact/title/forecast/previous 归一；
        就业条目（employment）：sid/name/unit 归一，数值（latest/prev/delta）round，
        spark 数值列表 round。返回新 dict（不改调用方原条目）；空值保持原样。
        """
        it = dict(item or {})
        # 通用：字符串字段去空白（不影响数值/None）
        for k, v in list(it.items()):
            if isinstance(v, str):
                it[k] = v.strip()
        # 事件条目：impact 小写、forecast/previous 转 str（FF 惯例，保持原值）
        if "impact" in it and it["impact"] is not None:
            it["impact"] = str(it["impact"]).strip().lower()
        for k in ("forecast", "previous"):
            if k in it and it[k] is not None:
                it[k] = str(it[k]).strip()
        # 就业条目：数值归一
        for k in ("latest", "prev", "delta"):
            if k in it and it[k] is not None:
                try:
                    it[k] = round(float(it[k]), 3)
                except (TypeError, ValueError):
                    pass  # 非数值保持原样（不估算）
        if isinstance(it.get("spark"), list):
            it["spark"] = [round(float(x), 3) for x in it["spark"]
                           if isinstance(x, (int, float)) and not isinstance(x, bool)]
        return it
