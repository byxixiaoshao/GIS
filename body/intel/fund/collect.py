"""fund域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_fund。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def fetch_fund(etf=None, offsite=None):
    """客观抓取基金（场内实时 + 场外净值），返回 {etf:[], offsite:[]}。

    场内 ETF 单次请求、逐行解析容错：一行失败只丢一只，不影响其余。
    裸 6 位代码自动补 sh/sz 前缀（5/6 开头→sh，1 开头→sz）。
    """
    etf = etf if etf is not None else DEFAULT_QUERIES["fund"]["etf"]
    offsite = offsite if offsite is not None else DEFAULT_QUERIES["fund"]["offsite"]
    res = {"etf": [], "offsite": []}

    def _sina_etf_code(code):
        c = str(code).strip().lower()
        if c[:2] in ("sh", "sz"):
            return c
        return ("sh" + c) if c[:1] in ("5", "6") else ("sz" + c)

    codes = [_sina_etf_code(c) for c in etf]
    try:
        r = creq.get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + ",".join(codes), headers=HDR,
                     impersonate="chrome", timeout=TIMEOUT)
        r.encoding = "gbk"
        _record_health("fund-etf-sina", True)
    except Exception as e:
        log.warning("fund etf 批量请求失败: %s", e)
        _record_health("fund-etf-sina", False, e)
        r = None
    for line in (r.text.strip().split("\n") if r else []):
        try:
            if '"' not in line:
                continue
            p = line.split('"')[1].split(",")
            if not p[0]:
                continue  # 代码无效时新浪返回空串
            price, prev = float(p[3]), float(p[2])
            res["etf"].append({"code": line.split("hq_str_")[-1].split("=")[0],
                               "name": p[0], "price": price,
                               "change_pct": (price - prev) / prev * 100 if prev else 0.0,
                               "volume": p[8]})
        except (ValueError, IndexError) as e:
            log.warning("fund etf 单行解析失败（跳过）: %s", e)
    for code in offsite:
        try:
            r = creq.get(str(_apiconfig().get("eastmoney", "nav_url", "https://api.fund.eastmoney.com/f10/lsjz")),
                         params={"fundCode": code, "pageIndex": 1, "pageSize": 1},
                         headers={"User-Agent": UA,
                                  "Referer": str(_apiconfig().get("eastmoney", "nav_referer", "https://fundf10.eastmoney.com/"))},
                         impersonate="chrome", timeout=TIMEOUT)
            d = r.json()["Data"]["LSJZList"][0]
            jz = d.get("JZZZL")
            res["offsite"].append({"code": code,
                                   "name": FUND_NAMES.get(code, code),
                                   "nav": float(d["DWJZ"]),
                                   "change_pct": float(jz) if jz not in (None, "") else None,
                                   "nav_date": d["FSRQ"]})
            _record_health("fund-lsjz", True)
        except Exception as e:
            log.warning("fund %s 失败: %s", code, e)
            _record_health("fund-lsjz", False, e)
    return res



