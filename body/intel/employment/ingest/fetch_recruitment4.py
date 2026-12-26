"""多省省考职位表（recruitment_demand 岗位级明细）。

来源：河南（henan.gov.cn 官方 xlsx）、江苏（bendibao 各市职位表 xlsx）、
山东（lgwy.net 各市/省属职位表 xlsx）。岗位级明细（单位/职位/学历/专业/地区/人数）。
仅岗位宏观统计，不采个人数据；确定性提取（openpyxl），不估算。
"""
import io

from .http_client import get
from .ingest_common import ingest, upsert_source_health, now_iso

SOURCE = "recruitment-jobtable"
YEAR = "2026"

# 省考职位表（xlsx，官方/官方转载口径）
PROV_TABLES = {
    "河南": [
        ("河南省辖市以下", "https://xcoss.henan.gov.cn/typtfile/20260105/37274f6c016a48b4bcdc66e7f11464cf.xlsx",
         "河南省2026年度统一考试录用公务员职位表（省辖市以下）")],
    "江苏": [
        ("南京市", "https://imgbdb4.bendibao.com/xzbdb/job/202510/31/20251031083741_30568.xlsx"),
        ("无锡市", "https://imgbdb4.bendibao.com/xzbdb/job/202510/31/20251031083823_83041.xlsx"),
        ("徐州市", "https://imgbdb4.bendibao.com/xzbdb/job/202510/31/20251031084119_29159.xls"),
        ("常州市", "https://imgbdb4.bendibao.com/xzbdb/job/202510/31/20251031084158_99620.xls"),
        ("苏州市", "https://imgbdb4.bendibao.com/xzbdb/job/202510/31/20251031084230_94508.xls"),
        ("南通市", "https://imgbdb4.bendibao.com/xzbdb/job/202510/31/20251031084251_37185.xls"),
    ],
    "山东": [
        ("省属", "https://sd.lgwy.net/upload/default/20251105/61c8fd029928356f20d4b0085f6d45fc.xlsx"),
        ("青岛市", "https://lgwy.net/upload/default/20251105/0c00afe7d94f75f05830dc394c5cc133.xlsx"),
        ("烟台市", "https://lgwy.net/upload/default/20251105/bf0327d487cd4975c38764140621fedb.xlsx"),
        ("济宁市", "https://lgwy.net/upload/default/20251105/62e0465c50f590fc8aecfd6688de5746.xlsx"),
    ],
    "湖南": [
        ("全省", "https://img.hxw.gov.cn/2026/01-13/c8bf0670-4ac0-4d1b-acc8-5c2c06849917.xlsx")],
    "安徽": [
        ("全省", "https://files.gemu.cn/w_uploads/2026/12/16/_zhiweibiao_1ef6853a.xlsx")],
}

# 列映射：表名 → {专业列索引, 学历列索引, 人数列索引, 单位列索引, 职位列索引, 地区列索引}
COL_MAP = {
    "河南": {"unit": 0, "post": 1, "num": 3, "edu": 5, "major": 7, "region": None},
    "江苏": {"unit": 4, "post": 6, "num": 10, "edu": 11, "major": 12, "region": 2},
    "山东": {"unit": 0, "post": 3, "num": 9, "edu": 11, "major": 14, "region": 25},
    "湖南": {"unit": 1, "post": 3, "num": 6, "edu": 11, "major": 13, "region": 0},
    "安徽": {"unit": 0, "post": 4, "num": 7, "edu": 9, "major": 8, "region": 2},
}


def _xlsx(url):
    """下载并解析 xlsx（职位表）。"""
    r = get(url, timeout=25, retries=1)
    if not r or r.status_code != 200 or len(r.content) < 4000:
        return None
    try:
        import openpyxl
        return openpyxl.load_workbook(io.BytesIO(r.content), data_only=True)
    except Exception:
        # .xls 回退 xlrd
        try:
            import xlrd
            wb = xlrd.open_workbook(file_contents=r.content)
            return _XlrdAdapter(wb)
        except Exception:
            return None


class _XlrdAdapter:
    """xlrd 工作簿适配 openpyxl 接口（active/iter_rows/values_only）。"""
    def __init__(self, wb):
        self.wb = wb
        self.active = self
    def iter_rows(self, min_row=1, max_row=None, values_only=False):
        ws = self.wb.sheet_by_index(0)
        n = ws.nrows
        for i in range(min_row - 1, n):
            yield tuple(ws.cell_value(i, j) for j in range(ws.ncols))


def _rows(ws, cm):
    """按列映射提取岗位行：{(unit, post, num, edu, major, region)}。"""
    out = []
    for row in ws.iter_rows(values_only=True):
        vals = [str(v).strip() if v is not None else "" for v in row]
        unit = vals[cm["unit"]] if len(vals) > cm["unit"] else ""
        post = vals[cm["post"]] if len(vals) > cm["post"] else ""
        num = vals[cm["num"]] if len(vals) > cm["num"] else ""
        major = vals[cm["major"]] if len(vals) > cm["major"] else ""
        edu = vals[cm["edu"]] if len(vals) > cm["edu"] else ""
        region = vals[cm["region"]] if (cm["region"] is not None and len(vals) > cm["region"]) else ""
        if not unit or not post:
            continue
        if len(unit) < 4 and "职位" not in unit:
            continue
        if "单位名称" in unit or "招录机关" in unit or "职位名称" in post:
            continue
        try:
            num_i = int(float(num)) if num and num.replace(".", "").isdigit() else 0
        except Exception:
            num_i = 0
        out.append((unit[:30], post[:40], num_i, edu[:16], major[:60], region[:16]))
    return out


def fetch(conn, limit=2600):
    """抓取多省省考职位表，入库 recruitment_demand；健康登记；返回条数。"""
    got = 0
    try:
        for prov, tables in PROV_TABLES.items():
            cm = COL_MAP[prov]
            prov_got = 0
            for t in tables:
                name = t[0]
                url = t[1]
                wb = _xlsx(url)
                if wb is None:
                    continue
                ws = wb.active
                for unit, post, num, edu, major, region in _rows(ws, cm):
                    row = {"source_url": url, "as_of": now_iso(),
                           "region": prov, "recruit_type": "省考",
                           "category": "岗位明细", "industry": None,
                           "occupation": major or None, "positions": 1,
                           "headcount": num or 1,
                           "level": prov + " " + name + " " + region,
                           "statistic_scope": "2026 %s省考 %s 岗位明细（职位/学历/专业/人数）" % (prov, name),
                           "summary": "%s省考 %s：%s（%s，学历%s，招%s人）" % (prov, name, unit, post, edu, num or 1),
                           "publish_date": "2025-11-05", "status": "ok",
                           "data_quality": "ok", "data_year": YEAR}
                    res = ingest(conn, "recruitment_demand", [row], SOURCE)
                    got += res["inserted"]
                    prov_got += res["inserted"]
                    if prov_got >= 600 or got >= limit:
                        break
                if prov_got >= 600 or got >= limit:
                    break
            if got >= limit:
                break
        upsert_source_health(conn, SOURCE, "ok", "岗位明细 %d 条" % got)
    except Exception as e:
        upsert_source_health(conn, SOURCE, "degraded", str(e))
    return got
