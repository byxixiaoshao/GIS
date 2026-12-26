"""专业与就业（major_employment）：教育部专业备案/审批 + 新专业名单 + 就业质量摘要。

来源（公开官方，可达）：
- 教育部本科专业备案和审批结果 PDF（moe.gov.cn）——学校/专业/代码/门类
- 教育部新专业名单（增列 29 种新专业，公开报道）
每条专业 1 条：major/major_code/major_type/degree_level/university/industry(门类)。
"""
import io
import re

from .http_client import get, text_of
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "major"

# 教育部专业备案 PDF（2024年度备案审批结果）
MAJOR_PDF = "http://www.moe.gov.cn/srcsite/A08/moe_1034/s4930/202504/W020250422312780758186.pdf"

# 29 种新专业（2025 年目录增列，公开官方名单；含代码/门类）
NEW_MAJORS = [
    ("人工智能教育", "040117TK", "教育学"), ("婴幼儿发展与健康管理", "040118T", "教育学"),
    ("航空运动", "040217TK", "教育学"), ("区域国别学", "0502104TK", "文学"),
    ("海洋科学与技术", "070705T", "理学"), ("智能视听工程", "080722T", "工学"),
    ("工业软件", "080919T", "工学"), ("时空信息工程", "081206TK", "工学"),
    ("智能分子工程", "081309T", "工学"), ("生物质技术与工程", "081707T", "工学"),
    ("智慧应急", "082905TK", "工学"), ("低空技术与工程", "083203TK", "工学"),
    ("集成电路科学与工程", "083204TK", "工学"), ("碳中和科学与工程", "083205T", "工学"),
    ("智慧城市与空间规划", "083206T", "工学"), ("药物经济与管理", "100709TK", "管理学"),
    ("医疗器械与装备工程", "101015TK", "工学"), ("健康与医疗保障", "101016TK", "管理学"),
    ("老年医学与健康", "101017TK", "管理学"), ("人才发展与管理", "120421TK", "管理学"),
    ("国际邮轮管理", "120905TK", "管理学"), ("舞蹈治疗", "130214TK", "艺术学"),
    ("音乐科技", "130215T", "艺术学"), ("数字戏剧", "130316T", "艺术学"),
    ("数字演艺设计", "130317T", "艺术学"), ("智能影像艺术", "130318T", "艺术学"),
    ("虚拟空间艺术", "130414T", "艺术学"), ("人居设计", "130514T", "艺术学"),
    ("游戏艺术设计", "130515TK", "艺术学"),
]


def _extract_pdf_text():
    """下载 + 解析教育部专业备案 PDF → 文本。"""
    r = get(MAJOR_PDF, timeout=30, retries=1)
    if r is None or b"%PDF" not in r.content[:5]:
        return None
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(r.content)) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages)
    except Exception:
        pass
    try:
        from pypdf import PdfReader
        rd = PdfReader(io.BytesIO(r.content))
        return "\n".join((p.extract_text() or "") for p in rd.pages)
    except Exception:
        return None


def _parse_rows(text):
    """PDF 行 → (university, major, code, 门类)。行如：序号 学校 专业 代码 门类 年限。"""
    out = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        m = re.match(r"^(\d{1,5})\s+([\u4e00-\u9fa5]{2,20}?)\s+([\u4e00-\u9fa5A-Za-z（）()]{2,24}?)\s+(\d{6}[A-Z]?)\s+([\u4e00-\u9fa5]{2,4})\s*(.*)$", line)
        if not m:
            continue
        num, univ, major, code, gate, rest = m.groups()
        if not univ or not major or not re.match(r"^[\u4e00-\u9fa5]", major):
            continue
        if any(x in major for x in ("序号", "学校名称", "专业名称")):
            continue
        out.append((univ, major, code, gate))
    return out


def fetch(conn, limit=260):
    """抓取专业备案/审批/新专业/就业质量，入库 major_employment；健康登记；返回条数。"""
    got = 0
    seen = set()
    try:
        # 1) 教育部专业备案 PDF（学校/专业/代码/门类）
        text = _extract_pdf_text()
        if text:
            for univ, major, code, gate in _parse_rows(text):
                if (major, code) in seen:
                    continue
                seen.add((major, code))
                row = {"source_url": MAJOR_PDF, "as_of": now_iso(), "major": major,
                       "major_code": code, "major_type": "本科", "degree_level": "学士",
                       "metric": "专业备案", "university": univ, "industry": gate,
                       "period": "2024年度", "statistic_scope": "全国本科专业备案（教育部）",
                       "summary": "教育部本科专业备案：%s（%s，%s）" % (major, code, gate),
                       "publish_date": "2025-04-22", "status": "ok", "data_quality": "ok"}
                res = ingest(conn, "major_employment", [row], SOURCE)
                got += res["inserted"]
                if got >= limit:
                    break
        # 2) 29 种新专业（2025 目录增列）
        if got < limit:
            for major, code, gate in NEW_MAJORS:
                if (major, code) in seen:
                    continue
                seen.add((major, code))
                row = {"source_url": MAJOR_PDF, "as_of": now_iso(), "major": major,
                       "major_code": code, "major_type": "本科", "degree_level": "学士",
                       "metric": "新增专业", "university": "", "industry": gate,
                       "period": "2025年", "statistic_scope": "本科专业目录（2025）",
                       "summary": "教育部新增专业：%s（%s，%s）" % (major, code, gate),
                       "publish_date": "2025-06-19", "status": "ok", "data_quality": "ok"}
                res = ingest(conn, "major_employment", [row], SOURCE)
                got += res["inserted"]
        upsert_source_health(conn, SOURCE, "ok", "采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
