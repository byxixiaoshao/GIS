"""专业就业质量（major_outcome）：高校就业质量报告（分专业落实率/深造率）。

来源：各高校就业质量年度报告 PDF（公开可达）。分专业毕业去向落实率/深造率
确定性提取（pdfplumber），不估算。每条专业 1 条：major/university/metric/
就业率/深造率/data_year。
"""
import io
import re
import time

from .http_client import get
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "major-outcome"
DATA_YEAR = "2024"

# 高校就业质量报告 PDF（公开可达；已实测含分专业落实率/深造率）
UNIV_PDFS = [
    ("北京交通大学", "http://job.bjtu.edu.cn/userfiles/881f81a909d0450cbd1bb74a667be8b9/files/cms/article/2025/03/%E5%8C%97%E4%BA%AC%E4%BA%A4%E9%80%9A%E5%A4%A7%E5%AD%A62024%E5%B1%8A%E5%B0%B1%E4%B8%9A%E8%B4%A8%E9%87%8F%E5%B9%B4%E5%BA%A6%E6%8A%A5%E5%91%8A.pdf"),
    ("芜湖学院", "https://www.uwh.edu.cn/uploads/article/20250211/5c955d0706f8202654df6b7e6e384af1.pdf"),
    ("安徽电子信息职业技术学院", "https://www.ahdy.edu.cn/_upload/article/files/a4/21/779660064da884cadedbd2db2a60/bd94107e-8c5a-4341-b7b2-45ed3d60b090.pdf"),
    ("长春大学旅游学院", "https://tccu.hjiuye.com/u/cms/1838/202501/171610453s6u.pdf"),
    ("武汉轻工大学", "http://huaue.com/doc2025/hb20250204001.pdf"),
    ("安徽工业大学", "https://zs.ahut.edu.cn/__local/A/0D/E6/6DA4CD34B4D94EBF9933F7E2639_98486ED4_15745E.pdf"),
    ("徐州医科大学", "https://shpg.xzhmu.edu.cn/__local/9/47/35/7A1C13A34CE58F2858D461CEEAC_A330375C_470294.pdf"),
    ("青海大学", "https://xxgk.qhu.edu.cn/docs/2025-01/e12ee3bdaeff442ab8e69ad4b2b51d6f.pdf"),
    ("哈尔滨信息工程学院", "https://jiuye.greathiit.com/uploadfile/2025/0109/20250109090017526.pdf"),
    ("上海商学院", "https://hisxs.oss-cn-shanghai.aliyuncs.com/static/upload/20251205/1764906844653.pdf"),
    ("西交利物浦大学", "https://www.xjtlu.edu.cn/wp-content/uploads/2025/04/1e10a7c73656c24967dbeaef854fa797.pdf"),
    ("上海工程技术大学", "https://career.sues.edu.cn/upload/20241231/86fa912fefae43e3b5dc645a9f769d29.pdf"),
    ("香港中文大学(深圳)", "https://career.cuhk.edu.cn/attachment/careercuhk/ueditor/file/20250227/7689_%E9%A6%99%E6%B8%AF%E4%B8%AD%E6%96%87%E5%A4%A7%E5%AD%A6%EF%BC%88%E6%B7%B1%E5%9C%B3%EF%BC%892024%E5%B1%8A%E5%9B%BD%E5%86%85%E7%BB%9F%E6%8B%9B%E6%9C%AC%E7%A7%91%E6%AF%95%E4%B8%9A%E7%94%9F%E5%B0%B1%E4%B8%9A%E8%B4%A8%E9%87%8F%E6%8A%A5%E5%91%8A.pdf"),
    ("广州东华职业学院", "https://www.gzdhxy.edu.cn/uploadfiles/2025/01/20250110093710271.pdf"),
    ("四川工业科技职业学院", "https://webapi.scgzzyxy.com/upload/files/202534/638767060453732336.pdf"),
    ("淮北职业技术学院", "https://file.hbvtc.net/5c13784d88cd2d4c1d0025bb/202502/20250217102356223_yNf2otlF.pdf"),
    ("苏州工业职业技术学院", "https://www.siit.edu.cn/_upload/article/files/32/16/f58315f8470b906949dbb2af012e/fef47e51-f535-4e78-924a-6a314591c5be.pdf"),
    ("辽宁城市建设职业技术学院", "https://www.lncjxy.com/__local/5/45/F9/758ABB6F46596BA8A13B513606F_580A0580_C4132.pdf"),
    ("台州职业技术学院", "https://jy.tzvtc.edu.cn/attachment/ueditor/file/20250111/1736563487680119.pdf"),
    ("上海信息职业技术学院", "https://hisxs.oss-cn-shanghai.aliyuncs.com/static/upload/20251208/1765177885558.pdf"),
    ("大连汽车职业技术学院", "https://www.dlqcxy.net/uploads/soft/241217/8_1630596571.pdf"),
    ("浙江交通职业技术学院", "https://jiuye.zjvtit.edu.cn/UpLoadFiels/pdf/2025-1/20250113143001779.pdf"),
    ("上海商学院", "https://hisxs.oss-cn-shanghai.aliyuncs.com/static/upload/20251205/1764906844653.pdf"),
    ("绍兴文理学院", "https://jy.usx.edu.cn/attachment/usx/ueditor/file/20250224/7293_%E7%BB%8D%E5%85%B4%E6%96%87%E7%90%86%E5%AD%A6%E9%99%A22024%E5%B1%8A%E6%9C%AC%E4%B8%93%E7%A7%91%E6%AF%95%E4%B8%9A%E7%94%9F%E5%B0%B1%E4%B8%9A%E8%B4%A8%E9%87%8F%E5%B9%B4%E5%BA%A6%E6%8A%A5%E5%91%8A%EF%BC%882024%EF%BC%89.pdf"),
    ("上海电力大学", "http://zs.shiep.edu.cn/_upload/article/files/d1/ff/be5fce59413982b64070dd4e8f83/7abb923f-65fe-4116-8ae6-428911c8f8af.pdf"),
    ("上海立信会计金融学院", "https://www.lixin.edu.cn/wcm.files/upload/CMSnewjr/202501/202501190816028.pdf"),
    ("上海海洋大学", "https://xxgk.shou.edu.cn/_upload/article/files/69/02/d943bea24c83ba706f15395083f8/356a34ff-6aa7-46f3-9a14-27105d4310ea.pdf"),
    ("浙江万里学院", "https://p2.ymzy.cn/employment/report/2024/ffebe2457341e9330bd590adc0270441.pdf"),
    ("浙江经贸职业技术学院", "https://jy.zjiet.edu.cn/attachment/zjiet/ueditor/file/20250425/7800_%E6%B5%99%E6%B1%9F%E7%BB%8F%E8%B4%B8%E8%81%8C%E4%B8%9A%E6%8A%80%E6%9C%AF%E5%AD%A6%E9%99%A22024%E5%B1%8A%E6%AF%95%E4%B8%9A%E7%94%9F%E5%B0%B1%E4%B8%9A%E8%B4%A8%E9%87%8F%E5%B9%B4%E5%BA%A6%E6%8A%A5%E5%91%8A.pdf"),
    ("浙江理工大学", "https://jyb.zstu.edu.cn/attachment/zstu/ueditor/file/20250415/5267_%E6%B5%99%E6%B1%9F%E7%90%86%E5%B7%A5%E5%A4%A7%E5%AD%A62024%E5%B1%8A%E6%AF%95%E4%B8%9A%E7%94%9F%E5%B0%B1%E4%B8%9A%E8%B4%A8%E9%87%8F%E6%8A%A5%E5%91%8A.pdf"),
    ("广东外语外贸大学南国商学院", "https://www.gwng.edu.cn/_upload/article/files/d1/52/343dfb7349c3b67af7453cdcb083/78f4c698-6c92-4980-94c0-af61a9879928.pdf"),
    ("江苏安全技术职业学院", "https://xxgk.jscst.edu.cn/_upload/article/files/4e/71/a57592fb4a9392f2dac900a95dfc/af7e0349-9c29-46e2-9941-26bfb3940cd8.pdf"),
    ("四川外国语大学", "https://column.sisu.edu.cn/xxgk/docs//2025-11/d29ed85f2de640ebae85f0ee025109e7.pdf"),
    ("重庆电子科技职业大学", "https://p2.ymzy.cn/employment/report/2024/1df6d6e61a1c7abbb6e3b7bbe811292a.pdf"),
    ("湖北科技学院", "https://xxgkw.hbust.edu.cn/__local/1/38/C3/7E0076027E2BA41FC39A6EBAC5B_6BBEEE2A_D3688.pdf"),
    ("重庆应用技术职业学院", "https://jyzx.cqyyzy.com/attachment/sites/item/2025_01/06_15/f1fc7aa78f634ba6.pdf"),
    ("安徽警官职业学院", "http://www.ahjgxy.edu.cn/_upload/article/files/87/68/251c07164826ae3fb792b52addaa/2a13d850-36f3-4084-97cb-f95deb1815be.pdf"),
    ("安徽工贸职业技术学院", "https://www.ahgm.edu.cn/__local/E/0C/62/B793DFD5E7A7973EFF2B3DBFA0F_E1B854B3_AFB94.pdf"),
    ("吉林大学", "http://www.successkaoyan.com/uploadfile/2025/0623/20250623023728139.pdf"),
    ("电子科技大学", "https://xxgkw.uestc.edu.cn/__local/5/32/50/E3324EF6F6B9C4C565251A9F85D_0A84CE35_2DCFC.pdf"),
    ("浙江工业大学", "https://static.jysd.com/zjut/ueditor/file/20250410/7086_%E6%B5%99%E6%B1%9F%E5%B7%A5%E4%B8%9A%E5%A4%A7%E5%AD%A62024%E5%B1%8A%E6%AF%95%E4%B8%9A%E7%94%9F%E5%B0%B1%E4%B8%9A%E8%B4%A8%E9%87%8F%E6%8A%A5%E5%91%8A.pdf"),
    ("黄山学院", "https://www.hsu.edu.cn/_upload/article/files/de/1d/d123fc7e4a6381967a488208a190/fbd5edb0-d7a6-471e-948f-64838c968746.pdf"),
    ("重庆青年职业技术学院", "https://jy.cqvcet.com/SITE_ATTACHE/jy_cqvcet_com/2025-01-09//upload/file/20250109/1736394871463048943.pdf"),
]

# HTML 源（上海商学院分专业落实率表格）
_HTML_SRC = {"上海商学院": True}

# 专业名（需含"工程/技术/学/管理/设计/教育"等，避免误匹配学院名）
MAJOR_HINT = ("工程", "技术", "学", "管理", "设计", "教育", "科学", "信息", "医", "药", "会计", "金融")


# 解析结果缓存（URL→文本，避免重复解析同 URL；单次进程内有效）
_PDF_CACHE = {}
_PDF_ELAPSED = {}


def _pdf_text(url):
    """下载并提取 PDF 文本（就业质量报告）。"""
    if url in _PDF_CACHE:
        return _PDF_CACHE[url]
    t0 = time.time()
    try:
        if url.endswith((".htm", ".html")):
            r = get(url, timeout=25, retries=1)
            if r is None:
                _PDF_CACHE[url] = None
                return None
            text = re.sub(r"<[^>]+>", " ", r.text)
        else:
            r = get(url, timeout=30, retries=1)
            if r is None or b"%PDF" not in r.content[:5]:
                _PDF_CACHE[url] = None
                return None
            try:
                import pdfplumber
                with pdfplumber.open(io.BytesIO(r.content)) as pdf:
                    text = "\n".join((p.extract_text() or "") for p in pdf.pages)
            except Exception:
                from pypdf import PdfReader
                rd = PdfReader(io.BytesIO(r.content))
                text = "\n".join((p.extract_text() or "") for p in rd.pages)
    except Exception:
        text = None
    _PDF_CACHE[url] = text
    _PDF_ELAPSED[url] = time.time() - t0
    return text



_FLOW = ("人员", "单位", "流向", "留省率", "教育单位", "毕业生", "就业", "落实率", "满意度", "工作")


def _parse_html_table(lines):
    """阶段0：HTML 表格行（序号 专业 学院 人数 落实率%）。返回 [(major,num,rate,None)]。"""
    out = []
    for line in lines:
        m = re.match(r"^(\d+)\s+([\u4e00-\u9fa5（）()]{2,12})\s+([\u4e00-\u9fa5]{2,10}学院)\s+(\d+)\s+([\d.]+)%?$", line)
        if not m:
            continue
        _, major, _, num, rate = m.groups()
        try:
            out.append((major, int(num), float(rate), None))
        except Exception:
            pass
    return out


def _parse_major_lines(lines):
    """阶段1：分专业行（专业名 + 人数 + 若干数字组，末尾为落实率）。返回 [(major,num,luoshi,shen)]。"""
    out = []
    for line in lines:
        m = re.match(r"^([\u4e00-\u9fa5A-Za-z（）()]{3,18})\s+((?:\d+(?:\.\d+)?%?\s*)+)$", line)
        if not m:
            continue
        major, nums = m.group(1), [x.replace("%", "") for x in m.group(2).split()]
        if not any(h in major for h in MAJOR_HINT):
            continue
        if "学院" in major or "大类" in major:
            continue  # 学院/专业大类汇总行（非专业级）
        if any(f in major for f in ("人员", "单位", "流向", "留省率", "毕业生", "满意度", "工作")):
            continue  # 行业/职业/满意度流向
        if len(major) > 18:
            continue
        # 行业/去向误匹配：专业名以“业/类/领域”结尾且无专业词 → 过滤
        if major.endswith("业") and not any(k in major for k in ("职业", "行业")):
            continue
        if major.endswith("类") and "专业" not in major:
            continue
        try:
            nums_f = [float(x) for x in nums]
        except Exception:
            continue
        if len(nums_f) < 2:
            continue
        head = int(nums_f[0])          # 人数
        if head < 5:
            continue
        # 落实率 = 最后一个 token（分专业行以落实率结尾）；深造率 = 首个百分比（若明显小）
        luoshi = nums_f[-1]
        if not (0 < luoshi <= 100):
            continue
        if luoshi < 30:
            continue  # 行业/职业流向低占比（非分专业落实率）
        shen = None
        pcts = [x for x in nums_f[1:] if 0 <= x <= 100 and x != int(x)]
        if pcts and pcts[0] < luoshi - 0.5:
            shen = pcts[0]
        out.append((major, head, luoshi, shen))
    return out


def _parse_two_col(lines):
    """阶段1b+1c：左右两列表（含/不含 % 后缀），共享 seen。返回 [(major,num,rate,None)]。"""
    out = []
    seen = set()
    # 1b) 左右两列表（专业名 人数 落实率% ×2，如安徽电子表4）：finditer 提取，跳过 #1 已匹配行
    for line in lines:
        if re.match(r"^([\u4e00-\u9fa5A-Za-z（）()]{3,18})\s+((?:\d+(?:\.\d+)?%?\s*)+)$", line):
            continue  # #1 已处理
        for m in re.finditer(r"([\u4e00-\u9fa5A-Za-z（）()]{3,18})\s+(\d{1,5})\s+([\d.]+)%", line):
            major, num, rate = m.group(1), int(m.group(2)), float(m.group(3))
            if major in seen or major in ("合计", "小计", "总计", "平均"):
                continue
            if not any(h in major for h in MAJOR_HINT):
                continue
            if "学院" in major or "大类" in major:
                continue  # 学院/专业大类汇总行
            if any(f in major for f in _FLOW):
                continue  # 行业/职业/满意度流向
            if major.endswith("业") and not any(k in major for k in ("职业", "行业")):
                continue
            if not (0 < rate <= 100) or num < 5:
                continue
            if rate < 30:
                continue  # 行业/职业流向低占比（非分专业落实率）
            seen.add(major)
            out.append((major, num, rate, None))
    # 1c) 无%后缀左右两列表（专业 百分数 专业 百分数…，如淮北）：finditer，仅 ≥2 段（防单列误配）
    for line in lines:
        if "%" in line:
            continue  # 有%后缀交给 #1/#1b
        ms = list(re.finditer(r"([\u4e00-\u9fa5A-Za-z（）()]{3,18})\s+(\d{1,3}(?:\.\d{1,2})?)(?=\s|$)", line))
        if len(ms) < 2:
            continue  # 仅单段 → 误配风险高，跳过
        for m in ms:
            major, rate = m.group(1), float(m.group(2))
            if major in seen or "学院" in major or "大类" in major or any(f in major for f in _FLOW):
                continue
            if not any(h in major for h in MAJOR_HINT):
                continue
            if not (0 < rate <= 100):
                continue
            if rate < 30:
                continue  # 行业/职业流向低占比（非分专业落实率）
            seen.add(major)
            out.append((major, 0, rate, None))
    return out


def _parse_blob(lines):
    """阶段2：全文合并“专业 百分比%”（无人数）。返回 [(major,0,rate,None)]。"""
    out = []
    blob = " ".join(lines)
    if "落实率" in blob or "去向" in blob:
        for m in re.finditer(r"([\u4e00-\u9fa5（）()]{2,12})\s+(\d+(?:\.\d+)?)%", blob):
            major, rate = m.group(1), float(m.group(2))
            if major in ("合计", "小计", "总计", "平均"):
                continue
            if not any(h in major for h in MAJOR_HINT):
                continue
            if "学院" in major or "大类" in major:
                continue  # 学院/专业大类汇总行
            if any(f in major for f in _FLOW):
                continue  # 行业/职业/满意度流向
            # 行业/职业流向误配：占比 <30（行业流向低占比，非分专业落实率）
            if rate < 30:
                continue
            if not (0 < rate <= 100):
                continue
            out.append((major, 0, rate, None))
    return out


def _parse_outcome(text):
    """PDF 文本 → (major, 人数, 落实率, 深造率) 列表（分专业，过滤行业/去向）。"""
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines()]
    out = []
    out.extend(_parse_html_table(lines))
    out.extend(_parse_major_lines(lines))
    out.extend(_parse_two_col(lines))
    out.extend(_parse_blob(lines))
    return out

def _fetch_univ(univ_url):
    """单校抓取+解析（并发 worker）；超时 >90s 视为 degraded（不阻塞整体）。"""
    univ, url = univ_url
    try:
        text = _pdf_text(url)
        if not text:
            return univ, [], _PDF_ELAPSED.get(url, 0)
        return univ, _parse_outcome(text), _PDF_ELAPSED.get(url, 0)
    except Exception:
        return univ, [], _PDF_ELAPSED.get(url, 0)


def fetch(conn, limit=1200):
    """抓取专业就业质量，入库 major_outcome；健康登记；返回条数。"""
    got = 0
    slow = []
    try:
        # 增量：跳过已入库校（已含该校行则不重抓）
        done = {r[0] for r in conn.execute("SELECT DISTINCT university FROM major_outcome").fetchall()}
        todo = [(u, url) for u, url in UNIV_PDFS if u not in done]
        # 并发抓取+解析（IO 重叠 + 大 PDF 并行）；单校 90s 超时，超时标 degraded
        results = []
        if todo:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            with ThreadPoolExecutor(max_workers=2) as ex:
                futs = {ex.submit(_fetch_univ, t): t for t in todo}
                for fut in as_completed(futs):
                    univ, url = futs[fut]
                    try:
                        u, rows, el = fut.result(timeout=90)
                    except Exception:
                        u, rows, el = univ, [], 90.0
                    if rows:
                        results.append((u, rows))
                    if el >= 60:
                        slow.append((u, round(el, 1)))
        for univ, rows in results:
            url = dict(UNIV_PDFS)[univ]
            for major, num, luoshi, shen in rows:
                row = {"source_url": url, "as_of": now_iso(), "major": major,
                       "major_type": "本科", "university": univ, "metric": "就业质量",
                       "period": DATA_YEAR, "statistic_scope": "%s %s 届毕业生（报告口径）" % (univ, DATA_YEAR),
                       "unit": "%",
                       "value": luoshi if luoshi else None,
                       "value_text": ("落实率%s%%" % luoshi) if luoshi else "",
                       "深造率": shen if shen else None,
                       "就业率": luoshi if luoshi else None,
                       "summary": "%s %s 届%s：落实率%s%%%s" % (
                           univ, DATA_YEAR, major, luoshi, ("，深造率%s%%" % shen) if shen else ""),
                       "publish_date": "2025-03-17", "status": "ok",
                       "data_quality": "ok", "data_year": DATA_YEAR}
                res = ingest(conn, "major_outcome", [row], SOURCE)
                got += res["inserted"]
                if got >= limit:
                    break
            if got >= limit:
                break
        note = "采集 %d 条（跳过已入库校）" % got
        if slow:
            note += "；慢源 %s（>60s，标 degraded）" % ("、".join("%s %.1fs" % (u, e) for u, e in slow))
        upsert_source_health(conn, SOURCE, "ok", note)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
