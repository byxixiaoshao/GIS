"""stock域 · 采集。

从 finance_macro/core_engine.py 迁入 fetch_stock。
采集辅助暂委托 core_engine（S1 共享层下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
import body.core.data_engine.core_engine as ce
import json, logging
globals().update({k: v for k, v in vars(ce).items() if not k.startswith("__")})

def _fetch_us_cn_quotes(codes):
    """抓取并解析美股/A股/ETF 实时报价（新浪 gb_ 前缀 + sh/sz 前缀）。

    网络异常记健康并重抛（fail-closed）；单行解析失败跳过不中断。
    """
    try:
        r = _net().get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + ",".join(codes),
                       headers=HDR, timeout=TIMEOUT, source_key="stock-sina")
        r.encoding = "gbk"
    except Exception as e:
        _record_health("stock-sina", False, e)
        raise
    out = []
    for line in r.text.strip().split("\n"):
        if '"' not in line:
            continue
        key = line.split("hq_str_")[-1].split("=")[0]
        p = line.split('"')[1].split(",")
        try:
            if key.startswith("gb_"):
                name, price, pct = p[0], float(p[1]), float(p[2])
            else:
                name, price = p[0], float(p[3])
                prev = float(p[2])
                pct = (price - prev) / prev * 100 if prev else 0.0
            out.append({"symbol": key.replace("gb_", "").upper(), "name": name,
                        "price": price, "change_pct": pct,
                        **_session_marker(key.replace("gb_", "").upper()),
                        "as_of": _sina_date_of(key, p)})
            if key.startswith("gb_"):
                _write_px_cache("px_us_" + key.replace("gb_", "").upper(),
                                {"price": price, "name": name})
            else:
                _write_px_cache("px_cn_" + key,
                                {"price": price, "prev": prev, "name": name})
        except (ValueError, IndexError):
            continue
    return out


def _fetch_hk_quotes(hk_codes):
    """抓取并解析港股实时报价（rt_hk 前缀，格式与美股/A股不同）。

    代码可裸 5 位（自动补 hk）；网络异常仅记日志+健康，不中断（返回空列表）。
    """
    try:
        rh = _net().get(_apiconfig().get("sina", "realtime_url", "https://hq.sinajs.cn/list=") + ",".join(hk_codes),
                        headers=HDR, timeout=TIMEOUT, source_key="stock-sina-hk")
        rh.encoding = "gbk"
        out = []
        for line in rh.text.strip().split("\n"):
            if '"' not in line:
                continue
            p = line.split('"')[1].split(",")
            try:
                # rt_hk: [0]=EN,[1]=中文名,[2]=昨收,[6]=最新,[8]=涨跌幅
                # T31：新浪港股 key 实为 hk00700 / hkHSI（也可能是 rt_hk 前缀），
                # 两种都剥掉后再加 .HK，否则指数会多出前缀
                _key = line.split("hq_str_")[-1].split("=")[0]
                _code = _key[2:] if _key.startswith("hk") else _key.replace("rt_hk", "", 1)
                _sym = _code + ".HK"
                out.append({"symbol": _sym,
                            "name": p[1] or p[0], "price": float(p[6]), "change_pct": float(p[8]),
                            **_session_marker(_sym),
                            "as_of": _sina_date_of(line.split("hq_str_")[-1].split("=")[0], p)})
                _write_px_cache("px_hk_hk" + _sym.split(".")[0].zfill(5),
                                {"price": float(p[6]), "prev": float(p[2]),
                                 "name": p[1] or p[0]})
            except (ValueError, IndexError):
                continue
        return out
    except Exception as e:
        log.warning("港股报价失败: %s", e)
        _record_health("stock-sina-hk", False, e)
        return []


def fetch_stock(us=None, cn=None, hk=None):
    """客观抓取股票/ETF 实时报价，返回 [{symbol,name,price,change_pct}]。

    us: 美股代码（gb_ 前缀）；cn: A股/ETF（sh/sz 前缀）；hk: 港股代码（T10，rt_hk 前缀，
    新浪返回 p[6]=最新价/p[8]=涨跌幅，与美股/A股格式不同，单独请求避免污染批量解析）。
    """
    us = us if us is not None else DEFAULT_QUERIES["stock"]["us"]
    cn = cn if cn is not None else DEFAULT_QUERIES["stock"]["cn"]
    hk = hk if hk is not None else DEFAULT_QUERIES["stock"]["hk"]
    codes = [f"gb_{s}" for s in us] + list(cn)
    out = _fetch_us_cn_quotes(codes)
    # T10 港股：rt_hkXXXXX 单独请求（格式不同）。代码可裸 5 位（自动补 hk）。
    if hk:
        hk_codes = [c if str(c).startswith("hk") else "hk" + str(c) for c in hk]
        out.extend(_fetch_hk_quotes(hk_codes))
    return out
