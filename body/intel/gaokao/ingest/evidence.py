"""evidence_id / row_digest 生成（确定性哈希）。

evidence_id = sha256(province|year|category|batch|university_code|major_code|source|row_digest)[:16]
row_digest  = sha256(该行所有字段归一化值)[:16]
重跑一致 → INSERT OR IGNORE 幂等。
"""
import hashlib
import json


def _h(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def row_digest(row: dict) -> str:
    norm = {k: ("" if v is None else str(v)) for k, v in sorted(row.items())}
    return _h(json.dumps(norm, ensure_ascii=False, sort_keys=True))


def evidence_id(province: str, year, category: str, batch: str,
                university_code: str, major_code: str, source: str,
                digest: str) -> str:
    parts = [str(x) for x in (province, year, category, batch,
                              university_code, major_code, source, digest)]
    return _h("|".join(parts))
