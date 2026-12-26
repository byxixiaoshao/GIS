#!/usr/bin/env python3
"""stock 域 · 统一情报模块骨架（5 类方法 + 特殊适配）。

StockModule 收拢 stock 域现有逻辑（monitor/stock_engine.py 实时行情 + 历史 + 落库 +
指标 + 快照；domains/stock/collect.py fetch_stock；domains/stock/tools.py
get_global_markets），形成每个情报模块统一的骨架（代码部照做，各模块一致）：
  ① fetch_data   输入（I端 收，对接现有 fetch_stock / fetch_realtime / fetch_daily_*）
  ② clean_data   清洗（美A港时段适配，逐条 _adapt，从 fetch 抽出时段标记逻辑）
  ③ store_data   存库（落库，对接现有 stock_engine.run_cycle，行为零改动）
  ④ output_data  输出（O端 给，对接现有 get_global_markets / get_snapshot / get_history）
  ⑤ request      请求（请求O端 要，统一请求风格，委托 stock_engine._get）
  _adapt        特殊适配（stock 特有：美A港时段 _session_marker + as_of 补全）

向后兼容：不改变现有 fetch_stock / get_global_markets / stock_engine.* 的语义与签名
（StockModule 只是收拢引用，不复制逻辑）；fail-closed：请求失败/数据不足
→ 由调用方按 blocked 处理（本骨架不伪造任何数值/标题）。

对外：StockModule（fetch_data/clean_data/store_data/output_data/request/_adapt）
"""
import os
import sys

# module.py 位于 monitor/domains/stock/；两级上目录即 monitor/（stock_engine 所在），
# 项目根下另有 finance_macro（core_engine 所在）。显式入 sys.path（幂等），
# 使本骨架可独立导入/测试，且不依赖运行时 CWD 恰好含这两目录。
_MON = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_MON)
for _p in (_MON, os.path.join(_ROOT, "finance_macro")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 收拢不重复：直接委托现有实现（不复制逻辑）。
from . import collect as _collect      # domains/stock/collect.py（fetch_stock）
from . import tools as _tools          # domains/stock/tools.py（get_global_markets）
from body.core.data_engine import stock_engine as _eng            # monitor/stock_engine.py（实时+历史+落库+指标+快照）
import body.core.data_engine.core_engine as ce               # finance_macro/core_engine.py（_session_marker 等）

# 历史 K 线默认根数：与引擎默认一致（fetch_daily_cn 缺省 CN_KEEP）。
_DEFAULT_HISTORY_BARS = 250


class StockModule:
    """股票/ETF 情报模块统一骨架（5 类方法 + 特殊适配）。"""

    # ---------- ① 输入（I端 收） ----------
    def fetch_data(self, us=None, cn=None, hk=None, codes=None,
                   history=False, symbol=None, kind="cn", datalen=None, **kw):
        """从数据源抓取股票/ETF 原始数据。

        history=False（默认）：实时行情。
          - codes 给定（如 ["gb_nvda","sh600519","hk00700"]）→ 委托 _eng.fetch_realtime(codes)
            （引擎实时，返回 {代码: {name,price,prev_close,change_pct,open,high,low,volume,ts}}）；
          - 否则 → 委托 _collect.fetch_stock(us,cn,hk)（对接 MCP/现有，返回
            [{symbol,name,price,change_pct,session,label,is_stale,market,market_label,as_of}]）。
        history=True：历史日K → 委托 _eng.fetch_daily_cn/us/hk(symbol)（按 kind 分派）。
        数据源全部不可用 → 由引擎返回空/抛异常（调用方 fail-closed 按 blocked 处理）。
        收拢不重复：直接委托现有 fetch_stock/fetch_realtime/fetch_daily_*（现有逻辑不变）。
        """
        if history:
            if kind == "us":
                return _eng.fetch_daily_us(symbol or "")
            if kind == "hk":
                return _eng.fetch_daily_hk(symbol or "")
            return _eng.fetch_daily_cn(symbol or "", datalen or _eng.CN_KEEP)
        if codes:
            return _eng.fetch_realtime(codes)
        return _collect.fetch_stock(us=us, cn=cn, hk=hk)

    # ---------- ② 清洗（处理） ----------
    def clean_data(self, raw):
        """脏数据/格式/时段归一。

        从 fetch 抽出：美A港时段适配（逐条 _adapt 补 session/label/is_stale/market 与
        as_of）。返回清洗后条目列表；无有效条目 → []（fail-closed，调用方按 blocked）。
        """
        out = []
        for it in (raw or []):
            try:
                a = self._adapt(it)
            except Exception:
                continue  # 单条适配失败丢弃，不中断（与现有解析一致）
            if a:
                out.append(a)
        return out

    # ---------- ③ 存库（落库） ----------
    def store_data(self, cleaned=None, symbol=None, kind="cn", db_path=None):
        """落库，返回最新快照行数（或写入根数）。

        默认委托 _eng.run_cycle(db_path)：完整一轮采集（实时行情 + 历史K线补仓 +
        指标计算 + 落库），行为零改动——stock 落库所需字段（prev_close/open/high/low/
        volume/指标）由引擎自取，fetch_stock 条目（仅 price/change_pct）不直接落
        stock_latest（缺指标所需字段，落库会伪造/污染）。cleaned/symbol/kind 保留为
        兼容参数（调用方自管数据时可另经 get_conn+upsert_bars/save_latest 薄委托）。
        收拢不重复：委托现有 stock_engine.run_cycle（现有逻辑不变）。
        """
        return _eng.run_cycle(db_path)

    # ---------- ④ 输出（O端 给） ----------
    def output_data(self, **query):
        """查询/最新/搜索（WebUI/api_v1/mcp 调）。

        query 含：
          history=True（symbol 必填）→ _eng.get_history(symbol, bars, db_path)
            返回近期日线收盘序列 [(date, close), ...]（时间升序）；
          snapshot=True → _eng.get_snapshot()（最新快照 dict 列表，WebUI /stocks 用）；
          默认（含 market=True）→ _tools.get_global_markets()（全球市场极简 JSON 字符串）。
        收拢不重复：委托现有 get_global_markets/get_snapshot/get_history（现有逻辑不变）。
        """
        if query.get("history"):
            return _eng.get_history(query.get("symbol", ""),
                                    query.get("bars", _DEFAULT_HISTORY_BARS),
                                    query.get("db_path", _eng.DB_PATH))
        if query.get("snapshot"):
            return _eng.get_snapshot()
        return _tools.get_global_markets()

    # ---------- ⑤ 请求（请求O端 要） ----------
    def request(self, url, **kw):
        """要任务/要数据：统一请求。委托 _eng._get（新浪/腾讯，带 Referer 防 403；
        非 200 抛 RuntimeError）。临时故障/数据不足由调用方 fail-closed 处理。
        收拢不重复：委托现有 stock_engine._get（现有逻辑不变）。
        """
        return _eng._get(url)

    # ---------- 特殊适配（stock 特有） ----------
    def _adapt(self, item):
        """单条行情条目特殊适配：美A港时段（_session_marker）+ as_of 补全。

        委托 core_engine（_session_marker/_sina_date_of，不复制）；已带时段标记的
        条目幂等（缺字段才补，不覆盖 fetch 已算出的值）。返回新 dict（不改调用方
        原条目）；as_of 无原始新浪字段可推时置 None（不伪造，fail-closed）。
        """
        it = dict(item or {})
        sym = it.get("symbol") or ""
        if not sym:
            return it
        # 时段/会话状态：缺才补（fetch 已带则不覆盖，幂等）
        if it.get("session") is None or it.get("market") is None:
            try:
                s = ce._session_marker(sym)
                for k, v in s.items():
                    it.setdefault(k, v)
            except Exception:
                pass  # market_clock 不可用 → 保持现状（不伪造）
        # as_of：缺才补（原始新浪字段不可得 → None，不伪造）
        if not it.get("as_of"):
            it["as_of"] = None
        return it
