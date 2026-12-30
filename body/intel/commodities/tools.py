"""commodities域 · 工具。

从 monitor/tools_api.py 迁入 get_commodities, get_commodities_history。
tools_api 辅助暂委托（S1 下沉时迁 _shared）。
"""
# ruff: noqa: F821  # globals().update(vars(ce)) 动态注入 os/ROOT/log/datetime 等，ruff 静态分析不可见（运行时已解析）
from body.core.data_engine import tools_api as ta
import json, logging
log = logging.getLogger("domains.commodities")
globals().update({k: v for k, v in vars(ta).items() if not k.startswith("__")})

def get_commodities():
    """大宗商品实时价：9 商品（能源/金属/农产品/另类）。返回 JSON 字符串。

    优先 yfinance（last/previous_close）；被限流时回退新浪外盘 hf_ 接口
    （取最新价 index0、昨结算 index7 算涨跌幅，index4/5 为日内高/低）。
    任一标的失败仅记录并置 null，不影响其它。

    缓存策略 stale-while-revalidate：TTL 内直接返回缓存；过期立即返回旧值并
    后台刷新（不阻塞页面）。境内 yfinance 被墙限流逐个回退慢（十秒级），
    无 stale 时过期后的首次访问会同步等待，表现为页面访问很慢。
    返回：{"crude_oil":{price,change_pct,change,high,low,...}, ...}。
    """
    now = time.time()
    cache = _commodity_cache
    if cache["data"] is not None:
        if now - cache["ts"] < server_config.get("cache.commodity_ttl_sec", _COMMODITY_TTL):
            return cache["data"]
        if not cache.get("refreshing"):
            cache["refreshing"] = True
            threading.Thread(target=_refresh_commodities, daemon=True).start()
        return cache["data"]
    data = _fetch_commodities_all()
    cache["data"] = data
    cache["ts"] = now
    return data



def get_commodities_history(code, days=30):
    """商品近 N 日历史 [(date, close)]。

    优先新浪外盘全量日 K（_sina_global_hist），等比缩放对齐当前实时价（单位统一，
    与行情表/对照图一致）；无对应（比特币）或无数据时回退本地 commodities 表累积。
    """
    hist = _sina_global_hist(code)
    if hist:
        rt = _commodity_realtime_price(code)
        if rt and hist[-1][1]:
            factor = rt / hist[-1][1]
            hist = [(d, c * factor) for d, c in hist]
        if days and days > 0:
            hist = hist[-int(days):]
        return hist
    try:
        conn = get_conn("commodities")
        try:
            rows = conn.execute(
                "SELECT date, close FROM commodities WHERE code=? ORDER BY date",
                (code,)).fetchall()
            if days and days > 0:
                rows = rows[-int(days):]
            return [(r["date"], r["close"]) for r in rows if r["close"] is not None]
        finally:
            conn.close()
    except Exception as e:
        log.warning("商品历史 %s 读取失败: %s", code, e)
        return []


# T68 优化：yfinance 在本容器被墙/限流（每品种试 ~1.3s × 10 ≈ 13s 浪费）。
# 连续失败后 600s 内直连新浪（回退源可靠，境内可达），避免每轮调用重复付 yfinance 超时；
# 600s 后自动重试 yfinance（限流恢复则回归首选）。
_YF_FAIL_UNTIL = 0.0
_YF_RETRY_AFTER = 600


def store_commodities(items):
    """把当日商品收盘写入 commodities 表，返回入库数（int，委托 tools_api._store_commodities）。

    复用现有落库逻辑（tools_api 真身），不复制实现；无有效价 → 0（fail-closed，不入库）。
    items: {key: {price, name, ...}} dict（fetch_commodities 输出的 items 或 get_commodities 原始）。
    """
    return ta._store_commodities(items or {})



