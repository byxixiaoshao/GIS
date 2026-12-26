#!/usr/bin/env python3
"""agriculture 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

AgricultureModule 收拢 monitor/domains/agriculture 的农业采集/清洗/缓存/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接现有 collect.fetch_agriculture）
  ② clean_data      清洗（字段归一，委托现有 engine 清洗原语 _clean/_norm_ts/_num）
  ③ store_data      缓存（对接现有 engine._store 模块级 TTL 缓存，返回缓存条目数）
  ④ output_data     输出（O端 给：engine.nass_releases/usda_fundamentals/
                     usda_crop_facts/moa_agri_news/agriculture_news + mcp.agriculture 查询）
  ⑤ request         请求（统一委托域内既有请求层 engine._fetch，沿用现有抓取请求）
  _adapt            特殊适配（agriculture 特有：USDA 数值解析/中国政策，委托现有 engine._parse_*）

向后兼容：不改变现有 fetch_agriculture / nass_releases / usda_fundamentals /
usda_crop_facts / moa_agri_news / agriculture_news 的语义与签名（AgricultureModule
只收拢引用，不复制实现）。fail-closed：数据不足/请求失败 → blocked（不伪造）。

特别说明（agriculture 域与 gold 域结构差异，非缺陷）：
  * agriculture 无 tools.py / store.py：engine.py 是纯确定性抓取（docstring 明确"不写库"），
    现有存储入口为模块级 TTL 缓存 _store(key, data)；故 store_data 委托 _store（缓存，
    非持久化落库），output_data 的查询入口为 engine.get_* + mcp.agriculture。
  * 域内既有请求层为 engine._fetch / _fetch_raw（urllib + 浏览器 UA + gzip + 重试），
    无 _http_get；故 request 委托 _fetch（不新建请求层）。

对外：AgricultureModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
from . import engine as _eng
from . import collect as _collect


def _norm_item(it):
    """单条条目字段归一（委托现有 engine 清洗原语，不复制解析逻辑）。

    文本字段（title/url/source/name）去 HTML/空白（engine._clean）；
    时间/日期字段（date/as_of/ts）尽力归一（engine._norm_ts）；
    数值字段（price/change_pct/产量/单产/面积）转 float（engine._num），
    无法解析 → None（fail-closed，不伪造）。返回新 dict（不改原条目）。
    """
    out = dict(it or {})
    for k in ("title", "url", "source", "name", "unit"):
        if isinstance(out.get(k), str):
            out[k] = _eng._clean(out[k])
    for k in ("date", "as_of", "ts"):
        if isinstance(out.get(k), str):
            out[k] = _eng._norm_ts(out[k])
    for k in ("price", "change_pct", "production_2025", "production_2026",
              "yield_2025", "yield_2026", "area_planted_2025", "area_planted_2026",
              "area_harvested_2025", "area_harvested_2026"):
        v = out.get(k)
        if v is not None and not isinstance(v, (int, float)):
            out[k] = _eng._num(v)
    return out


def _norm_section(section):
    """子部分（{status, items:[...]}）字段归一；items 缺失/非 list 原样返回。"""
    if not isinstance(section, dict) or not isinstance(section.get("items"), list):
        return section
    return {**section, "items": [_norm_item(i) for i in section["items"]
                                 if isinstance(i, dict)]}


class AgricultureModule:
    """农业情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, limit=10, since_hours=48, symbols=""):
        """从数据源抓取全球农业情报。

        委托 collect.fetch_agriculture（农产品行情 + 比价 + 食品价格压力 + USDA NASS/
        ESMIS 基本面 + 农业农村部政策 + Crop Production 数值解析）。返回
        {status, as_of, items, ratios, food_price_pressure, nass_releases,
        china_agri_policy, usda_fundamentals, crop_facts}。收拢不重复：直接委托
        collect.fetch_agriculture（现有逻辑不变）。
        """
        return _collect.fetch_agriculture(limit=limit, since_hours=since_hours,
                                          symbols=symbols)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw):
        """脏数据/格式/去重/归一。

        fetch_agriculture 输出各子部分（items/nass_releases/china_agri_policy/
        usda_fundamentals/crop_facts）做字段级归一，委托现有 engine 清洗原语
        （_clean/_norm_ts/_num，见 _norm_item/_norm_section）；None/缺字段保留
        （与 fetch_agriculture 结构一致），由调用方按 fail-closed 处理（不伪造）。
        """
        if not isinstance(raw, dict):
            return raw
        out = {}
        for key, val in raw.items():
            if isinstance(val, dict) and isinstance(val.get("items"), list):
                out[key] = _norm_section(val)
            else:
                out[key] = val
        return out

    # ---------- ③ 存库（缓存） ----------
    def store_data(self, cleaned, cache_key=None):
        """缓存快照到现有 engine._store（模块级 TTL 缓存），返回缓存条目数（0/1）。

        复用现有 _store(key, data)（engine.py 的模块级 TTL 缓存，CACHE_TTL 秒）；
        不新增表/列、不新建持久化库（agriculture engine docstring 明确"不写库"）。
        无有效数据（非 dict / status=blocked）→ 0（fail-closed，不缓存不伪造）。
        """
        if not isinstance(cleaned, dict) or cleaned.get("status") == "blocked":
            return 0
        key = cache_key or ("agriculture_snapshot", cleaned.get("as_of") or "")
        _eng._store(key, cleaned)
        return 1

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        kind='nass'       → engine.nass_releases（USDA NASS 今日/近期发布）；
        kind='usda'       → engine.usda_fundamentals（USDA ESMIS 基本面报告日历）；
        kind='crop_facts' → engine.usda_crop_facts（Crop Production 数值解析）；
        kind='moa'        → engine.moa_agri_news（中国农业农村部要闻/政策）；
        kind='news'       → engine.agriculture_news（农业关键词新闻）；
        kind='mcp'        → mcp.agriculture（MCP 信封形式，与 mcp 工具一致）；
        默认（无 kind）    → fetch_data（fetch_agriculture，现有行为不变）。
        limit/since_hours/symbols 可覆盖（默认 10/48/""）。
        """
        kind = query.get("kind")
        limit = query.get("limit")
        if kind == "nass":
            return _eng.nass_releases(limit=limit if limit is not None else 20,
                                      include_upcoming=query.get("include_upcoming", True))
        if kind == "usda":
            return _eng.usda_fundamentals(limit=limit if limit is not None else 12)
        if kind == "crop_facts":
            return _eng.usda_crop_facts()
        if kind == "moa":
            return _eng.moa_agri_news(limit=limit if limit is not None else 20)
        if kind == "news":
            return _eng.agriculture_news(limit=limit if limit is not None else 30,
                                         since_hours=query.get("since_hours", 0))
        if kind == "mcp":
            from . import mcp as _m  # 惰性 import，避免顶层连带
            return _m.agriculture(limit=query.get("limit", 10),
                                  since_hours=query.get("since_hours", 48),
                                  symbols=query.get("symbols", ""))
        return self.fetch_data(limit=query.get("limit", 10),
                               since_hours=query.get("since_hours", 48),
                               symbols=query.get("symbols", ""))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托域内既有请求层 engine._fetch（urllib + 浏览器 UA + gzip + 重试，
        返回 (html|None, err|None)）；域内无 _http_get，不新建请求层。
        额外 kwargs 预留（_fetch 仅接受 url，忽略），沿用现有抓取行为。
        """
        return _eng._fetch(url)

    # ---------- 特殊适配（agriculture 特有） ----------
    def _adapt(self, raw, kind="crop"):
        """USDA 数值解析 / 中国政策特殊适配，委托现有 engine._parse_*。

        kind='crop'  → engine._parse_nass_csv + _build_crop_items（NASS ZIP 内
                       t195 面积 / t196 单产·产量 CSV → 主要作物条目，真值）；
        kind='esmis' → engine._parse_esmis（ESMIS 报告行：详情 View / PDF/TXT/ZIP）；
        kind='moa'   → engine._moa_items（农业农村部列表页文章，日期取自 URL）；
        kind='hit'   → engine._agri_hit（农业关键词命中判定）。
        fail-closed：无效 kind / 解析失败 → None（不伪造）。
        """
        try:
            if kind == "crop":
                if isinstance(raw, (list, tuple)) and len(raw) == 2:
                    area, yp = _eng._parse_nass_csv(raw[0], raw[1])
                    return _eng._build_crop_items(area, yp)
                return _eng._build_crop_items(*raw) if isinstance(raw, (list, tuple)) else None
            if kind == "esmis":
                doc, path, type_cn = raw
                return _eng._parse_esmis(doc, path, type_cn)
            if kind == "moa":
                doc, base = raw
                return _eng._moa_items(doc, base)
            if kind == "hit":
                return _eng._agri_hit(raw)
        except Exception:
            return None
        return None
