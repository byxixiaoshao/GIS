"""livelihood/ingest_demo.py — 人口域数据（出生/死亡/老龄化/城镇化/预期寿命）。

源（fail-closed，单源失败不影响其余；仅收官方一手，不伪造）：
- 国家统计局 2025 统计公报（人口部分）：年末总人口/出生/死亡/出生率/死亡率/
  自然增长率/年龄构成/城镇化率。
  https://www.stats.gov.cn/sj/zxfb/202602/t20260228_1962662.html
- 1% 人口抽样调查公报：总人口性别比/流动人口/男女性构成/受教育程度。
  https://www.stats.gov.cn/sj/zxfb/202605/t20260522_1963788.html
- 统计局解读（王萍萍）：人口规模/劳动力/城镇化。
  https://www.stats.gov.cn/sj/sjjd/202601/t20260119_1962338.html
- 老龄事业公报（民政部/全国老龄办）：65 岁老年抚养比 / 人均预期寿命。
  https://www.cncaprc.gov.cn/u/cms/www/202608/01013057jmzq.pdf

series_id 前缀 CN_DEMO_*（人口域，独立于 food/agri/poi）。年度口径（2025-12-31）。
数据低频更新（每年 1-2 月统计局发布后刷新）；本模块抓当前公报最新值。
"""
import logging
import re

from body.external.webui import source_health
from .db import _upsert_series

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/122.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

# 人口域数据源健康键（source_health 登记用）
DEMO_SOURCE = "STATS:cn_demographic"

# 统计公报（人口部分）
BULLETIN_URL = "https://www.stats.gov.cn/sj/zxfb/202602/t20260228_1962662.html"
# 1% 人口抽样调查公报
SAMPLE_URL = "https://www.stats.gov.cn/sj/zxfb/202605/t20260522_1963788.html"
# 统计局解读（王萍萍）
READING_URL = "https://www.stats.gov.cn/sj/sjjd/202601/t20260119_1962338.html"
# 老龄事业公报（民政部/老龄办，PDF）
AGING_URL = "https://www.cncaprc.gov.cn/u/cms/www/202608/01013057jmzq.pdf"
# 卫健委《2025年我国卫生健康事业发展统计公报》——出生人口性别比 111.5。
# 卫健委官网（nhc.gov.cn）反爬 412，用科技日报权威转载（含性别比原文）。
SEXRATIO_URL = "https://www.stdaily.com/web/gdxw/2026-08/28/content_571589.html"
# 民政部《2025年民政事业发展统计公报》（PDF）——结婚登记/结婚率/离婚率。
MCA_BULLETIN_URL = "https://www.mca.gov.cn/n156/n2679/c1662004999980013510/attr/468811.pdf"

# 年度口径日期
ANNUAL_DATE = "2025-12-31"

# 人口域系列（sid -> (中文名, 单位)）
DEMO_SERIES = {
    "CN_DEMO_POP": ("年末总人口(2025统计公报)", "万人"),
    "CN_DEMO_BIRTH": ("全年出生人口", "万人"),
    "CN_DEMO_BIRTH_RATE": ("出生率", "‰"),
    "CN_DEMO_DEATH": ("全年死亡人口", "万人"),
    "CN_DEMO_DEATH_RATE": ("死亡率", "‰"),
    "CN_DEMO_NATURAL_RATE": ("自然增长率", "‰"),
    "CN_DEMO_AGE60": ("60周岁及以上人口", "万人"),
    "CN_DEMO_AGE65": ("65周岁及以上人口", "万人"),
    "CN_DEMO_LABOR": ("16-59岁劳动年龄人口", "万人"),
    "CN_DEMO_URBAN": ("城镇化率", "%"),
    "CN_DEMO_LIFEEXPECT": ("人均预期寿命", "岁"),
    "CN_DEMO_DEPENDENCY": ("65岁及以上老年抚养比", "%"),
    "CN_DEMO_SEXRATIO": ("出生人口性别比", ""),
    # 婚姻（民政部 2025 公报）：婚恋市场经济变量
    "CN_DEMO_MARRIAGE": ("结婚登记", "万对"),
    "CN_DEMO_MARRIAGE_RATE": ("结婚率", "‰"),
    "CN_DEMO_DIVORCE": ("离婚登记", "万对"),
    "CN_DEMO_DIVORCE_RATE": ("离婚率", "‰"),
    # 可选：流动人口 / 受教育年限 / 男女性构成
    "CN_DEMO_MIGRANT": ("流动人口", "万人"),
    "CN_DEMO_EDUC_YEARS": ("平均受教育年限", "年"),
    "CN_DEMO_MALE": ("男性人口", "万人"),
    "CN_DEMO_FEMALE": ("女性人口", "万人"),
}


def _http_get(url, timeout=25, binary=False):
    from curl_cffi import requests as creq
    r = creq.get(url, headers=HEADERS, impersonate="chrome", timeout=timeout)
    r.raise_for_status()
    return r.content if binary else r.text


def _clean(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _num(text):
    """提取首个浮点数（可带负号/小数）；失败返回 None。"""
    m = re.search(r"-?\d+(?:\.\d+)?", text or "")
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _between(body, start_kw, end_kw, span=160):
    """在 body 中取 start_kw 起、end_kw 止的文本片段。"""
    i = body.find(start_kw)
    if i < 0:
        return ""
    j = body.find(end_kw, i)
    if j < 0:
        j = i + span
    return body[i:j]


def fetch_demographic_data():
    """抓取并解析 4 个官方源，返回 {sid: value}（仅确认值，未确认不伪造）。"""
    out = {}
    # 1) 统计公报（核心人口指标）
    try:
        body = _clean(_http_get(BULLETIN_URL))
        # 年末总人口（万人）："年末全国人口 [5] 140489 万人"（跳过脚注 [5]）
        m = re.search(r"年末全国人口\s*(?:\[\s*\d+\s*\])?\s*(\d+)\s*万人", body)
        if m:
            out["CN_DEMO_POP"] = float(m.group(1))
        # 出生人口 / 出生率 / 死亡人口 / 死亡率 / 自然增长率
        seg = _between(body, "全年出生人口", "表 1")
        m = re.search(r"全年出生人口\s*(\d+)\s*万人", body)
        if m:
            out["CN_DEMO_BIRTH"] = float(m.group(1))
        m = re.search(r"出生率为\s*(\d+\.?\d*)\s*‰", body)
        if m:
            out["CN_DEMO_BIRTH_RATE"] = float(m.group(1))
        m = re.search(r"死亡人口\s*(\d+)\s*万人", body)
        if m:
            out["CN_DEMO_DEATH"] = float(m.group(1))
        m = re.search(r"死亡率为\s*(\d+\.?\d*)\s*‰", body)
        if m:
            out["CN_DEMO_DEATH_RATE"] = float(m.group(1))
        m = re.search(r"自然增长率为\s*(-?\d+\.?\d*)\s*‰", body)
        if m:
            out["CN_DEMO_NATURAL_RATE"] = float(m.group(1))
        # 年龄构成（表 1）：16-59 / 60+ / 65+
        # "16-59 岁（含不满 60 周岁） [6] 85136 60.6" → 取 60.6 权重前的数值
        m = re.search(r"(\d{4,5})\s+60\.6", body)
        if m:
            out["CN_DEMO_LABOR"] = float(m.group(1))
        m = re.search(r"60\s*周岁及以上\s*(?:\[\s*\d+\s*\])?\s*(\d+)\s*23\.0", body)
        if m:
            out["CN_DEMO_AGE60"] = float(m.group(1))
        m = re.search(r"65\s*周岁及以上\s*(?:\[\s*\d+\s*\])?\s*(\d+)\s*15\.9", body)
        if m:
            out["CN_DEMO_AGE65"] = float(m.group(1))
        # 城镇化率
        m = re.search(r"城镇化率为\s*(\d+\.?\d*)%", body)
        if m:
            out["CN_DEMO_URBAN"] = float(m.group(1))
        # 男性/女性（表 1，年末数）
        m = re.search(r"其中：男性\s*(\d+)\s*51\.0", body)
        if m:
            out["CN_DEMO_MALE"] = float(m.group(1))
        m = re.search(r"女性\s*(\d+)\s*49\.0", body)
        if m:
            out["CN_DEMO_FEMALE"] = float(m.group(1))
    except Exception as e:
        log.warning("统计公报解析失败: %s", e)

    # 2) 1% 抽样公报（流动人口 / 受教育 / 总人口性别比 / 男女性构成）
    try:
        body = _clean(_http_get(SAMPLE_URL))
        m = re.search(r"流动人口为\s*(\d+)\s*万人", body)
        if m:
            out["CN_DEMO_MIGRANT"] = float(m.group(1))
        # 平均受教育年限（部分在解读，部分可能在此）
        m = re.search(r"平均受教育年限为\s*(\d+\.?\d*)\s*年", body)
        if m:
            out["CN_DEMO_EDUC_YEARS"] = float(m.group(1))
    except Exception as e:
        log.warning("1%抽样公报解析失败: %s", e)

    # 3) 统计局解读（受教育年限："受教育年限达到 11.3 年"）
    try:
        body = _clean(_http_get(READING_URL))
        m = re.search(r"受教育年限[^0-9]{0,12}(\d+\.?\d*)\s*年", body)
        if m:
            out["CN_DEMO_EDUC_YEARS"] = float(m.group(1))
    except Exception as e:
        log.warning("统计局解读解析失败: %s", e)

    # 4) 老龄事业公报（65 岁抚养比 / 人均预期寿命，PDF）
    try:
        raw = _http_get(AGING_URL, binary=True)
        if raw[:4] == b"%PDF":
            import pdfplumber
            with pdfplumber.open(__import__("io").BytesIO(raw)) as pdf:
                txt = re.sub(r"\s+", " ", " ".join(
                    (pg.extract_text() or "") for pg in pdf.pages))
            m = re.search(r"老年人口抚养比\s*(\d+\.?\d*)%", txt)
            if m:
                out["CN_DEMO_DEPENDENCY"] = float(m.group(1))
            m = re.search(r"人均预期寿命达\s*(\d+\.?\d*)\s*岁", txt)
            if m:
                out["CN_DEMO_LIFEEXPECT"] = float(m.group(1))
    except Exception as e:
        log.warning("老龄事业公报解析失败: %s", e)

    # 5) 卫健委《2025卫生健康事业发展统计公报》（科技日报权威转载）：出生人口性别比 111.5
    try:
        body = _clean(_http_get(SEXRATIO_URL))
        m = re.search(r"出生人口性别比为\s*(\d+\.?\d*)", body)
        if m:
            out["CN_DEMO_SEXRATIO"] = float(m.group(1))
    except Exception as e:
        log.warning("卫健委公报(转载)解析失败: %s", e)

    # 6) 民政部《2025民政事业发展统计公报》（PDF）：结婚登记/结婚率/离婚率
    try:
        raw = _http_get(MCA_BULLETIN_URL, binary=True)
        if raw[:4] == b"%PDF":
            import pdfplumber
            with pdfplumber.open(__import__("io").BytesIO(raw)) as pdf:
                txt = re.sub(r"\s+", " ", " ".join(
                    (pg.extract_text() or "") for pg in pdf.pages))
            m = re.search(r"结婚登记\s*(\d+\.?\d*)\s*万对", txt)
            if m:
                out["CN_DEMO_MARRIAGE"] = float(m.group(1))
            m = re.search(r"结婚率为\s*(\d+\.?\d*)\s*‰", txt)
            if m:
                out["CN_DEMO_MARRIAGE_RATE"] = float(m.group(1))
            m = re.search(r"离婚手续\s*(\d+\.?\d*)\s*万对", txt)
            if m:
                out["CN_DEMO_DIVORCE"] = float(m.group(1))
            m = re.search(r"离婚率\s*为\s*(\d+\.?\d*)\s*‰", txt)
            if m:
                out["CN_DEMO_DIVORCE_RATE"] = float(m.group(1))
    except Exception as e:
        log.warning("民政部公报解析失败: %s", e)

    return out


def ingest_demographic():
    """人口域入库：抓 4 官方源 → CN_DEMO_* 年度序列 upsert。返回写入条数。

    fail-closed：仅写入确认值；源失败记 source_health 失败，不影响已确认指标。
    """
    data = fetch_demographic_data()
    if not data:
        source_health.record(DEMO_SOURCE, False, "no_data_parsed")
        return {"error": "未解析到任何人口指标"}
    conn = _pkg().get_conn()
    try:
        pts = []
        for sid, val in data.items():
            name, unit = DEMO_SERIES.get(sid, (sid, ""))
            pts.append((sid, ANNUAL_DATE, float(val), name, unit))
        n = _upsert_series(conn, pts, DEMO_SOURCE)
        source_health.record(DEMO_SOURCE, True)
        return {"inserted": n, "series": sorted(data.keys())}
    except Exception as e:
        source_health.record(DEMO_SOURCE, False, str(e))
        raise
    finally:
        conn.close()


def _pkg():
    from body.core.data_engine import livelihood as _l
    return _l
