"""模拟交易域 · 决策链（S6 拆分，decision/ 包）。

原 decision.py（1679 行）拆分：scores/gates/review/agent/attribution/evidence/
graph/discipline/round 9 模块 + __init__ 全量 re-export。行为零改动。
"""
import json
import logging
import os
import re
import datetime
import concurrent.futures

from body.core.data_engine import tools_api as tools
import body.core.data_engine.core_engine as ce
from body._shared import agent_base as _ab

log = logging.getLogger("decision")

from body._shared.agent_base import _LLM_COOLDOWN


def _review_missing_context(degraded, missing):
    """核心上下文缺失 → blocked（fail-closed，不伪造）。"""
    return {"verdict": "blocked", "severity": "critical",
            "reason": "missing_context", "degraded": degraded,
            "errors": [{"type": "missing_context",
                        "claim": "缺少核心审查上下文：" + ",".join(missing),
                        "reason": "核心上下文缺失，无法完整审查",
                        "required_fix": "传 draft_report 与 decision（及 sub_agent_reports/evidence_index）",
                        "evidence_id": None}],
            "missing_queries": [], "consistency_gate": None,
            "coverage_summary": [],
            "final_instruction": "核心上下文缺失，禁止放行（fail-closed）"}



def _review_llm_unavailable(force, degraded, pre_errors, gate, coverage):
    """LLM 不可用：typed 硬项命中 → blocked；否则审查不可用 → hold（≠ 否决）。"""
    if force:
        # typed 硬项（覆盖/归因/矛盾）优先：结论确有问题 → blocked（非“审查不可用”）
        return {"verdict": "blocked", "severity": "high",
                "reason": "typed_hard_item", "degraded": degraded,
                "errors": pre_errors + [{"type": "missing_data",
                                         "claim": "审核模型不可用，但存在 typed 硬项",
                                         "reason": "LLM 不可用且 typed 硬项命中（覆盖/归因/矛盾）",
                                         "required_fix": "补 typed 硬项或重审",
                                         "evidence_id": None}],
                "missing_queries": [], "consistency_gate": gate,
                "coverage_summary": coverage,
                "final_instruction": "typed 硬项命中且 LLM 不可用，禁止交易"}
    # 审查不可用 ≠ 否决；只为可恢复的限流/后端故障提供独立于修订轮数的延迟重试提示。
    failure = _ab._last_llm_failure() or {}
    retryable = failure.get("kind") in ("rate_limit", "backend_unavailable", "circuit_open")
    retry_after = (max(_LLM_COOLDOWN, float(failure.get("retry_after_sec") or 0))
                   if retryable else None)
    return {"verdict": "hold", "severity": "critical",
            "reason": "llm_unavailable", "retryable": retryable,
            "retry_after_sec": retry_after, "degraded": degraded,
            "errors": pre_errors + [{"type": "missing_data",
                                     "claim": "审核模型不可用（超时/限流重试耗尽）",
                                     "reason": "api.yml llm.model 取不到或重试耗尽（审查不可用 ≠ 否决）",
                                     "required_fix": "服务端稍后重审，或人工复核",
                                     "evidence_id": None}],
            "missing_queries": [], "consistency_gate": gate,
            "coverage_summary": coverage,
            "final_instruction": "审查不可用：降级 hold（llm_unavailable），不装作结论有问题"}



def _review_invalid_json(degraded, pre_errors, gate, coverage):
    """审核输出解析失败 → blocked（fail-closed，不伪造）。"""
    return {"verdict": "blocked", "severity": "high",
            "reason": "invalid_json", "degraded": degraded,
            "errors": pre_errors + [{"type": "logic", "claim": "审核输出解析失败",
                                     "reason": "CorrectionAgent 未输出合法 JSON",
                                     "required_fix": "重审或人工复核",
                                     "evidence_id": None}],
            "missing_queries": [], "consistency_gate": gate,
            "coverage_summary": coverage,
            "final_instruction": "审核输出非法，禁止放行草稿（fail-closed）"}

__all__ = ['_review_missing_context', '_review_llm_unavailable', '_review_invalid_json']
