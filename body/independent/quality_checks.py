"""声明式数据质量校验（从同花顺 marketdb/checks/quality.py 提取，通用化）。

用一张"检查清单"声明要校验什么（完整性/唯一性/合理性/非空/范围），
每个检查带 severity（error/warn）+ sample（违规样本），返回结构化结果。
数据质量校验 = 用约束+合理性挡坏数据，不是信源说啥是啥。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class QualityIssue:
    check: str
    severity: str   # "error" | "warn"
    detail: str
    sample: list = field(default_factory=list)


@dataclass
class QualityCheck:
    """一条声明式检查。sql 必须返回违规行（空=通过）。"""
    name: str
    severity: str        # "error" | "warn"
    sql: str             # 违规行查询（无行=通过，有行=有问题）
    detail: str = ""


def run_checks(conn, checks: list[QualityCheck]) -> list[QualityIssue]:
    """执行声明式检查清单，返回问题列表（空=全部通过）。"""
    issues: list[QualityIssue] = []
    for chk in checks:
        try:
            rows = conn.execute(chk.sql).fetchall()
        except Exception as exc:  # fail-closed：查不了 → 记为 error
            issues.append(QualityIssue(
                check=chk.name, severity="error",
                detail=f"check failed to run: {type(exc).__name__}: {exc}",
            ))
            continue
        if rows:
            issues.append(QualityIssue(
                check=chk.name,
                severity=chk.severity,
                detail=chk.detail or "violations found",
                sample=[list(r) for r in rows[:10]],
            ))
    return issues


def count_violations(issues: list[QualityIssue]) -> dict:
    """汇总：error / warn / 通过数。"""
    err = sum(1 for i in issues if i.severity == "error")
    warn = sum(1 for i in issues if i.severity == "warn")
    return {"errors": err, "warnings": warn, "total": len(issues)}


# ---- 常用检查工厂（示例，可按表字段调整） ----

def non_empty(table: str, col: str, *, severity: str = "error") -> QualityCheck:
    return QualityCheck(
        name=f"{table}.{col}_not_null",
        severity=severity,
        sql=f"SELECT '{table} missing {col}' AS detail, COUNT(*) AS n "
            f"FROM {table} WHERE {col} IS NULL HAVING n > 0",
        detail=f"{table} 的 {col} 存在空值",
    )


def unique_pk(table: str, *cols: str, severity: str = "error") -> QualityCheck:
    cols_sql = ", ".join(cols)
    return QualityCheck(
        name=f"{table}.pk_unique",
        severity=severity,
        sql=f"SELECT {cols_sql}, COUNT(*) AS n FROM {table} "
            f"GROUP BY {cols_sql} HAVING n > 1 LIMIT 10",
        detail=f"{table} 主键 {cols} 存在重复",
    )


def range_ok(table: str, col: str, low: float | None = None,
             high: float | None = None, *, severity: str = "error") -> QualityCheck:
    conds = []
    if low is not None:
        conds.append(f"{col} < {low}")
    if high is not None:
        conds.append(f"{col} > {high}")
    where = " OR ".join(conds) if conds else "1=0"
    return QualityCheck(
        name=f"{table}.{col}_range",
        severity=severity,
        sql=f"SELECT {col} FROM {table} WHERE {where} LIMIT 10",
        detail=f"{table} 的 {col} 超出 [{low},{high}]",
    )
