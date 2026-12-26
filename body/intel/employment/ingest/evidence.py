"""证据/溯源：确定性 evidence_id + 行指纹（去重）。

evidence_id = sha256(source|table|row_digest)[:16]，确定性（同一数据重复生成同 ID）。
row_digest = 业务行关键字段的规范化 JSON 指纹。
"""
import hashlib
import json


def _norm(v):
    if isinstance(v, float):
        return round(v, 6)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in sorted(v.items()) if x is not None}
    if isinstance(v, (list, tuple)):
        return [_norm(x) for x in v]
    return v


def row_digest(fields):
    """业务行关键字段指纹（排序 + 规范化，None 剔除）。"""
    return hashlib.sha256(
        json.dumps(_norm(fields), ensure_ascii=False, sort_keys=True,
                   default=str).encode("utf-8")).hexdigest()


def make_evidence_id(source, table, digest):
    return hashlib.sha256(("%s|%s|%s" % (source, table, digest)).encode("utf-8")).hexdigest()[:16]
