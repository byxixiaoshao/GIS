"""stock域 · 工具。

从 monitor/tools_api.py 迁入 get_global_markets。
tools_api 辅助暂委托（S1 下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
from body.core.data_engine import tools_api as ta
import json, logging
log = logging.getLogger("domains.stock")
globals().update({k: v for k, v in vars(ta).items() if not k.startswith("__")})

def get_global_markets():
    """全球核心指数 + 港股核心标的实时行情。返回极简 JSON 字符串。

    优先 yfinance 批量拉取；单个标的失败仅置 null，不影响其他。
    返回 {"indices":[...], "hk_stocks":[...]}，每项 {symbol,name,price,change_pct}。
    """
    all_syms = [i["symbol"] for items in _GLOBAL_INSTRUMENTS.values() for i in items]
    quotes = {}
    try:
        quotes = _yf_batch(all_syms)
    except Exception as e:
        log.warning("全球行情 yfinance 批量拉取失败: %s", e)
    out = {}
    for sec, items in _GLOBAL_INSTRUMENTS.items():
        lst = []
        for it in items:
            q = quotes.get(it["symbol"]) or {}
            price, prev = q.get("last"), q.get("prev")
            if price and prev:
                chg = round((price - prev) / prev * 100, 2)
                lst.append({"symbol": it["symbol"], "name": it["name"],
                            "price": round(price, 2), "change_pct": chg,
                            "source": "yfinance"})
            else:  # yfinance 缺失（限流/无数据）→ 新浪回退
                fn = _sina_hk if it.get("fmt") == "hk" else _sina_idx
                lst.append(fn(it["sina"], it["symbol"], it["name"]))
        out[sec] = lst
    return json.dumps(out, ensure_ascii=False)


# 全球流动性代理标的：(yfinance 代码, 中文名, 是否为美债收益率)
# 美债收益率 ^TNX/^TYX/^IRX 为 CBOE 报价（实际收益率×10），展示时 /10 还原为百分比。
_LIQ_TTL = 180
_liq_cache = {"ts": 0.0, "data": None}

_LIQUIDITY_INSTRUMENTS = [
    ("DX-Y.NYB", "美元指数 DXY", False),
    ("^TNX", "美债10年期收益率", True),
    ("^TYX", "美债30年期收益率", True),
    ("^IRX", "美债3月期收益率", True),
    ("BTC-USD", "比特币 BTC", False),
    ("GC=F", "COMEX黄金期货", False),
]


# 流动性标的的新浪回退映射：仅 DXY 与 COMEX 黄金期货在新浪有对应代码。
# 美债收益率(^TNX/^TYX/^IRX)与比特币(BTC-USD)新浪无对应，回退时诚实标 degraded，不伪造数值。
_LIQ_SINA_FALLBACK = {
    "DX-Y.NYB": {"sina": "DINIW", "last_i": 1, "prev_i": 7, "name_i": 9, "div": 1},
    "GC=F":     {"sina": "hf_GC", "last_i": 0, "prev_i": 7, "name_i": 13, "div": 1},
    # 新浪外盘 hf_BTC（比特币期货）字段结构同 hf_GC：现价0 / 昨收7 / 名称13
    "BTC-USD":  {"sina": "hf_BTC", "last_i": 0, "prev_i": 7, "name_i": 13, "div": 1},
}



