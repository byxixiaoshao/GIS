#!/usr/bin/env python3
"""标的详情全量抓取调度器（服务端启动后台运行，按需优先队列 + 增量）。

用户需求：服务端启动即开始抓取全市场标的日K（慢），做成「加载排前」队列——
正常按顺序抓，用户访问某只 → prioritize() 立刻提到队首，让用户更快看到。
抓完计入本地库；再次启动时增量（已有足够条数的跳过）。股票/基金等类型通用。

数据源（复用现有抓取，实测可用）：
  - A股：stock_engine.fetch_daily_cn（新浪 getKLineData，sh/sz/bj 前缀直接可用）
  - 美股：stock_engine.fetch_daily_us（新浪 US_MinKService）
  - 港股/全球指数：universe_engine.fetch_daily_global（腾讯日K）
每轮抓取后写 stock_daily + 更新 stock_latest 指标列（calc_indicators）。

运行方式：webapp 后台线程（_background_refresh_loop 之后）调 fetcher.loop()；
webapp /detail 访问未抓取标的时调 fetcher.prioritize(symbol)。
"""
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("detail_fetcher")

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _ROOT not in __import__("sys").path:
    __import__("sys").path.insert(0, _ROOT)
_MON = os.path.join(_ROOT, "body")
if _MON not in __import__("sys").path:
    __import__("sys").path.insert(0, _MON)

from body.core.data_engine import stock_engine as se  # noqa: E402
from body.core.data_engine import universe_engine as ue  # noqa: E402
from body.external.webui import server_config

STOCK_DB = ue.STOCK_DB
MIN_BARS = se.MIN_BARS  # 已有历史 K 线少于该数则重新拉取（增量判断）
# 每轮单只抓取的网络超时容忍（秒）；单只失败只记日志不阻塞队列
FETCH_TIMEOUT = 15
# 每只抓取间隔（秒）：控制新浪接口压力（5000+ 只，太密会被限流）
CALL_GAP = 0.15

# market → 抓取函数（返回 DataFrame 或 list[dict]，统一转 upsert_bars）
_FETCHERS = {
    "A股": ("cn", None),
    "美股": ("us", None),
}


class DetailFetcher:
    """后台全量抓取器：队列 + 按需优先 + 增量。"""

    def __init__(self, db_path=STOCK_DB):
        """初始化：db 路径 + 抓取队列/去重/性能统计。"""
        self.db_path = db_path
        self._stop = threading.Event()
        # 待抓队列：list[str] symbol（顺序即优先级）
        self._queue = []
        self._pending = set()   # 已在队列（去重）
        self._done = set()      # 已抓完（本次会话）
        self._lock = threading.Lock()
        # 性能统计（服务端性能监控用）
        self._stats = {
            "attempted": 0,     # 已尝试抓取数
            "ok": 0,            # 成功数
            "fail": 0,          # 失败数
            "bars": 0,          # 累计写入K线根数
            "total_s": 0.0,     # 累计抓取耗时（秒）
            "last_ok_s": 0.0,   # 最近一次成功抓取耗时（秒）
            "last_fail_s": 0.0, # 最近一次失败耗时（秒）
            "last_symbol": "", # 最近处理标的
            "last_time": "",   # 最近完成时间
            "started": "",     # 本次会话开始时间
            "window": [],       # 近N只耗时样本 [s, ...]
        }

    # ---------- 队列构建（增量） ----------

    def build_queue(self):
        """启动时构建待抓队列：stock_latest 里有、但 stock_daily 条数 < MIN_BARS 的。"""
        conn = se.get_conn(self.db_path)  # 带 busy_timeout，避免与守护写锁竞争
        try:
            targets = conn.execute(
                "SELECT symbol, market FROM stock_latest "
                "WHERE market IN ('A股','美股')").fetchall()
            # 一次 GROUP BY 拿所有已入库标的的条数（避免逐只开连接）
            have = {r[0]: r[1] for r in conn.execute(
                "SELECT symbol, COUNT(*) FROM stock_daily GROUP BY symbol").fetchall()}
        finally:
            conn.close()
        queue = []
        for sym, market in targets:
            if have.get(sym, 0) >= MIN_BARS:
                self._done.add(sym)
                continue
            queue.append(sym)
        with self._lock:
            self._queue = queue
            self._pending = set(queue)
            if not self._stats["started"]:
                self._stats["started"] = time.strftime("%Y-%m-%d %H:%M:%S")
        log.info("构建待抓队列：%d 只（增量，已有足够日K %d 只跳过）",
                 len(queue), len(self._done))
        return len(queue)

    def _has_enough_bars(self, symbol):
        """stock_daily 里该标的条数是否已达 MIN_BARS（增量判断）。"""
        conn = sqlite3.connect(self.db_path)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM stock_daily WHERE symbol=?", (symbol,)).fetchone()[0]
            return n >= MIN_BARS
        finally:
            conn.close()

    # ---------- 按需优先 ----------

    def prioritize(self, symbol):
        """用户访问某标的 → 立刻提到队首（若尚未抓完）。返回是否已排前。"""
        with self._lock:
            if symbol in self._done or symbol in self._pending:
                if symbol in self._pending:
                    # 已在队列：移到最前
                    if symbol in self._queue:
                        self._queue.remove(symbol)
                    self._queue.insert(0, symbol)
                log.info("优先加载 %s（已在队列/已完成，提到队首）", symbol)
                return True
            self._queue.insert(0, symbol)
            self._pending.add(symbol)
            log.info("优先加载 %s（加入队首）", symbol)
            return True

    # ---------- 抓取 ----------

    def _fetch_one(self, symbol, market):
        """抓单只日K，返回 DataFrame 或 None。"""
        if market == "A股":
            return se.fetch_daily_cn(symbol, datalen=se.CN_KEEP)
        if market == "美股":
            return se.fetch_daily_us(symbol)
        # 全球（港股/指数）：腾讯日K
        bars = ue.fetch_daily_global(symbol)
        if not bars:
            return None
        import pandas as pd
        return pd.DataFrame(bars)

    def _save(self, symbol, df):
        """写 stock_daily + 更新 stock_latest 指标列。"""
        if df is None or df.empty:
            return 0
        conn = se.get_conn(self.db_path)  # 带 busy_timeout，避免与守护写锁竞争
        try:
            n = se.upsert_bars(conn, symbol, df)
            closes = [r for r in df["close"].tolist() if r is not None]
            ind = se.calc_indicators(closes)
            conn.execute(
                "UPDATE stock_latest SET ma5=?,ma20=?,rsi=?,macd=?,macd_signal=?,"
                "macd_hist=?,ma_state=?,macd_state=?,signal=?,bars=?,updated_at=? "
                "WHERE symbol=?",
                (ind["ma5"], ind["ma20"], ind["rsi"], ind["macd"], ind["macd_signal"],
                 ind["macd_hist"], ind["ma_state"], ind["macd_state"], ind["signal"],
                 ind["bars"], time.strftime("%Y-%m-%d %H:%M:%S"), symbol))
            conn.commit()
            return n
        finally:
            conn.close()

    # ---------- 主循环 ----------

    def loop(self, interval=30):
        """后台循环：取队首抓取入库，直到队列空；空则 sleep 等新优先请求。"""
        while not self._stop.is_set():
            with self._lock:
                if not self._queue:
                    empty = True
                else:
                    empty = False
                    symbol = self._queue.pop(0)
            if empty:
                # 队列空：释放锁再等待（不在锁内 sleep，避免 status()/prioritize() 阻塞）
                if self._stop.wait(timeout=interval):
                    break
                continue
            # 查 market（从 stock_latest）
            market = self._market_of(symbol)
            t0 = time.time()
            try:
                df = self._fetch_one(symbol, market)
                n = self._save(symbol, df)
                with self._lock:
                    self._done.add(symbol)
                    self._pending.discard(symbol)
                    self._stats["attempted"] += 1
                    self._stats["ok"] += 1
                    self._stats["bars"] += n
                    self._stats["total_s"] += time.time() - t0
                    self._stats["last_ok_s"] = time.time() - t0
                    self._stats["last_symbol"] = symbol
                    self._stats["last_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    self._stats["window"].append(time.time() - t0)
                    if len(self._stats["window"]) > 50:
                        self._stats["window"] = self._stats["window"][-50:]
                if n:
                    log.info("详情已入库 %s(%s): %d 根", symbol, market, n)
            except Exception as e:
                with self._lock:
                    self._pending.discard(symbol)
                    self._stats["attempted"] += 1
                    self._stats["fail"] += 1
                    self._stats["last_fail_s"] = time.time() - t0
                    self._stats["last_symbol"] = symbol
                    self._stats["last_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
                log.warning("%s 详情抓取失败: %s", symbol, e)
            time.sleep(server_config.get("detail_fetcher.call_gap_sec", CALL_GAP))
        log.info("detail_fetcher 循环退出")

    def _market_of(self, symbol):
        conn = se.get_conn(self.db_path)
        try:
            r = conn.execute(
                "SELECT market FROM stock_latest WHERE symbol=?", (symbol,)).fetchone()
            return r[0] if r else "A股"
        finally:
            conn.close()

    def stop(self):
        self._stop.set()

    # ---------- 状态 ----------

    def status(self):
        """抓取状态 + 性能统计（服务端性能监控页用）。"""
        with self._lock:
            st = dict(self._stats)
            win = list(st["window"])
            total = len(self._queue) + len(self._done)
            st["queue"] = len(self._queue)
            st["pending"] = len(self._pending)
            st["done"] = len(self._done)
            st["total"] = total
            st["progress_pct"] = (len(self._done) / total * 100) if total else 0.0
            # 近50只平均耗时 → 抓取速度（只/秒、只/分钟）
            if win:
                avg = sum(win) / len(win)
                st["avg_s"] = avg
                st["rate_ps"] = 1.0 / avg if avg > 0 else 0.0
                st["rate_pm"] = 60.0 / avg if avg > 0 else 0.0
            else:
                st["avg_s"] = st["total_s"] / st["ok"] if st["ok"] else 0.0
                st["rate_ps"] = st["ok"] / st["total_s"] if st["total_s"] else 0.0
                st["rate_pm"] = st["rate_ps"] * 60.0
            st.pop("window", None)
            return st


# 模块级单例（webapp /detail 与后台线程共用）
fetcher = DetailFetcher()
