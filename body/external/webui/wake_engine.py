#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监控条件判定与唤醒轮询脚本（AI 设定「监控条件 → 唤醒 AI Agent 一次」）。

条件任务流程：
1. AI 调 MCP `mcp_wake_condition(condition, instruction, ...)` 注册（trigger_type='condition'）；
2. 本模块 `wake_poll_script` 生成独立轮询脚本 `data/wake_<task_id>.py`；
3. AI 用内置 terminal 工具跑该脚本（notify=true）——脚本每 poll_interval 秒调 `evaluate_condition` 判定；
4. 条件满足 → print + exit 0 → AiCode 自动通知 AI 会话（= 唤醒一次）→ AI 执行 instruction → `mcp_trade_wake_fire`。

约束：MCP 服务端不能主动唤醒 AI（协议约束，服务端只能响应客户端调用），唤醒靠 AiCode 后台任务完成通知。
fail-closed：取不到监控数据 → available=False（satisfied=False），绝不误触发。
"""
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
# ROOT = workspace（body 包父目录）
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
# WAKE_CACHE_DIR = cache/wake（body 外独立 cache——wake 脚本不污染 body/data）
WAKE_CACHE_DIR = os.path.join(ROOT, "cache", "wake")
DATA_DIR = os.path.join(ROOT, "body", "data")  # 保留：trade.db 等库目录


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _cmp(actual, op, value):
    """比较 actual op value；任一不可比较 → None。"""
    if actual is None or value is None:
        return None
    try:
        a, v = float(actual), float(value)
    except (TypeError, ValueError):
        return None
    if op in (">", "gt"):
        return a > v
    if op in ("<", "lt"):
        return a < v
    if op in (">=", "gte", "ge"):
        return a >= v
    if op in ("<=", "lte", "le"):
        return a <= v
    if op in ("==", "eq"):
        return a == v
    if op in ("!=", "ne"):
        return a != v
    return None


def _metric_price(symbol):
    """取价格类监控指标当前真值（fail-closed：失败返回 (None, 原因)）。"""
    from body.core.data_engine import stock_engine as se
    r = se.fetch_realtime([symbol])
    row = r.get(symbol) if isinstance(r, dict) else None
    if row and row.get("price") is not None:
        _p = _num(row.get("price"))
        # fail-closed：price<=0（休市/无价/数据异常）→ 不可用，防 0.0 误触发
        if _p is None or _p <= 0:
            return None, "invalid_price:%s" % symbol
        # 成交量<=0（休市/无成交/异常）→ 不可用（fail-closed）
        _v = row.get("volume")
        if _v is not None:
            _vn = _num(_v)
            if _vn is not None and _vn <= 0:
                return None, "invalid_volume:%s" % symbol
        return _p, None
    # 回退：新浪直查（美股小写 gb_ / 港股）
    try:
        from body.core.data_engine.tools_api import _sina_us_quote, _sina_hk_quote
    except Exception:
        return None, "quote_not_found:%s" % symbol
    sym = str(symbol or "").strip().upper()
    if re.fullmatch(r"[A-Z0-9.\-]{1,12}", sym) and not sym.startswith(("SH", "SZ")):
        q = _sina_us_quote(sym)
        if q:
            return _num(q[0]), None
    elif sym.startswith("HK"):
        q = _sina_hk_quote(sym)
        if q:
            return _num(q[0]), None
    # 商品期货/现货（CL=F、GC=F、SI=F、crude_oil 等 → _COMMODITY_SINA 键；
    # bitcoin 除外，走 _sina_liquidity 实时）
    try:
        from body.core.data_engine.tools_api import _commodity_realtime_price, _COMMODITY_SINA
        for _k, _m in _COMMODITY_SINA.items():
            if _k in ("bitcoin", "gold"):
                continue
            if str(_m.get("symbol", "")).upper() == sym or _k == str(sym).lower():
                _cp = _commodity_realtime_price(_k)
                if _cp:
                    return _num(_cp), None
                break
    except Exception:
        pass
    # 加密/指数（BTC-USD / DX-Y.NYB → _sina_liquidity 的 last）
    try:
        from body.core.data_engine.tools_api import _sina_liquidity
        _q = _sina_liquidity(sym)
        if isinstance(_q, dict) and _q.get("last") is not None:
            return _num(_q["last"]), None
    except Exception:
        pass
    return None, "quote_not_found:%s" % symbol


def _metric_actual(metric, symbol=None, account_mode=None):
    """取监控指标当前真值（fail-closed：失败返回 (None, 原因)）。"""
    if metric in ("price", "symbol_price"):
        return _metric_price(symbol)
    if metric in ("gold_spot", "xau"):
        from body.core.crawler.market_data import _sina_gold_spot
        p = _sina_gold_spot()
        return _num(p), None
    if metric == "vix":
        from body.core.data_engine.tools_api import get_volatility
        d = json.loads(get_volatility())
        return _num(d.get("vix")), None
    if metric == "fedwatch_hike":
        from body.core.data_engine.tools_api import get_cme_fedwatch_consensus
        d = get_cme_fedwatch_consensus()
        if not isinstance(d, dict):
            return None, "no_data"
        return _num(d.get("price_in_pct")), None
    if metric == "equity":
        from body.strategy.sim_trade import trade_engine as te
        acc = te.get_active_account(account_mode or "high_pressure")
        if not acc:
            return None, "no_active_account:%s" % account_mode
        eq = te.compute_equity(acc["id"])
        if not eq or not eq.get("price_ok"):
            return None, "equity_unavailable"
        return _num(eq.get("equity")), None
    return None, "unknown_metric:%s" % metric


def evaluate_condition(condition):
    """判定监控条件是否满足。condition 为 dict 或 JSON 字符串。

    数值比较：{"metric":"price","symbol":"NVDA","op":">","value":150}
             {"metric":"gold_spot","op":">","value":3800}
             {"metric":"vix","op":">","value":25}
             {"metric":"fedwatch_hike","op":">","value":90}
             {"metric":"equity","account_mode":"high_pressure","op":"<","value":90000}
    等值判定：{"metric":"liquidity_state","equals":"紧缩"}
    返回 {"satisfied": bool, "available": bool, "actual": ..., "metric": ..., "detail": ...}
    取不到数据 → available=False、satisfied=False（不误触发）。
    """
    if isinstance(condition, str):
        try:
            condition = json.loads(condition)
        except Exception as e:
            return {"satisfied": False, "available": False, "metric": None,
                    "detail": "invalid_json:%s" % e}
    if not isinstance(condition, dict):
        return {"satisfied": False, "available": False, "metric": None,
                "detail": "condition 需为 dict/JSON"}

    metric = condition.get("metric")
    # 等值类（字符串状态）判定：liquidity_state / risk_appetite / market_phase
    if metric in ("liquidity_state", "risk_appetite", "market_phase"):
        try:
            from body.core.crawler.relationship import relationship_matrix
            m = relationship_matrix(hours=condition.get("hours", 24))
        except Exception as e:
            return {"satisfied": False, "available": False, "metric": metric,
                    "detail": "fetch_fail:%s" % e}
        if not isinstance(m, dict):
            return {"satisfied": False, "available": False, "metric": metric, "detail": "no_data"}
        actual = m.get("liquidity_state") if metric == "liquidity_state" else m.get(metric)
        if actual is None:
            return {"satisfied": False, "available": False, "metric": metric, "detail": "no_value"}
        want = condition.get("equals")
        return {"satisfied": (str(actual) == str(want)), "available": True,
                "metric": metric, "actual": actual, "detail": "equals %s" % want}

    # 数值比较类
    op = condition.get("op")
    value = _num(condition.get("value"))
    actual, err = _metric_actual(metric, symbol=condition.get("symbol"),
                                 account_mode=condition.get("account_mode"))
    if actual is None:
        return {"satisfied": False, "available": False, "metric": metric,
                "detail": err or "no_data"}
    sat = _cmp(actual, op, value)
    return {"satisfied": bool(sat), "available": True, "metric": metric,
            "actual": actual, "detail": "cmp %s %s" % (op, value)}


def wake_poll_script(task_id, condition, poll_interval=60, timeout_sec=0,
                     timeout_action="silent", data_dir=None):
    """生成条件轮询脚本 `data/wake_<task_id>.py`；返回脚本路径。

    脚本每 poll_interval 秒调 evaluate_condition：
      条件满足 → print WAKED + exit 1（**触发**，fire）；
      timeout_sec>0 且超时 → print TIMEOUT + exit 0（不触发，默认 silent）或 exit 1（notify）。
    AI 用 terminal notify=true 跑此脚本，按输出文本（WAKED / TIMEOUT）与退出码判断是否 fire。
    timeout_action="silent"（默认）：超时不唤醒，避免空转一轮；"notify"：超时也 exit 1 唤醒。
    """
    data_dir = data_dir or WAKE_CACHE_DIR
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, "wake_%d.py" % task_id)
    cond_json = json.dumps(condition, ensure_ascii=False) if isinstance(condition, (dict, list)) else str(condition)
    exit_timeout = "1" if str(timeout_action) == "notify" else "0"
    script = (
        "import json, os, sys, time\n"
        "sys.path.insert(0, %r)\n"  # ROOT（body 包父目录，import body.* 必需）
        "sys.path.insert(0, %r)\n"  # HERE（wake_engine.py 所在）
        "import wake_engine as we\n"
        "cond = json.loads(%r)\n"
        "interval = max(1, int(%r))\n"
        "timeout = float(%r)\n"
        "exit_timeout = int(%r)\n"
        "start = time.time()\n"
        "while True:\n"
        "    try:\n"
        "        r = we.evaluate_condition(cond)\n"
        "    except Exception as e:\n"
        "        print('POLL_ERR', e)\n"
        "        time.sleep(interval)\n"
        "        continue\n"
        "    if r.get('available') and r.get('satisfied'):\n"
        "        print('WAKED metric=' + str(r.get('metric')) + ' actual=' + str(r.get('actual')))\n"
        "        sys.exit(1)\n"
        "    if timeout > 0 and (time.time() - start) >= timeout:\n"
        "        print('TIMEOUT no trigger in ' + str(timeout) + 's')\n"
        "        sys.exit(exit_timeout)\n"
        "    time.sleep(interval)\n"
    ) % (ROOT, HERE, cond_json, int(poll_interval), float(timeout_sec), exit_timeout)
    with open(path, "w", encoding="utf-8") as f:
        f.write(script)
    return path
