#!/usr/bin/env python3
"""fund 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

FundModule 收拢 monitor/domains/fund 的基金采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接 collect.fetch_fund）
  ② clean_data      清洗（无独立清洗函数 → 字段级归一抽成 _adapt，逐条归一）
  ③ store_data      存库（落库 fund.db fund_data，对接现有 fund_engine.upsert_fund）
  ④ output_data     输出（O端 给：MCP fund 工具 / WebUI /funds 快照 / 历史净值）
  ⑤ request         请求（fund 无 _http_get，统一委托 core_engine.creq.get）
  _adapt            特殊适配（fund 特有：场外净值/场内 ETF 归一 → type + 统一 price 字段）

向后兼容：不改变现有 fetch_fund（collect）与 fund_engine 各函数（get_snapshot/
get_nav_history/upsert_fund/get_conn）的语义与签名（FundModule 只收拢引用，不复制实现）；
fail-closed：数据不足/请求失败 → blocked 或 0 入库（不伪造任何数值/标题/日期）。

对接说明（fund 域现有实现，均委托不复制）：
  - ① 输入：collect.fetch_fund（新浪场内 ETF 实时 + 东财场外净值，确定性客观抓取）。
  - ② 清洗：fund 域**无独立清洗函数**（collect.fetch_fund 内嵌逐行解析，未抽独立）；
    本骨架把「字段级归一」抽成 _adapt 独立方法（场外净值/场内 ETF 归一：字符串去空白、
    数值转 float、type 标注、统一 price 字段），不重复抓取/解析逻辑（fail-closed 不估算）。
  - ③ 存库：fund 域落库在 monitor/fund_engine.py（fund.db fund_data 表，INSERT OR REPLACE）；
    委托现有 fund_engine.get_conn + upsert_fund（现有 store 原语），不复制写库逻辑。
  - ④ 输出：MCP fund 工具（ce.fetch_fund 同源）/ WebUI /funds（fund_engine.get_snapshot）/
    历史净值（fund_engine.get_nav_history），与 mcp.py / routes.py / api_v1.py 同源。
  - ⑤ 请求：fund 域无 _http_get（已查实），委托 core_engine.creq.get（与现有 fetch_fund
    同一 curl_cffi 请求层，保持 UA 伪装/超时/重试行为不变；用户确认不新建 _http_get）。

对外：FundModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
from . import collect as _collect
import body.core.data_engine.core_engine as _ce

# fund 特有数值字段（可转 float，字段归一用；非数值/None 保持原样，fail-closed 不估算）
_NUM_FIELDS = ("price", "nav", "change_pct", "volume",
               "estimate", "est_change_pct")


def _fund_type(item):
    """fund 特有：判断条目类型（etf=场内实时 / offsite=场外净值）。"""
    it = item or {}
    if it.get("type") in ("etf", "offsite"):
        return it["type"]
    if it.get("nav") is not None:
        return "offsite"
    return "etf"


class FundModule:
    """基金情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, etf=None, offsite=None):
        """从数据源抓取基金（场内 ETF 实时 + 场外净值）。

        委托 collect.fetch_fund（新浪场内 ETF 批量 + 东财场外净值；裸 6 位代码自动补
        sh/sz 前缀）。返回 {etf:[], offsite:[]}；数据源不可用 → 对应子列表为空
        （fail-closed，由调用方按 blocked 处理，不伪造）。
        收拢不重复：直接委托 collect.fetch_fund（现有逻辑不变）。
        """
        return _collect.fetch_fund(etf=etf, offsite=offsite)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw):
        """脏数据/格式/去重/归一。

        对 fetch_data 输出 {etf:[], offsite:[]} 各条目逐条 _adapt 字段归一
        （场外净值/场内 ETF 归一：字符串去空白、数值转 float、type 标注、统一 price）。
        返回清洗后 {etf:[], offsite:[]}（结构不变，保留空列表由调用方 fail-closed 处理）。
        收拢不重复：fund 域无独立清洗函数，字段级归一抽自现有 fetch 内嵌解析
        （_adapt），不改现有 fetch_fund 行为；去重/排序由数据源顺序保证（不新增）。
        """
        raw = raw or {}
        return {"etf": [self._adapt(x) for x in (raw.get("etf") or [])],
                "offsite": [self._adapt(x) for x in (raw.get("offsite") or [])]}

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned, db_path=None):
        """落库基金快照到 fund.db fund_data 表，返回入库数（0/N）。

        委托现有 fund_engine.get_conn + upsert_fund（INSERT OR REPLACE，主键=code，
        复用现有 schema，不新增表/列）；场外净值/场内 ETF 分别映射 type=offsite/etf。
        无有效条目（缺 code/price/nav）→ 不入库（fail-closed，不伪造入库数）。
        收拢不重复：委托现有 store 原语（fund_engine.upsert_fund），不复制写库逻辑。
        """
        from body.core.data_engine import fund_engine as _fe  # 懒加载：仅在存库时引入（monitor/ 在 sys.path）
        conn = _fe.get_conn(db_path) if db_path else _fe.get_conn()
        try:
            n = 0
            items = list(cleaned.get("etf") or []) + list(cleaned.get("offsite") or [])
            for item in items:
                it = self._adapt(item)  # 归一（含 type 标注）
                price = it.get("price") if it.get("price") is not None else it.get("nav")
                if not it.get("code") or price is None:
                    continue  # 缺 code/价格 → fail-closed 跳过，不伪造
                rec = {
                    "code": it.get("code"),
                    "name": it.get("name") or it.get("code"),
                    "type": it.get("type") or _fund_type(it),
                    "price": price,
                    "change_pct": it.get("change_pct"),
                    "volume": it.get("volume"),
                    "amount": it.get("amount"),
                    "nav_date": it.get("nav_date"),
                    "estimate": it.get("estimate"),
                    "est_change_pct": it.get("est_change_pct"),
                }
                _fe.upsert_fund(conn, rec)
                n += 1
            conn.commit()
            return n
        finally:
            conn.close()

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        与 mcp.py / routes.py / api_v1.py 同源：
          kind='snapshot'   → fund_engine.get_snapshot（WebUI /funds 基金快照，SQLite 读）；
          kind='nav_history'→ fund_engine.get_nav_history(code)（历史净值，code 必填）；
          默认（无 kind）   → collect.fetch_fund（MCP fund 工具 / api_v1 /market/fund 同源）。
        etf/offsite 可透传（默认取 DEFAULT_QUERIES['fund']）。空/无匹配 → 空列表
        （fail-closed，不伪造）。
        """
        kind = query.get("kind")
        if kind == "snapshot":
            from body.core.data_engine import fund_engine as _fe  # 懒加载
            return _fe.get_snapshot()
        if kind == "nav_history":
            from body.core.data_engine import fund_engine as _fe  # 懒加载
            code = query.get("code")
            if not code:
                return {"status": "blocked", "reason": "nav_history 需 code（fail-closed）"}
            return _fe.get_nav_history(code)
        return self.fetch_data(etf=query.get("etf"), offsite=query.get("offsite"))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托 core_engine.creq.get（fund 无 _http_get；沿用既有请求层 curl_cffi，
        保持限流/重试行为不变；用户确认不新建 _http_get）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（fund 特有） ----------
    def _adapt(self, item):
        """单条基金条目特殊适配：场外净值/场内 ETF 归一（fund 特有）。

        委托模块内 _adapt_fund_item：字符串字段去空白（code/name/nav_date）、
        数值字段转 float（price/nav/change_pct/volume/estimate/est_change_pct）、
        type 标注（etf/offsite）、统一 price 字段（场外净值映射 price=nav）。
        返回新 dict（不改调用方原条目）；非数值/None 保持原样（fail-closed 不估算）。
        """
        return _adapt_fund_item(item)


def _adapt_fund_item(item):
    """单条基金条目字段归一（fund 特有，模块内供 FundModule._adapt 复用）。

    从 collect.fetch_fund 输出条目抽出字段级归一逻辑；返回新 dict（不改原条目）。
    归一：①字符串去空白 ②数值转 float（非数值保持原样）③type 标注（etf/offsite）
    ④统一 price 字段（场外净值 price=nav，与场内 ETF price 对齐，向后兼容保留 nav）。
    """
    it = dict(item or {})
    for k in ("code", "name", "nav_date"):
        if isinstance(it.get(k), str):
            it[k] = it[k].strip()
    for k in _NUM_FIELDS:
        if k in it and it[k] is not None:
            try:
                it[k] = float(it[k])
            except (TypeError, ValueError):
                pass  # 非数值保持原样（不估算，fail-closed）
    # 归一：type 标注 + 统一 price 字段
    t = _fund_type(it)
    it["type"] = t
    if t == "offsite" and it.get("price") is None and it.get("nav") is not None:
        it["price"] = it["nav"]  # 场外净值对齐统一 price 字段（保留 nav，向后兼容）
    return it
