"""livelihood/ingest_stats.py — 统计局民生命数据（失业率 4 口径 + CPI + 居民收入）。

源（fail-closed，单源失败不影响其余）：
- 失业率 4 口径：ak.macro_china_urban_unemployment（全国城镇调查/25-59岁/本地/外来户籍）。
- CPI 同比：ak.macro_china_cpi（全国-同比增长）。
- 居民收入：东财 RPT_ECONOMY_INCOME（月度，累计值 + 累计同比；境内可达、免 key、到当前）。
与 macro_data 同表 macro_series 幂等 upsert（series_id+date 主键），macro_data 原函数保留（兼容）。
"""
import logging
from body.external.webui import source_health
from .db import _upsert_series, _month_to_date, log


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l


def _ak():
    try:
        import akshare as _ak
        return _ak
    except Exception:
        return None


def ingest_cn_unemployment():
    """中国城镇调查失业率 4 口径（全国/25-59岁/本地/外来户籍）。akshare 全量 + date 主键 upsert。"""
    ak = _ak()
    if ak is None:
        return {"error": "akshare 未安装"}
    item_map = {
        "全国城镇调查失业率": ("CN_UNEMP", "中国城镇调查失业率"),
        "全国城镇25-59岁劳动力失业率": ("CN_UNEMP_2559", "中国25-59岁失业率"),
        "全国城镇本地户籍劳动力失业率": ("CN_UNEMP_LOCAL", "中国本地户籍失业率"),
        "全国城镇外来户籍劳动力失业率": ("CN_UNEMP_NONLOCAL", "中国外来户籍失业率"),
    }
    df = ak.macro_china_urban_unemployment()
    conn = _pkg().get_conn()
    try:
        pts = []
        for _, r in df.iterrows():
            item = str(r.get("item") or "").strip().replace("—", "-")
            sid, name = item_map.get(item, (None, None))
            if not sid:
                continue
            d = _month_to_date(r.get("date"))
            v = r.get("value")
            if d and v is not None and v == v:
                pts.append((sid, d, float(v), name, "%"))
        n = _upsert_series(conn, pts, "AK:cn_urban_unemployment")
        source_health.record("AK:cn_urban_unemployment", True)
        return n
    except Exception as e:
        source_health.record("AK:cn_urban_unemployment", False, str(e))
        raise


def ingest_cn_cpi():
    """中国 CPI 同比（全国-同比增长）。akshare，全量 + date 主键 upsert。"""
    ak = _ak()
    if ak is None:
        return {"error": "akshare 未安装"}
    df = ak.macro_china_cpi()
    conn = _pkg().get_conn()
    try:
        pts = []
        for _, r in df.iterrows():
            d = _month_to_date(r.get("月份"))
            v = r.get("全国-同比增长")
            if d and v is not None and v == v:
                pts.append(("CN_CPI_YOY", d, float(v), "中国CPI同比", "%"))
        n = _upsert_series(conn, pts, "AK:cn_cpi")
        source_health.record("AK:cn_cpi", True)
        return n
    except Exception as e:
        source_health.record("AK:cn_cpi", False, str(e))
        raise


def ingest_cn_income():
    """中国居民收入（东财 RPT_ECONOMY_INCOME，月度）。

    ⚠️ 2026-12-29 复核：东财 RPT_ECONOMY_INCOME 为**居民收入指数口径**，BASE_ACCUMULATE
    累计值与统计局人均可支配收入严重不符（均值 52917 荒谬、2026-11 值 209592 与财政收入
    209592 亿串线），决策部确认口径错误。**不再写入** CN_INCOME/CN_INCOME_YOY；
    改由统计局一手（NBS:income，CN_INCOME_ABS/CN_INCOME_YOY）提供。
    此函数仅做幂等清理（删除东财残留），避免污染统计局面口径。
    """
    from .db import _http_get, UA
    conn = _pkg().get_conn()
    fixed = 0
    # 清理东财 CN_INCOME 全部（口径错误废弃）
    cur = conn.execute("DELETE FROM macro_series WHERE series_id='CN_INCOME' AND source='EM:RPT_ECONOMY_INCOME'")
    fixed += cur.rowcount
    # 清理东财 CN_INCOME_YOY 2026 年月度点（保留统计局 2026-09-30=5.3% 与 2025 及以前历史）
    cur = conn.execute("DELETE FROM macro_series WHERE series_id='CN_INCOME_YOY' "
                       "AND source='EM:RPT_ECONOMY_INCOME' AND date >= '2026-01-01'")
    fixed += cur.rowcount
    if fixed:
        conn.commit()
    source_health.record("EM:RPT_ECONOMY_INCOME", False, "东财口径错误已弃用(2026-12-29复核)，不再写入居民收入")
    return fixed



def ingest_stats():
    """统计局民生命数据入口（失业率 + CPI + 收入）。每项独立容错，返回汇总。"""
    out = {}
    for key, fn in (("unemployment", ingest_cn_unemployment),
                    ("cpi", ingest_cn_cpi),
                    ("income", ingest_cn_income)):
        try:
            out[key] = fn()
        except Exception as e:
            out[key] = "error: %s" % e
    return out
