import datetime
import json
import re
import time
import logging
from body.external.webui import source_health
import akshare as ak
from body.utils import apiconfig
import hashlib
import pandas as pd
from curl_cffi import requests as creq
from .db import _upsert_series, UA, HTTP_TIMEOUT, log


def _pkg():
    from body.core.data_engine import macro_data as _m
    return _m

def ingest_bond_yields(tail=400):
    """中美国债收益率 2/5/10/30Y（东财聚合源，9400+ 行历史）。
    同时充当 yfinance 美债限流时的回退真值。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    df = _pkg().ak.bond_zh_us_yield_em()
    col_map = {}
    tenor_l = {"2年": "2Y", "5年": "5Y", "10年": "10Y", "30年": "30Y"}
    for tenor, letter in tenor_l.items():
        col_map["中国国债收益率%s" % tenor] = (
            "CN_YLD_%s" % letter, "中国国债收益率(%s)" % letter, "%")
        col_map["美国国债收益率%s" % tenor] = (
            "US_YLD_%s" % letter, "美国国债收益率(%s)" % letter, "%")
    conn = _pkg().get_conn()
    try:
        pts = []
        for _, r in df.tail(tail).iterrows():
            d = r.get("日期")
            d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
            if not d:
                continue
            for col, (sid, name, unit) in col_map.items():
                v = r.get(col)
                if v is not None and v == v:
                    pts.append((sid, d, float(v), name, unit))
        n = _upsert_series(conn, pts, "AK:bond_zh_us_yield_em")
        source_health.record("AK:bond_zh_us_yield_em", True)
        return n
    except Exception as e:
        source_health.record("AK:bond_zh_us_yield_em", False, str(e))
        raise


def ingest_fund_flows():
    """A 股资金流：北向/南向成交净买额（当日快照）+ 两融余额/买入额历史 150 天。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = _pkg().get_conn()
    try:
        df = _pkg().ak.stock_hsgt_fund_flow_summary_em()
        pts = []
        if len(df):
            d0 = df.iloc[0].get("交易日")
            d = d0.isoformat() if hasattr(d0, "isoformat") else str(d0 or "")
            for direction, sid, name in (
                    ("北向", "NORTHBOUND_NETBUY", "北向成交净买额"),
                    ("南向", "SOUTHBOUND_NETBUY", "南向成交净买额")):
                vals = [r.get("成交净买额") for _, r in df.iterrows()
                        if r.get("资金方向") == direction
                        and r.get("成交净买额") is not None
                        and r.get("成交净买额") == r.get("成交净买额")]
                if d and vals:
                    pts.append((sid, d, round(sum(vals), 2), name, "亿元"))
        out["hsgt"] = _upsert_series(conn, pts, "AK:hsgt_summary")
        source_health.record("AK:hsgt_summary", True)
    except Exception as e:
        out["hsgt_error"] = str(e)
        source_health.record("AK:hsgt_summary", False, str(e))

    try:
        df = _pkg().ak.stock_margin_account_info()  # ~3444 行全历史，只取尾部
        pts = []
        for _, r in df.tail(150).iterrows():
            d = r.get("日期")
            d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
            if not d:
                continue
            for col, (sid, name) in {
                    "融资余额": ("MARGIN_BALANCE", "两融余额"),
                    "融资买入额": ("MARGIN_BUY", "融资买入额")}.items():
                v = r.get(col)
                if v is not None and v == v:
                    pts.append((sid, d, round(float(v), 2), name, "亿元"))
        out["margin"] = _upsert_series(conn, pts, "AK:margin_account_info")
        source_health.record("AK:margin_account_info", True)
    except Exception as e:
        out["margin_error"] = str(e)
        source_health.record("AK:margin_account_info", False, str(e))
    return out


# 乐咕乐股指数市盈率（akshare.stock_index_pe_lg 的等价实现）。
# 原实现用 py_mini_racer 跑 JS 算 token=md5(日期)，本容器为 musl libc(aarch64)，
# 加载不了 glibc 编译的 libmini_racer.so（backtrace symbol not found），
# 改为纯 Python：token 即日期 md5 小写，curl_cffi 直连接口，返回结构一致。
_SYMBOL_PE = {
    "上证50": "000016.SH", "沪深300": "000300.SH", "上证380": "000009.SH",
    "创业板50": "399673.SZ", "中证500": "000905.SH", "上证180": "000010.SH",
    "深证红利": "399324.SZ", "深证100": "399330.SZ", "中证1000": "000852.SH",
    "上证红利": "000015.SH", "中证100": "000903.SH", "中证800": "000906.SH",
}
_PE_COLS = ["日期", "指数", "等权静态市盈率", "静态市盈率", "静态市盈率中位数",
            "等权滚动市盈率", "滚动市盈率", "滚动市盈率中位数"]


def _stock_index_pe_lg(symbol="沪深300"):
    """抓乐咕乐股指数市盈率历史。token=md5(日期)（对应原 JS hex 的小写）。
    服务端偶发 504/超时，长退避重试（最多 3 轮：10/20s）。"""
    page = str(apiconfig.get("macro", "legulegu_sz50_url", "https://legulegu.com/stockdata/sz50-ttm-lyr"))
    api = str(apiconfig.get("macro", "legulegu_index_url", "https://legulegu.com/api/stockdata/index-basic-pe"))
    code = _SYMBOL_PE[symbol]
    token = hashlib.md5(datetime.date.today().isoformat().encode()).hexdigest()
    s = creq.Session()
    s.headers.update({"User-Agent": UA, "Referer": str(apiconfig.get("macro", "legulegu_url", "https://legulegu.com/"))})
    last = None
    for attempt in range(3):
        try:
            s.get(page, timeout=20)  # 取 cookie/csrf
            r = s.get(api, params={"token": token, "indexCode": code}, timeout=20)
            data = r.json().get("data", [])
            if data:
                df = pd.DataFrame(data)
                df["日期"] = (pd.to_datetime(df["date"], utc=True)
                              .dt.tz_convert("Asia/Shanghai").dt.date)
                df = df.rename(columns={
                    "close": "指数", "lyrPe": "等权静态市盈率", "addLyrPe": "静态市盈率",
                    "middleLyrPe": "静态市盈率中位数", "ttmPe": "等权滚动市盈率",
                    "addTtmPe": "滚动市盈率", "middleTtmPe": "滚动市盈率中位数"})
                return df[_PE_COLS]
            raise RuntimeError("legulegu 接口无数据")
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep((10, 20)[attempt])
    raise RuntimeError("legulegu PE 不可达（重试后仍失败）: %s" % last)


def ingest_valuation(tail=120):
    """指数估值：沪深300/中证500/创业板指 静态+滚动PE（乐咕历史），并计算
    最新静态/滚动 PE 处于全历史分位（%）。"""
    out = {}
    conn = _pkg().get_conn()
    for symbol, sid in (("沪深300", "HS300"), ("中证500", "ZZ500"),
                        ("创业板50", "GEM50")):
        try:
            df = _stock_index_pe_lg(symbol)
            static_all = [v for v in df.get("静态市盈率", []).tolist()
                          if v is not None and v == v]
            ttm_all = [v for v in df.get("滚动市盈率", []).tolist()
                       if v is not None and v == v]
            pts = []
            for _, r in df.tail(tail).iterrows():
                d = r.get("日期")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                if not d:
                    continue
                for col, name in (("静态市盈率", "静态PE"), ("滚动市盈率", "滚动PE")):
                    v = r.get(col)
                    if v is not None and v == v:
                        pts.append(("PE_%s" % sid if col == "静态市盈率"
                                    else "PE_%s_TTM" % sid,
                                    d, float(v),
                                    "%s%s" % (symbol, name), "倍"))
            # 分位：最新值在全历史中的排序位置（0-100%），当日写一行
            for col, all_vals, sid_p, name_p in (
                    ("静态市盈率", static_all, "PE_%s_PCT" % sid, "%s静态PE分位" % symbol),
                    ("滚动市盈率", ttm_all, "PE_%s_TTM_PCT" % sid, "%s滚动PE分位" % symbol)):
                latest = df.get(col, []).iloc[-1] if len(df) else None
                if latest is None or latest != latest or len(all_vals) < 30:
                    continue
                d = df["日期"].iloc[-1]
                d = d.isoformat() if hasattr(d, "isoformat") else str(d)
                pct = round(sum(1 for v in all_vals if v <= latest) / len(all_vals) * 100, 1)
                pts.append((sid_p, d, pct, name_p, "%"))
            out[sid] = _upsert_series(conn, pts, "AK:stock_index_pe_lg")
            source_health.record("AK:stock_index_pe_lg", True)
        except Exception as e:
            out[sid] = "error: %s" % e
            source_health.record("AK:stock_index_pe_lg", False, str(e))
    return out


# 国际失业率（akshare，实测可达）：ak函数名 -> (sid, 中文名, 源名)。现值列日期升/降序不定，按日期归一。
def ingest_metals(days=90):
    """贵金属：内盘沪金/沪银主力合约收盘（hf_AU 对新浪为空，必须走
    futures_main_sina）+ 伦敦金现/伦敦银现 hf_XAU/hf_XAG 快照
    + SPDR 黄金 ETF 持仓（投资需求高频代理）+ 上海金基准价（上金所权威定价）。

    注意口径：新浪 hf_GC/hf_SI 是纽约（COMEX）期货，hf_XAU/hf_XAG 才是伦敦现货，
    早前把前者当现货入库是错的，已改为后者并换用新序列 id（旧错数据不再展示）。"""
    if ak is None:
        return {"error": "akshare 未安装"}
    out = {}
    conn = _pkg().get_conn()
    end = datetime.date.today().strftime("%Y%m%d")
    start = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
    def _ingest_futures_main():
        """沪金/沪银主力合约收盘入库（futures_main_sina）。"""
        for symbol, sid, name, unit in (
                ("AU0", "AU_CNY_G", "沪金主力收盘", "元/克"),
                ("AG0", "AG_CNY_KG", "沪银主力收盘", "元/千克")):
            try:
                df = _pkg().ak.futures_main_sina(symbol=symbol, start_date=start, end_date=end)
                pts = []
                for _, r in df.tail(60).iterrows():
                    d = r.get("日期")
                    d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                    v = r.get("收盘价")
                    if d and v is not None and v == v:
                        pts.append((sid, d, float(v), name, unit))
                out[symbol] = _upsert_series(conn, pts, "AK:futures_main_sina")
                source_health.record("AK:futures_main_sina", True)
            except Exception as e:
                out[symbol] = "error: %s" % e
                source_health.record("AK:futures_main_sina", False, str(e))

    def _ingest_london_spot():
        """伦敦金/银现：新浪 hf_ 快照（"最新,,买,卖,高,低,时间,昨结算,..."）。"""
        try:
            r = creq.get(str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list=")) + "hf_XAG,hf_XAU",
                         headers={"User-Agent": UA,
                                  "Referer": str(apiconfig.get("sina", "referer", "https://finance.sina.com.cn/"))},
                         impersonate="chrome", timeout=HTTP_TIMEOUT)
            today = datetime.date.today().isoformat()
            pts = []
            for line in r.text.splitlines():
                m = re.search(r'hq_str_(hf_\w+)="([^"]*)"', line)
                if not m:
                    continue
                f = m.group(2).split(",")
                if len(f) < 8 or not f[0]:
                    continue
                v = float(f[0])
                sid, name, unit = (
                    ("XAG_SPOT_USD", "伦敦银现", "美元/盎司") if m.group(1) == "hf_XAG"
                    else ("XAU_SPOT_USD", "伦敦金现", "美元/盎司"))
                pts.append((sid, today, v, name, unit))
            out["spot"] = _upsert_series(conn, pts, "SINA:hf_spot")
            source_health.record("SINA:hf_spot", True)
        except Exception as e:
            out["spot_error"] = str(e)
            source_health.record("SINA:hf_spot", False, str(e))

    def _ingest_spdr():
        """SPDR 黄金 ETF 持仓（jin10 全量日频，2004 年起；只入库近期）。"""
        try:
            df = _pkg().ak.fund_gold_etf_holding_js()
            pts = []
            for _, r in df.tail(120).iterrows():
                d = r.get("日期")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                v = r.get("总库存")
                if d and v is not None and v == v:
                    pts.append(("GLD_HOLDING_T", d, float(v), "SPDR黄金ETF持仓", "吨"))
            out["gld"] = _upsert_series(conn, pts, "AK:fund_gold_etf_holding_js")
            source_health.record("AK:fund_gold_etf_holding_js", True)
        except Exception as e:
            out["gld_error"] = str(e)
            source_health.record("AK:fund_gold_etf_holding_js", False, str(e))

    def _ingest_sge_benchmark():
        """上海金基准价（上金所，2016 年起；取晚盘价为主定价口径）。"""
        try:
            df = _pkg().ak.spot_golden_benchmark_sge()
            pts = []
            for _, r in df.tail(120).iterrows():
                d = r.get("交易时间")
                d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")
                v = r.get("晚盘价")
                if d and v is not None and v == v:
                    pts.append(("SGE_AU_BENCH", d, float(v), "上海金基准价", "元/克"))
            out["sge"] = _upsert_series(conn, pts, "AK:spot_golden_benchmark_sge")
            source_health.record("AK:spot_golden_benchmark_sge", True)
        except Exception as e:
            out["sge_error"] = str(e)
            source_health.record("AK:spot_golden_benchmark_sge", False, str(e))

    _ingest_futures_main()
    _ingest_london_spot()
    _ingest_spdr()
    _ingest_sge_benchmark()
    return out


# ---------- 组合入口 ----------
