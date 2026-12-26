#!/usr/bin/env python3
"""gold 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

GoldModule 收拢 monitor/domains/gold 的黄金采集/清洗/入库/输出/请求，
形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data      输入（I端 收，对接现有 fetch_gold）
  ② clean_data      清洗（现货/ETF 适配归一，委托 engine._clean_gold）
  ③ store_data      存库（落库 gold_minute 快照，委托 engine.store_gold_snapshot）
  ④ output_data     输出（O端 给：get_gold_price / gold_minute_series / fetch_gold）
  ⑤ request         请求（统一委托 core_engine.creq.get，沿用现有抓取请求）
  _adapt            特殊适配（gold 特有：现货/ETF 字段归一，委托 engine._adapt_gold_item）
  get_gold_price    实时价 + 短均线 MA5/10 + 量能（fail-closed）

向后兼容：不改变现有 fetch_gold/gold_minute_*/get_gold_nasdaq_closes 的语义与签名
（GoldModule 只收拢引用，不复制实现）；fail-closed：现货价取不到 → blocked（不伪造）。

对外：GoldModule（fetch_data/clean_data/store_data/output_data/request/_adapt/get_gold_price）
"""
from . import engine as _eng
from . import collect as _collect
import body.core.data_engine.core_engine as _ce


class GoldModule:
    """黄金情报模块统一骨架（5 类方法 + 特殊适配 + get_gold_price）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, spot_symbol="XAU", etf="sh518880"):
        """从数据源抓取黄金现货 + 国内黄金ETF。

        委托 collect.fetch_gold（新浪 hf_XAU 伦敦金现货优先，失败回退 gold-api →
        新浪 COMEX；含国内黄金ETF sh518880）。返回 {spot, etf}（现货/ETF 均可能 None）。
        收拢不重复：直接委托 collect.fetch_gold（现有逻辑不变）。
        """
        return _collect.fetch_gold(spot_symbol=spot_symbol, etf=etf)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw):
        """脏数据/格式/去重/归一。

        从 fetch_gold 输出 {spot, etf} 各条做 _adapt_gold_item 适配归一
        （price 转 float、字段去空格）；None 保留（与 fetch_gold 结构一致），
        由调用方按 fail-closed 处理（不伪造任何数值）。
        """
        return _eng._clean_gold(raw)

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned):
        """落库现货快照，返回入库数（0/1）。

        复用现有 gold_minute 表（ts, price），不新增表/列（DB schema 不变）；
        无现货价 → 0（fail-closed，不入库）。委托 engine.store_gold_snapshot。
        """
        return _eng.store_gold_snapshot(cleaned)

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/输出（WebUI/api_v1/mcp 调）。

        kind='series'    → gold_minute_series（本地自建分时序列，klt/limit 可调）；
        kind='gold_price'→ get_gold_price（现价 + 短均线 MA5/10 + 量能）；
        默认（无 kind）  → fetch_gold（现货 + ETF，现有行为不变）。
        spot_symbol/etf 可覆盖标的（默认 XAU / sh518880）。
        """
        kind = query.get("kind")
        if kind == "series":
            return _eng.gold_minute_series(klt=query.get("klt", 1),
                                           limit=query.get("limit", 1500))
        if kind == "gold_price":
            return self.get_gold_price(spot_symbol=query.get("spot_symbol", "XAU"),
                                       etf=query.get("etf", "sh518880"))
        return self.fetch_data(spot_symbol=query.get("spot_symbol", "XAU"),
                               etf=query.get("etf", "sh518880"))

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kwargs):
        """要任务/要数据：统一请求入口。

        委托 core_engine.creq.get（与现有 fetch_gold 同一请求层，保持抓取行为不变；
        用户确认不新建 _http_get，沿用现有请求限流/重试）。
        """
        return _ce.creq.get(url, **kwargs)

    # ---------- 特殊适配（gold 特有） ----------
    def _adapt(self, item):
        """单条现货/ETF 条目特殊适配：字段归一（price 转 float、字段去空格）。

        gold 特有（汇率换算/伦敦金由数据源完成，此处做字段级归一），
        插在②清洗（clean_data 逐条调 _adapt_gold_item）。
        """
        return _eng._adapt_gold_item(item)

    # ---------- 实时价 + 短均线 MA5/10 + 量能（fail-closed） ----------
    def get_gold_price(self, spot_symbol="XAU", etf="sh518880"):
        """黄金现价 + 短均线（MA5/10）+ 量能（子 Agent 工具职责约定）。

        基于现有 fetch_gold（spot/etf 实时价）+ market_data 黄金日线收盘计算短均线；
        量能：黄金现货无量能 → vol_ratio=None（fail-closed 不伪造）。
        现货价取不到 → blocked（fail-closed）；不改动 fetch_gold/MCP gold 行为。
        """
        d = self.fetch_data(spot_symbol=spot_symbol, etf=etf)
        spot = d.get("spot") or {}
        if not spot.get("price"):
            return {"status": "blocked",
                    "reason": "黄金现货价取不到（fail-closed，不伪造）"}
        ma5 = ma10 = None
        try:
            from body.core.crawler import market_data as md
            closes, _src = md.fetch_closes({"name": "黄金", "kind": "gold", "yf": "GC=F"})
            if closes:
                c = [float(x) for x in closes]
                if len(c) >= 5:
                    ma5 = round(sum(c[-5:]) / 5.0, 4)
                if len(c) >= 10:
                    ma10 = round(sum(c[-10:]) / 10.0, 4)
        except Exception:
            ma5 = ma10 = None  # 历史取不到 → 短均线 None（fail-closed 不伪造）
        return {"status": "ok",
                "spot": {**spot, "ma5": ma5, "ma10": ma10, "vol_ratio": None},
                "etf": d.get("etf"),
                "as_of": spot.get("as_of")}
