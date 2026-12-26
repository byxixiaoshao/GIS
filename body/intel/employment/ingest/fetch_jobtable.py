"""招聘需求（recruitment_demand）：省考职位表明细解析。

来源：各省人事考试网省考公告附件（zip 内含职位表.xls，或直接 xls）。
每条职位 1 条记录：岗位/学历/专业/地区/人数统计；不采集个人简历、手机号等私人数据。
职位表为官方公开附件，确定性解析（xlrd），不估算，fail-closed。
"""
import io
import re
import zipfile

from .http_client import get
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "jobtable"
# 各省省考职位表附件（zip 或 xls 直接；广东 zip，浙江 xls 直链，均已实测可达）
JOB_ZIPS = [
    ("浙江", "http://omwb.oss-cn-beijing.aliyuncs.com/zjgwy2025/2054aaaa87453900cd5dcf57b79a1db6", "xls"),
    ("广东", "https://rsks.gd.gov.cn/attachment/0/628/628801/4973386.zip", "zip"),
]


def _find_hdr(sh):
    """探测表头行：含'专业'且含'职位'（或'单位'）的行。"""
    for ri in range(min(10, sh.nrows)):
        vals = [str(sh.cell_value(ri, j)).strip() for j in range(sh.ncols)]
        joined = " ".join(vals)
        if ("专业" in joined) and ("职位" in joined or "单位" in joined):
            return ri, vals
    return 0, [str(sh.cell_value(0, j)).strip() for j in range(sh.ncols)]


def _parse_xls(data, region, rtype):
    """解析职位表（xls）→ 职位 dict 列表。表头行自动探测（广东 row2 / 浙江 row0）。"""
    try:
        import xlrd
        wb = xlrd.open_workbook(file_contents=data)
    except Exception:
        return []
    rows = []
    for si in range(wb.nsheets):
        sh = wb.sheet_by_index(si)
        if sh.nrows < 3:
            continue
        hdr_row, hdr = _find_hdr(sh)

        def col(*names):
            for j, h in enumerate(hdr):
                if any(n in h for n in names):
                    return j
            return -1
        ci = col("招录单位", "招考单位", "单位名称")
        cjob = col("职位名称", "招考职位")
        cnum = col("招录人数", "录用人数", "招考人数")
        cdeg = col("学历要求", "学历")
        cmaj = col("专业要求", "专业")
        ccat = col("考区", "地区")
        coth = col("其他要求", "备注")
        for i in range(hdr_row + 1, sh.nrows):
            def v(j):
                return str(sh.cell_value(i, j)).strip() if 0 <= j < sh.ncols else ""
            unit, job = v(ci), v(cjob)
            if not job or job.startswith("附件"):
                continue
            num = re.sub(r"\D", "", v(cnum))
            major = v(cmaj)[:60] if cmaj >= 0 else ""
            rows.append({
                "region": region, "recruit_type": rtype,   # 统一为省（广东各市归广东）
                "category": "岗位明细", "occupation": major or job[:60],
                "industry": "",
                "positions": int(num) if num else None,
                "headcount": int(num) if num else None,
                "summary": ("学历:%s;专业:%s;其他:%s;岗位:%s" % (v(cdeg)[:20], major[:60], v(coth)[:40], job[:30]))[:180],
                "unit": unit[:60],
            })
    return rows


def fetch(conn, limit=400):
    """抓取省考职位表明细，入库 recruitment_demand；健康登记；返回条数。"""
    got = 0
    try:
        for region, url, kind in JOB_ZIPS:
            r = get(url, timeout=30, retries=1)
            if r is None or r.status_code != 200:
                continue
            try:
                if kind == "zip":
                    z = zipfile.ZipFile(io.BytesIO(r.content))
                    name = [n for n in z.namelist() if "职位表" in n]
                    if not name:
                        continue
                    rows = _parse_xls(z.read(name[0]), region, "省考")
                else:
                    rows = _parse_xls(r.content, region, "省考")
            except Exception:
                continue
            for row in rows:
                row["source_url"] = url
                row["as_of"] = now_iso()
                row["status"] = "ok"
                row["data_quality"] = "ok"
                res = ingest(conn, "recruitment_demand", [row], SOURCE)
                got += res["inserted"]
                if got >= limit:
                    break
        upsert_source_health(conn, SOURCE, "ok", "职位表采集 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
