#!/usr/bin/env python3
"""policy 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

PolicyModule 收拢 monitor/domains/policy 的政策采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接 collect.fetch_policy_events）
  ② clean_data      清洗（跨源标题去重 + 时间窗过滤，委托 collect._dedupe_policy_items）
  ③ store_data      存库（落库 policies 表，委托 tools_api.ingest_policies，返回入库数）
  ④ output_data     输出（O端 给：get_latest_policies / search_policy）
  ⑤ request         请求（统一委托 core_engine.creq.get，沿用现有抓取请求层）
  _adapt            特殊适配（policy 特有：政策类型/鹰鸽倾向/影响资产归一，委托 sub_agents.PolicyAgent）
  analyze_policy    政策结构化解读（委托 sub_agents.PolicyAgent.analyze_policy，LLM/规则降级）

向后兼容：不改变现有 fetch_policy_events/_dedupe_policy_items/ingest_policies/
get_latest_policies/search_policy 的语义与签名（PolicyModule 只收拢引用，不复制实现）；
fail-closed：请求失败/数据不足 → 由调用方按 blocked 处理（本骨架不伪造任何数值/标题）。

对外：PolicyModule（fetch_data/clean_data/store_data/output_data/request/_adapt/analyze_policy）
"""
import datetime as _dt

from . import collect as _collect
from . import tools as _tools
import body.core.data_engine.core_engine as _ce
from body.subagents import sub_agents as _sa
from body.core.data_engine import tools_api as _ta


def _default_hours():
    """默认回溯窗口（小时）：取 collect 配置 DEFAULT_QUERIES['policy']['hours']，缺 24。

    与 collect.fetch_policy_events 内部 hours 缺省口径一致（避免散落魔数）。
    """
    try:
        q = getattr(_collect, "DEFAULT_QUERIES", {}) or {}
        return int((q.get("policy") or {}).get("hours", 24))
    except Exception:
        return 24


class PolicyModule:
    """政策情报模块统一骨架（5 类方法 + 特殊适配 + analyze_policy）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, keywords=None, hours=None, max_per_source=None):
        """从官方政策源抓取过去 N 小时宏观政策事件（对接 collect.fetch_policy_events）。

        委托 collect.fetch_policy_events（官方源 rss/govcn/us_treasury 默认全收 +
        内容地区打标 + 内部 _dedupe_policy_items 去重/时间窗）；返回
        [{title,url,source,published,region}]。全部源不可用 → []（调用方 fail-closed）。
        收拢不重复：直接委托 collect.fetch_policy_events（现有逻辑不变）。
        """
        return _collect.fetch_policy_events(keywords=keywords, hours=hours,
                                            max_per_source=max_per_source)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw, hours=None):
        """脏数据/格式/去重/归一（跨源标题去重 + 时间窗过滤）。

        从 fetch 抽出：委托 collect._dedupe_policy_items（标题去空白/标点归一比对，
        保留首见源；按发布时间过滤到过去 N 小时，无有效日期条目保留并标注）。
        raw 为空 → []（fail-closed，不伪造）。hours 缺省取 collect 配置（默认 24）。
        """
        raw = raw or []
        if not raw:
            return []
        hours = int(hours) if hours is not None else _default_hours()
        cutoff = _dt.datetime.now() - _dt.timedelta(hours=hours)
        return _collect._dedupe_policy_items(raw, hours, cutoff)

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned=None, hours=168, max_per_source=25):
        """落库 policies 表，返回新增条数（对接 tools_api.ingest_policies）。

        委托 tools_api.ingest_policies（现有落库：内部 fetch_policy_events +
        INSERT OR IGNORE INTO policies，返回新增数），不复制 INSERT 语句。
        cleaned 参数为接口对齐保留（模块骨架 ③ 收 cleaned；现有落库 ingest_policies
        自身 fetch+store，实际入库以其为准）。抓取/入库失败 → 返回 0（现有行为，
        fail-closed 不伪造入库数；调用方可再查 fetch_data 判断是否 blocked）。
        """
        return _ta.ingest_policies(hours=hours, max_per_source=max_per_source)

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/搜索（WebUI/api_v1/mcp 调）。

        query 含 keyword/kw → search_policy（关键词在 title/content 模糊匹配）；
        默认（无 keyword） → get_latest_policies（时间倒序）。
        region/limit 可透传（region: all/CN/US/EU/JP/HK；limit 上限 50）。
        收拢不重复：委托 tools.get_latest_policies/search_policy（现有逻辑不变）。
        """
        keyword = query.get("keyword") or query.get("kw")
        if keyword:
            return _tools.search_policy(str(keyword).strip(),
                                        limit=query.get("limit", 10))
        return _tools.get_latest_policies(region=query.get("region", "all"),
                                          limit=query.get("limit", 10))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托 core_engine.creq.get（policy 无 _http_get；沿用既有请求层 curl_cffi，
        保持限流/重试行为不变；用户确认不新建 _http_get）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（policy 特有） ----------
    def _adapt(self, item):
        """单条政策条目特殊适配：政策类型/鹰鸽倾向/影响资产归一（委托现有解析）。

        policy 特有（政策类型/鹰鸽倾向/影响资产）：委托 sub_agents.PolicyAgent
        （_rule_based 本地关键词规则分类，确定性、fail-closed 不依赖 LLM）；
        字段级：title/source/published/region/url/content 去空格 + 地区打标
        （委托 collect.detect_region，无命中保留原 region 不覆盖）。返回新 dict
        （不改调用方原条目）。
        """
        it = dict(item) if hasattr(item, "keys") else dict(item or {})
        for k in ("title", "source", "published", "region", "url", "content"):
            if isinstance(it.get(k), str):
                it[k] = it[k].strip()
        # 地区打标（委托 collect.detect_region 现有解析；无命中保留已有 region）
        title = it.get("title") or ""
        if title:
            try:
                r = _collect.detect_region(title)
                if r and r != "OT":
                    it["region"] = r
            except Exception:
                pass  # 打标失败保留原 region（fail-closed，不伪造）
        # 政策类型/鹰鸽倾向/影响资产归一（委托现有 PolicyAgent._rule_based 关键词分类；
        # 不覆盖 region——_rule_based 的 region 为中文标签，region 码由上文打标保留）
        try:
            cls = _sa.PolicyAgent._rule_based([it])[0]
        except Exception:
            cls = {}
        for k in ("policy_type", "hawkish_or_dovish", "affected_assets",
                  "impact_magnitude", "reasoning", "degraded", "degraded_reason"):
            if k in cls:
                it[k] = cls[k]
        return it

    # ---------- 政策结构化解读（LLM/规则降级，fail-closed） ----------
    def analyze_policy(self, events):
        """政策结构化解读（政策类型/鹰鸽倾向/影响资产/力度/逻辑）。

        委托 sub_agents.PolicyAgent.analyze_policy（LLM 解读，未配置/失败回退本地
        关键词规则降级，每条标 degraded）；空输入 → []（fail-closed，不伪造）。
        """
        return _sa.PolicyAgent().analyze_policy(events or [])
