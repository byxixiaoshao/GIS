#!/usr/bin/env python3
"""fx 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

FxModule 收拢 monitor/domains/fx 的外汇采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接现有 core_engine.fx_history/fx_currencies/fx_spot）
  ② clean_data      清洗（币种对归一 + 历史点归一去重，逐条 _adapt）
  ③ store_data      存库（fx 无独立落库入口，明确说明；持久化内嵌于抓取路径）
  ④ output_data     输出（O端 给：tools.get_fx_history/get_fx_currencies、mcp.fx/fx_currencies）
  ⑤ request         请求（统一委托 core_engine.creq.get，沿用现有抓取请求层）
  _adapt            特殊适配（fx 特有：三角换算委托 core_engine + 币种对/单点归一）

向后兼容：不改变现有 core_engine.fx_history/fx_currencies/fx_spot 与
tools.get_fx_* / mcp.fx 的语义与签名（FxModule 只收拢引用，不复制实现）；
fail-closed：请求失败/数据不足 → 由调用方按 blocked 处理（本骨架不伪造任何数值/日期）。

说明：fx 域无 collect.py（采集逻辑在 core_engine：东财日频 K 线 + USDX 三角换算 + fx.db 缓存），
tools.get_fx_history/get_fx_currencies 与 mcp.fx/fx_currencies 均为其薄包装（JSON/信封序列化）；
本骨架直接对接 core_engine 底层抓取（返回结构化数据），不重复序列化。

对外：FxModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
from . import tools as _tools
import body.core.data_engine.core_engine as _ce


class FxModule:
    """外汇情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, base="USD", quote="CNY", days=365, kind="history"):
        """从数据源抓取原始数据。

        kind:
          history（默认）→ core_engine.fx_history（任意货币对历史，东财日频 K 线
                           + USDX 三角换算 + fx.db 缓存；返回 [(date, rate)] 升序）
          currencies     → core_engine.fx_currencies（全量货币清单 dict）
          spot           → core_engine.fx_spot（当前汇率，1 base = ? quote；无数据 None）
        days 受 core_engine.FX_MAX_DAYS（3000 天）上限约束（core_engine 内部收敛）。
        tools.get_fx_history/mcp.fx 均为 core_engine.fx_history 的薄包装（JSON/信封序列化），
        本方法直接对接底层抓取（结构化），不重复序列化（委托现有，不复制逻辑）。
        无数据/失败 → [] 或 None（调用方 fail-closed，不伪造）。
        """
        if kind == "currencies":
            return _ce.fx_currencies()
        if kind == "spot":
            return _ce.fx_spot(base=base, quote=quote)
        return _ce.fx_history(base=base, quote=quote, days=days)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw):
        """脏数据/格式/去重/归一。

        raw 为 fetch_data(kind='history') 的输出（[(date, rate)] 或 [date, rate] 点）。
        逐条 _adapt（币种对/单点归一），按 date 去重 + 升序排序 + 丢弃无效点；
        返回清洗后 [[date, rate], ...]（date str、rate float）。
        空/非法输入 → []（fail-closed，不伪造）。
        """
        if not isinstance(raw, (list, tuple)):
            return []
        out, seen = [], set()
        for item in raw:
            point = self._adapt(item)
            if point is None:
                continue  # 无效点丢弃（fail-closed，不估算）
            d, r = point
            if d in seen or r is None:
                continue
            seen.add(d)
            out.append([d, r])
        out.sort(key=lambda x: x[0])
        return out

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned):
        """落库，返回入库数。

        fx 无独立落库入口：持久化内嵌于 core_engine 抓取路径
        （core_engine.fx_history → _fx_usd_series → fx_daily 表 INSERT OR REPLACE），
        不对外暴露独立 store_* 函数。本骨架不新建落库（不复制逻辑、不改 DB schema），
        故返回 0 并明确说明（无独立落库 → 不入库，fail-closed 不伪造入库数）。
        cleaned 参数预留（当前持久化随抓取完成，本方法为独立落库入口占位）。
        """
        return 0

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, kind="history", **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        与 tools.get_fx_* / mcp.fx 同源（均委托 core_engine，此处收拢引用）：
          kind='history'（默认）→ tools.get_fx_history（JSON 字符串，现有行为不变）
          kind='currencies'     → tools.get_fx_currencies（JSON 字符串，现有行为不变）
          kind='mcp'            → mcp.fx / mcp.fx_currencies（dict 信封，MCP 查询同源）
        query 透传 base/quote/days（history/mcp）或 currencies=1（mcp 选清单）。
        收拢不重复：委托 tools/mcp 现有函数（逻辑不变）。
        """
        if kind == "currencies":
            return _tools.get_fx_currencies()
        if kind == "mcp":
            from . import mcp as _mcp
            if query.get("currencies"):
                return _mcp.fx_currencies()
            return _mcp.fx(base=query.get("base", "USD"),
                           quote=query.get("quote", "CNY"),
                           days=query.get("days", 365))
        return _tools.get_fx_history(base=query.get("base", "USD"),
                                     quote=query.get("quote", "CNY"),
                                     days=query.get("days", 365))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托 core_engine.creq.get（curl_cffi，与现有 fx 抓取同一请求层，
        保持抓取行为不变；fx 无独立 _http_get，沿用现有请求限流/重试，不新建）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（fx 特有） ----------
    def _adapt(self, item):
        """单条 fx 条目特殊适配（插在②清洗，clean_data 逐条调）。

        fx 特有：
          - 三角换算（rate = USDXxx_quote / USDXxx_base）由 core_engine.fx_history
            完成（委托现有，不复制）；
          - 币种对归一（str 输入 → (base, quote)）：大小写/斜杠/连写归一，
            委托 core_engine._FX_BASES/_fx_quote_code（现有逻辑，不复制）；
          - 单点归一（(date, rate) 输入 → (date, rate)）：date 去空白、rate 转 float；
            非法/非数值 → None（fail-closed 不伪造）。

        返回 (base, quote)（str 输入）或 (date, rate)（点输入）或 None（非法）。
        """
        if isinstance(item, str):
            return self._normalize_pair(item)
        if isinstance(item, (list, tuple)) and len(item) == 2:
            return self._normalize_point(item)
        return None

    # ---------- 币种对归一（fx 特有，委托 core_engine 现有逻辑） ----------
    @staticmethod
    def _normalize_pair(code):
        """币种对代码归一：'USDCNY'/'usd/cny'/'USD/CNY' → ('USD','CNY')。

        委托 core_engine._FX_BASES（基准前缀表）+ _fx_quote_code（报价提取）；
        无法解析 → None（fail-closed 不伪造）。
        """
        c = str(code or "").strip().upper().replace("/", "")
        if not c:
            return None
        for b in getattr(_ce, "_FX_BASES", ("USD", "EUR", "GBP", "HKD", "NZD", "SGD")):
            if c.startswith(b):
                try:
                    q = _ce._fx_quote_code(c)
                except Exception:
                    q = None
                return (b, q) if q else None
        return None

    # ---------- 单点归一（fx 特有，fail-closed） ----------
    @staticmethod
    def _normalize_point(item):
        """历史点归一：(date, rate) → (date, float(rate))；非法 → None。

        date 去空白字符串；rate 转 float（非法/NaN → None）；date 空 → None。
        """
        try:
            d, r = item[0], item[1]
        except Exception:
            return None
        d = str(d or "").strip()
        if not d:
            return None
        try:
            r = float(r)
        except (TypeError, ValueError):
            return None
        if r != r:  # NaN
            return None
        return (d, r)
