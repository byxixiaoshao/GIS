#!/usr/bin/env python3
"""commodities 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

CommoditiesModule 收拢 monitor/domains/commodities 的商品采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接现有 collect.fetch_commodities）
  ② clean_data      清洗（品种键/价格归一 + 比价，委托 collect.clean_commodities）
  ③ store_data      存库（落库 commodities 表，委托 tools.store_commodities）
  ④ output_data     输出（O端 给：get_commodities / get_commodities_history / fetch_data）
  ⑤ request         请求（统一委托 core_engine.creq.get，沿用现有抓取请求层，不新建 _http_get）
  _adapt            特殊适配（commodities 特有：品种键/比价归一，委托 collect._normalize_item / _build_ratios）

向后兼容：不改变现有 fetch_commodities / get_commodities / get_commodities_history /
store_commodities 的语义与签名（CommoditiesModule 只收拢引用，不复制实现）；
fail-closed：价格缺失 → unavailable/blocked（不伪造）；无有效价入库 → 0（不入库）。

对外：CommoditiesModule（fetch_data/clean_data/store_data/output_data/request/_adapt/_adapt_ratios）
"""
from . import collect as _collect
from . import tools as _tools
import body.core.data_engine.core_engine as _ce


class CommoditiesModule:
    """大宗商品情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, symbols="", days=0):
        """从数据源抓取大宗商品实时行情（+ 可选近 N 日历史）。

        委托 collect.fetch_commodities（tools_api.get_commodities 实时价 + 可选历史）。
        返回 {keys, ok, items, ratios, unavailable, unknown_symbols, as_of_note}；
        全部价格缺失 → blocked（fail-closed，不伪造）。
        """
        return _collect.fetch_commodities(symbols=symbols, days=days)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw, keys=None, days=0, hist_map=None):
        """清洗/归一：从 get_commodities 原始 dict 规范化为 items + ratios + ok/unavailable。

        委托 collect.clean_commodities（抽独立，不复制）；价格缺失 → unavailable（fail-closed）。
        raw: get_commodities 原始 {key: {...}} dict（或 fetch_data 输出的 items）。
        """
        return _collect.clean_commodities(raw, keys=keys, days=days, hist_map=hist_map)

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned):
        """落库当日商品收盘到 commodities 表，返回入库数（int）。

        委托 tools.store_commodities（复用 tools_api._store_commodities 现有落库逻辑）；
        cleaned 为 {items: {...}} 或直接 items dict；无有效价 → 0（fail-closed，不入库）。
        """
        if isinstance(cleaned, dict) and "items" in cleaned:
            return _tools.store_commodities(cleaned.get("items"))
        return _tools.store_commodities(cleaned)

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        kind='history'  → get_commodities_history（code/days 可调）；
        kind='items'    → get_commodities（实时行情 JSON 字符串）；
        默认（无 kind） → fetch_data（实时行情 + 可选历史，现有行为不变）。
        symbols/days/code 可覆盖标的。
        """
        kind = query.get("kind")
        if kind == "history":
            return _tools.get_commodities_history(query.get("code", ""),
                                                  query.get("days", 30))
        if kind == "items":
            return _tools.get_commodities()
        return self.fetch_data(symbols=query.get("symbols", ""),
                               days=query.get("days", 0))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托 core_engine.creq.get（与现有抓取同一请求层，保持行为不变；现有无
        _http_get，不新建，沿用 curl_cffi 请求限流/重试/会话）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（commodities 特有：品种键/比价归一） ----------
    def _adapt(self, item, key=None, days=0, hist=None):
        """单条商品条目特殊适配：品种键/价格归一（+ 可选 history）。

        commodities 特有（key 归一 + price 转 float + as_of 提取），委托
        collect._normalize_item；插在②清洗（clean_data 逐条调）。
        """
        k = key if key is not None else (item or {}).get("key")
        return _collect._normalize_item(k, item, days=days, hist=hist)

    def _adapt_ratios(self, items):
        """比价归一（金银比/金油比/铜油比/豆玉比/油粕比），委托 collect._build_ratios。

        任一价缺失 → value=None + note（fail-closed，不估算）。
        """
        return _collect._build_ratios(items)
