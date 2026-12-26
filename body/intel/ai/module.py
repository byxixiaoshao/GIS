#!/usr/bin/env python3
"""ai 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

AiModule 收拢 monitor/domains/ai 的 AI/科技采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接现有 fetch_ai_tech/fetch_ai_models/fetch_tech_frontier）
  ② clean_data      清洗（字段归一 + 去重，逐条 _adapt）
  ③ store_data      存库（落库快照，委托 core_engine._save_snapshot；tech 无独立落库 → 明确说明）
  ④ output_data     输出（O端 给：tools get_tech_sector_data/get_tech_news + fetch_* 查询）
  ⑤ request         请求（统一委托 core_engine.creq.get，沿用现有抓取请求）
  _adapt            特殊适配（ai 特有：模型榜/论文/芯片/repo 条目字段归一 + 去重键）

向后兼容：不改变现有 fetch_ai_tech/fetch_ai_models/fetch_tech_frontier/get_tech_* 的
语义与签名（AiModule 只收拢引用，不复制实现）；fail-closed：数据不足/请求失败 →
status=blocked（由调用方处理，本骨架不伪造任何数值/标题/日期）。

对接说明（ai 域现有实现，均委托不复制）：
  - ① 输入：collect.fetch_ai_tech / fetch_ai_models / fetch_tech_frontier（确定性抓取）。
  - ② 清洗：现有 fetch 内嵌各源归一/排序/去重（_apply_sort 等）；本骨架把"字段级归一"
    抽成 _adapt 独立方法（各源条目格式不同，逐条归一 + 去重键），不重复抓取/排序逻辑。
  - ③ 存库：models/frontier 现有经 core_engine._save_snapshot 落库快照（cache 表，
    幂等 INSERT OR REPLACE）；tech（fetch_ai_tech 的 news）现有落库在 get_tech_news
    （抓取+落库一体，无独立 store 函数）→ store_data 对 tech 返回 0 并说明。
  - ④ 输出：tools.get_tech_sector_data / get_tech_news + collect.fetch_*（与 mcp/routes 同源）。
  - ⑤ 请求：ai 域无 _http_get（已查实），委托 core_engine.creq.get（与现有抓取同层
    curl_cffi，沿用 UA 伪装/超时，不新建）。

对外：AiModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
from . import collect as _col
from . import tools as _tools
import body.core.data_engine.core_engine as _ce

# ai 特有数值字段（可转 float，字段归一用；非数值/None 保持原样，fail-closed 不估算）
_NUM_FIELDS = ("price", "change_pct", "stars", "score", "elo", "win_rate",
               "index", "ug_index", "intelligence_index")


def _adapt_ai_item(item):
    """单条 AI/科技条目字段归一（ai 特有）。

    从各 fetch 输出条目抽出字段级归一逻辑，供 AiModule._adapt / _adapt_many 复用；
    返回新 dict（不改调用方原条目）；数值字段（price/stars/score/elo 等）尝试转 float，
    非数值/无法解析保持原样（不估算，fail-closed）；字符串字段去空白。
    不复制抓取/去重/排序逻辑（现有 fetch 内嵌去重排序已生效）。
    """
    it = dict(item or {})
    for k, v in list(it.items()):
        if isinstance(v, str):
            it[k] = v.strip()
    for k in _NUM_FIELDS:
        if k in it and it[k] is not None:
            try:
                it[k] = float(it[k])
            except (TypeError, ValueError):
                pass  # 非数值保持原样（不估算）
    return it


def _item_key(item):
    """条目去重键（ai 特有）：name/model/repo/title/id/symbol 首个非空（小写去空白）。"""
    it = item or {}
    for k in ("name", "model", "repo", "title", "id", "symbol"):
        v = it.get(k)
        if v is not None and str(v).strip():
            return str(v).strip().lower()
    return ""


def _dedup(items, key=_item_key):
    """按 _item_key 去重保序（保持首见）；空键条目保留（不误删）。"""
    out, seen = [], set()
    for it in items or []:
        k = key(it)
        if k and k in seen:
            continue
        if k:
            seen.add(k)
        out.append(it)
    return out


class AiModule:
    """AI/科技情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, kind="tech", **kwargs):
        """从数据源抓取原始 AI/科技数据。

        kind:
          tech（默认）→ fetch_ai_tech（科技产业行情 + 科技新闻，确定性客观抓取）
          models       → fetch_ai_models（AI 前沿模型榜，多源：OpenRouter/HF UGI/AA/LMArena）
          frontier     → fetch_tech_frontier（科技前沿：arxiv 论文 + GitHub 仓库 + 芯片动态）
        返回现有 fetch_* 的 dict（行为不变，含 status/as_of/sources 等）；
        数据源全部不可用 → status=blocked（调用方 fail-closed，不伪造）。
        收拢不重复：直接委托 collect.fetch_*（现有逻辑不变）。
        """
        if kind == "models":
            return _col.fetch_ai_models(**kwargs)
        if kind == "frontier":
            return _col.fetch_tech_frontier(**kwargs)
        return _col.fetch_ai_tech(**kwargs)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw, kind="tech"):
        """脏数据/格式/去重/归一。

        raw 为 fetch_data 返回的 dict（{status, ...}）；按 kind 对其中条目列表逐条
        _adapt + 去重（ai 特有去重键），返回清洗后 dict（保留 status/as_of 不变）。
        非预期结构（无条目列表）返回原样；空条目保留（由调用方 fail-closed 处理）。
        收拢不重复：字段级归一抽自现有 fetch 内嵌逻辑（_adapt），去重为骨架层新增
        （各源条目不同，去重键 _item_key），不改现有 fetch 行为。
        """
        if not isinstance(raw, dict):
            return raw
        out = dict(raw)

        def _clean_list(items):
            return _dedup([self._adapt(it) for it in (items or [])])

        if kind == "tech":
            sector = out.get("sector")
            if isinstance(sector, dict):
                ns = dict(sector)
                for sec in ("tech_giants", "tech_etfs"):
                    if isinstance(ns.get(sec), list):
                        ns[sec] = _clean_list(ns[sec])
                out["sector"] = ns
            # sector=None（数据降级）保留原样，不改为 {}（fail-closed 不改降级标记）
            if isinstance(out.get("news"), list):
                out["news"] = _clean_list(out["news"])
        elif kind == "models":
            sources = out.get("sources") or []
            if isinstance(sources, list):
                ns = []
                for s in sources:
                    if isinstance(s, dict):
                        ss = dict(s)
                        if isinstance(ss.get("models"), list):
                            ss["models"] = _clean_list(ss["models"])
                            ss["count"] = len(ss["models"])
                        ns.append(ss)
                    else:
                        ns.append(s)
                out["sources"] = ns
                if "count" in out:
                    out["count"] = sum(s.get("count", 0) if isinstance(s, dict) else 0
                                       for s in ns)
        elif kind == "frontier":
            for key in ("papers_ai", "papers_chip", "repos", "chip_news"):
                if isinstance(out.get(key), list):
                    out[key] = _clean_list(out[key])
        return out

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned, kind="tech"):
        """落库，返回入库数（0/1）。

        models/frontier：委托 core_engine._save_snapshot（cache 表 snap_ 前缀，幂等
        INSERT OR REPLACE），cleaned 为清洗后 dict；有数据 → 1，否则 0（fail-closed）。
        tech（fetch_ai_tech）：现有落库在 get_tech_news（抓取+落库一体，news 表），
        **无独立落库函数** → 返回 0 并说明（不伪造入库数）；实际入库在 fetch_data/
        get_tech_news 内已完成。
        收拢不重复：委托现有落库入口（_save_snapshot），不复制写库逻辑。
        """
        if kind == "models":
            if cleaned and cleaned.get("status") == "ok" and cleaned.get("sources"):
                _ce._save_snapshot("ai_models", cleaned)
                return 1
            return 0  # 无有效数据 → 不入库（fail-closed，不伪造）
        if kind == "frontier":
            if cleaned and cleaned.get("status") == "ok" and (
                    cleaned.get("papers_ai") or cleaned.get("papers_chip")
                    or cleaned.get("repos") or cleaned.get("chip_news")):
                _ce._save_snapshot("tech_frontier", cleaned)
                return 1
            return 0  # 无有效数据 → 不入库（fail-closed，不伪造）
        # tech：无独立落库（见 docstring）
        return 0

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        与 mcp.py / routes.py 同源：
          kind='tech'（默认）→ fetch_ai_tech（聚合 sector+news，mcp 同源）；
          kind='sector'     → get_tech_sector_data（tools 现有，科技产业行情）；
          kind='tech_news'  → get_tech_news（tools 现有，科技新闻，limit 可调）；
          kind='models'     → fetch_ai_models（模型榜）；
          kind='frontier'   → fetch_tech_frontier（科技前沿）。
        收拢不重复：委托现有 fetch_*/get_*（现有逻辑不变）。
        """
        kind = query.pop("kind", "tech") or "tech"
        if kind == "sector":
            return _tools.get_tech_sector_data()
        if kind == "tech_news":
            return _tools.get_tech_news(limit=query.get("limit", 10))
        if kind == "models":
            return _col.fetch_ai_models(**query)
        if kind == "frontier":
            return _col.fetch_tech_frontier(**query)
        return _col.fetch_ai_tech(**query)

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        ai 域无 _http_get（已查实），委托 core_engine.creq.get（与现有 fetch_ai_tech/
        fetch_ai_models 同一 curl_cffi 请求层，保持 UA 伪装/超时/重试行为不变；
        用户确认不新建 _http_get，沿用既有请求层）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（ai 特有） ----------
    def _adapt(self, item):
        """单条 AI/科技条目特殊适配：字段归一（ai 特有）。

        模型榜/论文/芯片/repo/sector 条目字段归一（字符串去空白 + 数值转 float），
        插在 ② 清洗（clean_data 逐条调 _adapt_ai_item）。返回新 dict（不改原条目）。
        """
        return _adapt_ai_item(item)
