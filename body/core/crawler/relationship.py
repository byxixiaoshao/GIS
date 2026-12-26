"""关系型复合监控：跨资产传导规则（确定性，非 LLM）+ 关系矩阵聚合。

这是「关系与传导」面板的确定性数据层：规则 A/B/C 的判定与流动性状态标注
都是纯 typed code（不进 LLM），供 CrossAssetAgent、WebUI /api/relationship_matrix
与 MCP relationship_matrix 工具复用，保证单一来源、不会因多处实现而漂移。
"""
import json
import logging
import threading
import time

from body.utils import apiconfig
from body.external.webui import server_config

log = logging.getLogger(__name__)

# 规则 C「美元指数暴涨」日内阈值（%）
DXY_SURGE_PCT = 0.3
# 规则 B「冲突新闻剧增」阈值（近 24h 战争/资源类计数）
CONFLICT_EVENT_MIN = 3


def _find(items, sym):
    for it in items or []:
        if it.get("symbol") == sym:
            return it
    return {}


def _chg(it):
    v = it.get("change_pct")
    return v if isinstance(v, (int, float)) else None


def eval_cross_asset_rules(liq=None, vol=None, ev=None, mk=None):
    """规则 A/B/C 确定性判定（typed code，非 LLM）。输入为已解析 dict。

    - 规则 A（流动性收紧）：DXY↑ 且 美债10Y↑ → 风险资产承压、黄金受实际利率压制。
    - 规则 B（事件/避险）：VIX↑ 或 冲突新闻剧增 → 资金从股市抽离涌入黄金。
    - 规则 C（背离警告）：DXY 暴涨 + 黄金↑ + 美股↑ → 极度异常，触发红色警告。
    方向缺失时对应规则不触发（fail-closed，不估算）。
    """
    liq = liq or {}
    vol = vol or {}
    ev = ev or {}
    mk = mk or {}
    items = liq.get("items") or []
    idx = mk.get("indices") or []
    dxy_chg = _chg(_find(items, "DX-Y.NYB"))
    tnx_chg = _chg(_find(items, "^TNX"))
    gold_chg = _chg(_find(items, "GC=F"))
    spx_chg = _chg(_find(idx, "^GSPC"))
    vix_chg = vol.get("vix_change_pct")
    vix = vol.get("vix")
    tags = ev.get("tag_counts") or {}
    conflict = (tags.get("战争") or 0) + (tags.get("资源") or 0)
    rule_a = (dxy_chg is not None and dxy_chg > 0
              and tnx_chg is not None and tnx_chg > 0)
    rule_b = (vix_chg is not None and vix_chg > 0) or conflict >= CONFLICT_EVENT_MIN
    rule_c = (dxy_chg is not None and dxy_chg >= DXY_SURGE_PCT
              and gold_chg is not None and gold_chg > 0
              and spx_chg is not None and spx_chg > 0)
    return {"rule_a": rule_a, "rule_b": rule_b, "rule_c": rule_c,
            "red_warning": rule_c,
            "dxy_chg": dxy_chg, "tnx_chg": tnx_chg,
            "gold_chg": gold_chg, "spx_chg": spx_chg,
            "vix": vix, "vix_chg": vix_chg, "conflict_events": conflict}


def liquidity_state(liq):
    """流动性状态标注（确定性）：宽松 / 紧缩 / 混沌。

    依据美元指数与美债10Y收益率当日方向；方向缺失或互相矛盾时返回「混沌」。
    """
    liq = liq or {}
    items = liq.get("items") or []
    dxy_chg = _chg(_find(items, "DX-Y.NYB"))
    tnx_chg = _chg(_find(items, "^TNX"))
    if dxy_chg is None and tnx_chg is None:
        return "混沌"
    tight = (dxy_chg is not None and dxy_chg > 0) or \
            (tnx_chg is not None and tnx_chg > 0)
    loose = (dxy_chg is not None and dxy_chg < 0) or \
            (tnx_chg is not None and tnx_chg < 0)
    if tight and not loose:
        return "紧缩"
    if loose and not tight:
        return "宽松"
    return "混沌"


def _node(id_, label, kind, direction=None, value=None, unit=""):
    return {"id": id_, "label": label, "kind": kind,
            "direction": direction, "value": value, "unit": unit}


def _edge(src, dst, label, kind="normal", weight=1):
    return {"source": src, "target": dst, "label": label,
            "kind": kind, "weight": weight}


def build_graph(rules, state, liq=None, mk=None, watched_quotes=None):
    """构建传导链网络图（节点 + 边），供前端 Mermaid/网络图渲染。

    kind: liquidity/risk/safe/event/stock/fund/gold；direction: up/down/flat/None。
    watched_quotes: MCP 监控标的实时方向（_watched_quotes 输出），作为展示节点。
    """
    liq = liq or {}
    mk = mk or {}
    items = liq.get("items") or []
    idx = mk.get("indices") or []

    def _dir(chg):
        if chg is None:
            return None
        if chg > 0:
            return "up"
        if chg < 0:
            return "down"
        return "flat"

    dxy = _find(items, "DX-Y.NYB")
    tnx = _find(items, "^TNX")
    gold = _find(items, "GC=F")
    spx = _find(idx, "^GSPC")
    dxy_chg = _chg(dxy)
    tnx_chg = _chg(tnx)
    gold_chg = _chg(gold)
    spx_chg = _chg(spx)
    nodes = [
        _node("dxy", "美元指数 DXY", "liquidity", _dir(dxy_chg), dxy_chg, "%"),
        _node("tnx", "美债10Y收益率", "liquidity", _dir(tnx_chg), tnx_chg, "%"),
        _node("gold", "黄金（避险）", "safe", _dir(gold_chg), gold_chg, "%"),
        _node("spx", "美股（标普500）", "risk", _dir(spx_chg), spx_chg, "%"),
        _node("state", "流动性状态：%s" % state, "liquidity"),
        _node("rule_c", "规则C 背离警告", "event" if rules.get("rule_c") else "none"),
    ]
    # MCP 监控标的（个股/基金/黄金）作为展示节点加入传导链图
    for w in watched_quotes or []:
        nodes.append(_node("w:" + w["symbol"], w["name"], w["kind"],
                           w.get("direction"), w.get("change_pct"), "%"))
    edges = []
    # 流动性 → 状态（同向）
    edges.append(_edge("dxy", "state", "美元↑→紧缩" if dxy_chg and dxy_chg > 0
                       else "美元↓→宽松", "normal"))
    edges.append(_edge("tnx", "state", "美债↑→紧缩" if tnx_chg and tnx_chg > 0
                       else "美债↓→宽松", "normal"))
    # 流动性 → 风险资产（规则 A：收紧→压制）
    if rules.get("rule_a"):
        edges.append(_edge("state", "spx", "收紧压制风险资产", "stress", 2))
        edges.append(_edge("state", "gold", "实际利率压制黄金", "stress", 2))
    # 事件 → 避险（规则 B：避险升温）
    if rules.get("rule_b"):
        edges.append(_edge("spx", "gold", "避险资金涌入", "safe", 2))
    # 规则 C：背离警告（红）
    if rules.get("rule_c"):
        edges.append(_edge("dxy", "gold", "同涨异常", "danger", 3))
        edges.append(_edge("dxy", "spx", "同涨异常", "danger", 3))
        edges.append(_edge("gold", "rule_c", "红色警告", "danger", 3))
        edges.append(_edge("spx", "rule_c", "红色警告", "danger", 3))
    return {"nodes": nodes, "edges": edges}


def _ensure_watchlist(conn):
    """保证 watchlist 表存在（动态监控标的持久化，独立于代码常量）。"""
    conn.execute("CREATE TABLE IF NOT EXISTS watchlist("
                 "symbol TEXT PRIMARY KEY, kind TEXT, name TEXT, added_at TEXT)")
    conn.commit()


def get_watchlist():
    """读用户动态监控标的（watchlist 表，按加入时间序）。"""
    from body.core.data_engine import tools_api
    conn = tools_api.get_conn("shared")
    try:
        _ensure_watchlist(conn)
        rows = conn.execute("SELECT symbol, kind, name, added_at FROM watchlist "
                            "ORDER BY added_at").fetchall()
        return [{"symbol": r["symbol"], "kind": r["kind"] or "stock",
                 "name": r["name"] or r["symbol"]} for r in rows]
    finally:
        conn.close()


def add_watch(symbol, kind=None, name=None):
    """加入监控（watchlist）。kind/name 未传时用 search_asset 解析；返回 {ok,...}。"""
    from body.core.data_engine import tools_api
    sym = str(symbol or "").strip()
    if not sym:
        return {"ok": False, "error": "标的为空"}
    if kind is None or name is None:
        try:
            hit = tools_api.search_asset(sym)
        except Exception:
            hit = {"found": False}
        if hit.get("found"):
            a = hit.get("asset") or {}
            kind = hit.get("type") or kind or "stock"
            name = a.get("name") or name or sym
        else:
            kind = kind or "stock"
            name = name or sym
    conn = tools_api.get_conn("shared")
    try:
        _ensure_watchlist(conn)
        conn.execute("INSERT INTO watchlist(symbol, kind, name, added_at) "
                     "VALUES(?,?,?,datetime('now','localtime')) "
                     "ON CONFLICT(symbol) DO UPDATE SET kind=excluded.kind, "
                     "name=excluded.name", (sym, kind, name))
        conn.commit()
        _invalidate_matrix()
        return {"ok": True, "symbol": sym, "kind": kind, "name": name}
    finally:
        conn.close()


def remove_watch(symbol):
    """移除监控（watchlist）。"""
    from body.core.data_engine import tools_api
    sym = str(symbol or "").strip()
    conn = tools_api.get_conn("shared")
    try:
        _ensure_watchlist(conn)
        conn.execute("DELETE FROM watchlist WHERE symbol=?", (sym,))
        conn.commit()
        _invalidate_matrix()
        return {"ok": True, "symbol": sym}
    finally:
        conn.close()


def _default_watched():
    """监控标的 = 用户动态 watchlist（优先）+ MCP 默认监控组合（DEFAULT_QUERIES，去重）。

    watchlist 表读不到时回落默认组合；两者都空则空列表（关系矩阵不因此失败）。
    """
    out, seen = [], set()

    def _add(sym, kind, name=None, dynamic=False):
        if sym:
            key = sym.lower()
            if key in seen:
                return
            seen.add(key)
            out.append({"symbol": sym, "kind": kind, "name": name,
                        "dynamic": dynamic})

    # 1) 用户动态监控（watchlist）优先
    try:
        for w in get_watchlist():
            _add(w["symbol"], w.get("kind") or "stock", w.get("name"), True)
    except Exception:
        pass
    # 2) MCP 默认监控组合（DEFAULT_QUERIES）兜底补全
    try:
        import importlib.util as _ilu
        import os
        _p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                          "finance_macro", "core_engine.py")
        if os.path.exists(_p):
            _spec = _ilu.spec_from_file_location("_ce_queries", _p)
            _mod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            dq = _mod.DEFAULT_QUERIES
            st = dq.get("stock") or {}
            for s in (st.get("us") or []) + (st.get("cn") or []):
                _add(s, "stock")
            g = dq.get("gold") or {}
            # 黄金：只加黄金ETF（sh518880）；现货 XAU 无 search_asset 行情且已在
            # 传导链主链以 GC=F（COMEX期货）显示，不重复占监控标的节点。
            _add(g.get("etf"), "gold")
            fd = dq.get("fund") or {}
            for s in (fd.get("etf") or []) + (fd.get("offsite") or []):
                _add(s, "fund")
    except Exception:
        pass
    return out


def _sina_quote(symbol):
    """新浪实时单标的（A股 sh/sz、美股 gb_、ETF）；不可达/无效返回 None。"""
    import urllib.request
    sym = str(symbol or "").lower().strip()
    if sym.startswith(("sh", "sz")):
        code = sym
    elif sym.startswith("gb_"):
        code = sym
    elif sym and len(sym) <= 6 and sym.isalpha():
        code = "gb_" + sym
    else:
        return None
    try:
        req = urllib.request.Request(
            str(apiconfig.get("sina", "realtime_url", "https://hq.sinajs.cn/list=")) + code,
            headers={"Referer": str(apiconfig.get("sina", "referer", "https://finance.sina.com.cn/"))})
        txt = urllib.request.urlopen(req, timeout=8).read().decode("gbk", "ignore")
    except Exception:
        return None
    if '"' not in txt:
        return None
    p = txt.split('"')[1].split(",")
    if not p or not p[0]:
        return None
    try:
        if code.startswith("gb_"):
            price = float(p[1])
            chg = float(p[2]) if len(p) > 2 else None
        else:
            price = float(p[3])
            prev = float(p[2])
            chg = (price - prev) / prev * 100 if prev else 0.0
    except (ValueError, IndexError):
        return None
    return {"name": p[0], "price": price, "change_pct": chg}


_wq_cache = {"key": None, "ts": 0.0, "data": None}
_WQ_TTL = 60  # 监控标的行情缓存（冷算 18 标的一次，TTL 内复用，避免每次进 Tab 重抓）


def _dir(chg):
    return ("up" if isinstance(chg, (int, float)) and chg > 0
            else "down" if isinstance(chg, (int, float)) and chg < 0
            else "flat")


def _one_watch(w):
    """单个监控标的实时方向（search_asset；表外走 _sina_quote；不可查诚实 unavailable）。"""
    from body.core.data_engine import tools_api
    sym = w.get("symbol") if isinstance(w, dict) else w
    kind = w.get("kind", "stock") if isinstance(w, dict) else "stock"
    dynamic = w.get("dynamic", False) if isinstance(w, dict) else False
    if not sym:
        return None
    try:
        hit = tools_api.search_asset(sym)
    except Exception:
        hit = {"found": False}
    if hit.get("found"):
        a = hit.get("asset") or {}
        chg = a.get("change_pct")
        kind = hit.get("type") or kind
        return {"symbol": sym, "kind": kind, "name": a.get("name") or sym,
                "change_pct": chg, "dynamic": dynamic, "direction": _dir(chg)}
    q = _sina_quote(sym)
    if q:
        chg = q.get("change_pct")
        return {"symbol": sym, "kind": kind, "name": q.get("name") or sym,
                "change_pct": chg, "dynamic": dynamic, "direction": _dir(chg)}
    return {"symbol": sym, "kind": kind, "name": sym, "change_pct": None,
            "direction": "flat", "dynamic": dynamic, "unavailable": True}


def _watched_quotes(watched):
    """取 MCP 监控标的实时方向（并发抓取 + TTL 缓存，避免 18 标的串行拖慢冷算）。

    每标的返回 {symbol,kind,name,change_pct,direction(up/down/flat),unavailable?}。
    历史相关性（quant_corr_30d）依赖 yfinance 序列，被墙限流时 fail-closed，
    此处不做每标的单独相关性，避免 18 次慢抓取——相关性仍以全局黄金/纳指为准。
    """
    import json as _json
    key = _json.dumps([(w.get("symbol") if isinstance(w, dict) else w)
                       for w in (watched or [])])
    now = time.time()
    if _wq_cache["key"] == key and _wq_cache["data"] is not None and \
            now - _wq_cache["ts"] < server_config.get("cache.watched_quote_ttl_sec", _WQ_TTL):
        return _wq_cache["data"]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(_one_watch, watched or []))
    out = [r for r in res if r]
    _wq_cache["key"] = key
    _wq_cache["ts"] = now
    _wq_cache["data"] = out
    return out


_corr_cache = {"ts": 0.0, "data": None}
_CORR_TTL = 300  # 黄金/纳指相关性缓存（yfinance 被墙限流 fail-closed 快速，TTL 内不重抓）


def _gold_nasdaq_corr_inner():
    """黄金(GC=F)/纳指ETF(QQQ) 30 日相关性真实计算（T34：统一回退链；不足则 fail-closed）。"""
    import json
    from body.core.data_engine import tools_api
    try:
        r = json.loads(tools_api.get_gold_nasdaq_closes())
        if r.get("status") != "ok":
            return {"status": "blocked",
                    "reason": r.get("reason") or "历史样本不足或交易日不对齐"}
        return json.loads(tools_api.quant_corr_30d(r["gold"], r["nasdaq"]))
    except Exception as e:
        return {"status": "blocked", "reason": str(e)}


def _gold_nasdaq_corr():
    """黄金/纳指 30 日相关性（TTL 缓存：限流 fail-closed 快速，不每次进 Tab 重抓）。"""
    now = time.time()
    if _corr_cache["data"] is not None and now - _corr_cache["ts"] < server_config.get("cache.corr_ttl_sec", _CORR_TTL):
        return _corr_cache["data"]
    data = _gold_nasdaq_corr_inner()
    _corr_cache["data"] = data
    _corr_cache["ts"] = now
    return data


def _commodity_snapshot():
    """大宗商品因子快照（金银比/铜油比/商品广度；TTL 缓存在 commodity_factors.snapshot 内）。

    fail-closed：历史不足/数据缺失 → blocked，不估算；与 corr 平级，勿塞进 liquidity 层。
    """
    from body.core.crawler import commodity_factors
    try:
        return commodity_factors.snapshot()
    except Exception as e:
        return {"status": "blocked", "reason": str(e), "degraded": ["commodity:" + str(e)]}


# 关系矩阵 stale-while-revalidate 缓存：TTL 内直接返回缓存，过期立即返回旧值并后台刷新。
# 页面/接口首访即命中（lifespan 预热），不因每次进 Tab 而冷抓取（用户热启动诉求）。
# 按 hours 分键：不同窗口各自缓存，window_hours/total/by_region 等不会被上一个窗口污染。
_matrix_cache = {}
_MATRIX_TTL = 300  # 5 分钟
_MATRIX_COLS = "hours INTEGER PRIMARY KEY, data TEXT, ts REAL"


def _matrix_table(conn):
    """确保 matrix_cache 存在且按 hours 分键；旧单行结构（id=1）自动迁移。

    旧缓存的窗口取自其 data 内的 window_hours（无则回退 24），不丢失热启动快返回。
    """
    conn.execute("CREATE TABLE IF NOT EXISTS matrix_cache(%s)" % _MATRIX_COLS)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(matrix_cache)").fetchall()}
    if "hours" in cols:
        return conn
    row = None
    try:
        row = conn.execute("SELECT data, ts FROM matrix_cache WHERE id=1").fetchone()
    except Exception:
        row = None
    conn.execute("DROP TABLE matrix_cache")
    conn.execute("CREATE TABLE matrix_cache(%s)" % _MATRIX_COLS)
    if row and row[0]:
        try:
            wh = int(json.loads(row[0]).get("window_hours") or 24)
        except Exception:
            wh = 24
        conn.execute("INSERT OR REPLACE INTO matrix_cache(hours,data,ts) VALUES(?,?,?)",
                     (wh, row[0], row[1]))
        conn.commit()
    return conn


# 持久化缓存（tools.db matrix_cache，按 hours 分行）：重启后首访读旧值快返回 + 后台刷新，
# 不因预热未完成而冷算（用户「进 Tab 仍慢」根因：重启后预热期首访冷算 19s）。
def _load_matrix_cache(hours=24):
    """读持久化矩阵缓存（tools.db matrix_cache 按 hours 分行）：返回 (data, ts)，
    无缓存/异常返回 (None, 0.0)，不阻断主流程。"""
    from body.core.data_engine import tools_api
    try:
        conn = tools_api.get_conn("matrix")
        try:
            _matrix_table(conn)
            row = conn.execute("SELECT data, ts FROM matrix_cache WHERE hours=?",
                              (hours,)).fetchone()
            if row and row["data"]:
                return json.loads(row["data"]), float(row["ts"] or 0)
        finally:
            conn.close()
    except Exception:
        pass
    return None, 0.0


def _save_matrix_cache(hours, data):
    """写持久化矩阵缓存（按 hours upsert：ON CONFLICT 覆盖 data/ts）。"""
    from body.core.data_engine import tools_api
    try:
        conn = tools_api.get_conn("matrix")
        try:
            _matrix_table(conn)
            conn.execute("INSERT INTO matrix_cache(hours,data,ts) VALUES(?,?,?) "
                         "ON CONFLICT(hours) DO UPDATE SET data=excluded.data, ts=excluded.ts",
                         (hours, json.dumps(data), time.time()))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _clear_matrix_cache():
    """清空 matrix_cache 表（配合 _invalidate_matrix 使内存+持久化都失效）。"""
    from body.core.data_engine import tools_api
    try:
        conn = tools_api.get_conn("matrix")
        try:
            _matrix_table(conn)
            conn.execute("DELETE FROM matrix_cache")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _invalidate_matrix():
    """watchlist 变更后失效关系矩阵缓存（内存 + 持久化都清，下次请求重新计算）。"""
    _matrix_cache.clear()
    _clear_matrix_cache()


_CE_CACHE = {}


def _load_core_engine():
    """惰性加载 finance_macro/core_engine.py（进程内缓存）。"""
    if "mod" in _CE_CACHE:
        return _CE_CACHE["mod"]
    try:
        import importlib.util as _ilu
        import os
        import sys
        _p = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                           "finance_macro", "core_engine.py")
        # BUG-6：spec 加载 core_engine.py 前，把 finance_macro 及其父目录加入 sys.path，
        # 否则顶层 `from body._shared import review_framework` 与
        # `from domains.macro.collect import` 失败 → credit 部分 blocked("core_engine 加载失败")。
        _fin_macro_dir = os.path.dirname(_p)
        for _d in (_fin_macro_dir, os.path.dirname(_fin_macro_dir)):
            if _d and _d not in sys.path:
                sys.path.insert(0, _d)
        _spec = _ilu.spec_from_file_location("_ce_credit", _p)
        _mod = _ilu.module_from_spec(_spec)
        # BUG-6：spec 加载前先注册 sys.modules，否则 core_engine 末尾
        # `_mod = _sys.modules[__name__]` 因 "_ce_credit" 未注册而 KeyError → credit blocked。
        if "_ce_credit" not in sys.modules:
            sys.modules["_ce_credit"] = _mod
        _spec.loader.exec_module(_mod)
        _CE_CACHE["mod"] = _mod
        return _mod
    except Exception as e:
        log.warning("core_engine 加载失败: %s", e)
        _CE_CACHE["mod"] = None
        return None


def _credit_snapshot():
    """信用/流动性深度（HY OAS/SOFR/美债曲线，core_engine 直抓 FRED）；fail-closed。"""
    _mod = _load_core_engine()
    if _mod is None:
        return {"status": "blocked", "reason": "core_engine 加载失败"}
    try:
        return _mod.fetch_credit_liquidity()
    except Exception as e:
        return {"status": "blocked", "reason": str(e)[:120]}


def _compute_matrix(hours, watched):
    """关系矩阵真实计算（不做缓存；供缓存包装与后台刷新复用）。"""
    from body.core.data_engine import tools_api
    from concurrent.futures import ThreadPoolExecutor
    # 七路并发抓取：liq/vol/ev/mk 为 deps 慢源（yfinance 限流回退新浪/东财），
    # wq 已并发+缓存，corr/comm 限流 fail-closed——并行让冷算总时≈最慢单源而非累加。
    with ThreadPoolExecutor(max_workers=8) as ex:
        f_liq = ex.submit(lambda: json.loads(tools_api.get_global_liquidity()))
        f_vol = ex.submit(lambda: json.loads(tools_api.get_volatility()))
        f_ev = ex.submit(lambda: json.loads(tools_api.get_event_tag_counts(hours)))
        f_mk = ex.submit(lambda: json.loads(tools_api.get_global_markets()))
        f_wq = ex.submit(lambda: _watched_quotes(
            watched if watched is not None else _default_watched()))
        f_corr = ex.submit(_gold_nasdaq_corr)
        f_comm = ex.submit(_commodity_snapshot)
        f_credit = ex.submit(_credit_snapshot)
        liq = f_liq.result()
        vol = f_vol.result()
        ev = f_ev.result()
        mk = f_mk.result()
        wq = f_wq.result()
        corr = f_corr.result()
        comm = f_comm.result()
        # credit 冷算约 26s（FRED 6 序列），短超时：未完成先占位，后台线程自行收尾填缓存
        try:
            credit = f_credit.result(timeout=30)
        except Exception:
            credit = {"status": "pending", "reason": "credit 冷算未完成，下轮补"}
    rules = eval_cross_asset_rules(liq, vol, ev, mk)
    state = liquidity_state(liq)
    graph = build_graph(rules, state, liq, mk, wq)
    import datetime
    return {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "window_hours": hours,
        "liquidity_state": state,
        "rules": rules,
        "graph": graph,
        "watched": wq,
        "corr": {"gold_nasdaq": corr},
        "commodities": comm,
        "credit": credit,
        "liquidity": {
            "items": liq.get("items") or [],
            "risk_appetite": liq.get("risk_appetite"),
            "degraded": liq.get("degraded") or [],
        },
        "event_radar": {
            "total": ev.get("total", 0),
            "tag_counts": ev.get("tag_counts") or {},
            "by_region": ev.get("by_region") or {},
            # T29：计数之外的事件明细与每类最新标题（同窗口，数据已在库）
            "items": ev.get("items") or [],
            "top_titles": ev.get("top_titles") or {},
        },
        "volatility": {"vix": vol.get("vix"), "vix_change_pct": vol.get("vix_change_pct")},
        "markets": {"indices": mk.get("indices") or []},
    }


def _refresh_matrix(hours):
    """后台刷新关系矩阵缓存（stale-while-revalidate 的刷新线程；成功后写持久化）。"""
    try:
        data = _compute_matrix(hours, None)
        _matrix_cache[hours] = {"data": data, "ts": time.time(), "refreshing": False}
        _save_matrix_cache(hours, data)
    finally:
        slot = _matrix_cache.get(hours)
        if slot:
            slot["refreshing"] = False


def relationship_matrix(hours=24, watched=None):
    """关系矩阵聚合（确定性）：数据 + 规则触发 + 流动性状态 + 传导链图 + MCP 监控标的。

    供 /api/relationship_matrix 与 MCP relationship_matrix 工具调用。
    只读 tools_api（stale-while-revalidate），不产生 LLM 结论。
    watched: 显式监控标的列表（{symbol,kind}）；None 时用 MCP 默认监控组合。

    默认路径（watched=None）带 stale-while-revalidate 缓存：TTL 内直接返回缓存，
    过期立即返回旧值并后台刷新——进 Tab 首访即命中（lifespan 预热），不冷加载。
    显式 watched（MCP 传参）不缓存，实时计算。
    """
    if watched is not None:
        return _compute_matrix(hours, watched)
    hours = int(hours)
    now = time.time()
    slot = _matrix_cache.get(hours) or {}
    if slot.get("data") is not None:
        if now - slot["ts"] < server_config.get("cache.relationship_ttl_sec", _MATRIX_TTL):
            return slot["data"]
        if not slot.get("refreshing"):
            slot["refreshing"] = True
            threading.Thread(target=_refresh_matrix, args=(hours,), daemon=True).start()
        return slot["data"]
    # 内存无缓存（重启后首访）：读持久化旧值快返回 + 后台刷新，避免预热期冷算。
    dbdata, dbts = _load_matrix_cache(hours)
    if dbdata is not None:
        _matrix_cache[hours] = {"data": dbdata, "ts": dbts, "refreshing": True}
        threading.Thread(target=_refresh_matrix, args=(hours,), daemon=True).start()
        return dbdata
    data = _compute_matrix(hours, None)
    _matrix_cache[hours] = {"data": data, "ts": now, "refreshing": False}
    _save_matrix_cache(hours, data)
    return data
