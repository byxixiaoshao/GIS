"""mcp.py — 模拟交易域 MCP 工具（sim_trade, correction_review, correction_review_status, mcp_save_experience_graph, mcp_get_relevant_graphs）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _te, _trade_envelope


def sim_trade(action: Literal["open", "close", "summary", "detail", "sim_round_step", "sim_round_status",
                             "wake_soon", "wake_condition", "wake_fire", "wake_list",
                             "wake_due", "wake_cancel", "wake_relaunch",
                             "unfreeze", "debt", "apply_cost"],
              mode: str = "high_pressure",
              symbol: Optional[str] = None, side: Optional[str] = None,
              qty: Optional[float] = None, leverage: Optional[int] = None,
              profit_target_ratio: Optional[float] = None,
              sl_price: Optional[float] = None, tp_price: Optional[float] = None,
              position_id: Optional[int] = None, close_all: bool = False,
              instruction: Optional[str] = None,
              in_seconds: Optional[float] = None, trigger_at: str = "",
              condition: str = "", title: str = "",
              poll_interval: int = 60, timeout_sec: int = 0, timeout_action: str = "silent",
              status: str = "pending", task_id: Optional[str] = None,
              review_json: Optional[str] = None, amount: Optional[float] = None,
              flags: Optional[str] = None, kind: str = "penalty", reason: str = "") -> dict:
    """模拟盘统一入口（双轨制，确定性非 LLM）：复用 monitor/trade_engine.py，与 WebUI /sim-trade、agent_tree 决策层同源。

    action：
      open            开仓（symbol/side/qty/mode/leverage/profit_target_ratio）
      close           平仓（position_id 或 symbol+side，或 close_all=True 全平；mode）
      summary         当前活跃账户概览（只读，mode）
      detail          当前活跃账户详细持仓（只读，mode）
      sim_round_step  异步提交一步模拟交易决策（立即返回 pending+task_id；确定性编排唯一决策者）
      sim_round_status  轮询 sim_round_step（task_id；done 时 result 含决策/审查/执行结果）
      wake_soon       设定一次性唤醒任务（instruction + in_seconds/trigger_at/condition/title）
      wake_condition  设定监控条件一次性唤醒任务（condition/instruction/poll_interval/timeout_sec/timeout_action/title）
      wake_fire       标记唤醒任务已触发（task_id）
      wake_list       列出唤醒任务（status: pending|fired|cancelled，空=全部）
      wake_due        列出已到触发时间且仍 pending 的一次性唤醒任务
      wake_cancel     取消未触发的一次性唤醒任务（task_id）
      wake_relaunch   为 pending 任务重新生成后台恢复命令（服务端重启后 AI 一键恢复，task_id）
      unfreeze        人工解冻（review_json：含 review_verdict/debt_plan；非法 → blocked）
      debt            当前活跃账户债务/冻结快照（只读，mode）
      apply_cost      统一扣款（amount + flags，仅测试/诊断用；typed code 确定性计算）

    仅模拟盘，无真实资金。价格取不到 → blocked no_quote（fail-closed）；无活跃账户 → blocked no_active_account。
    """
    if action == "wake_condition":
        import json as _json
        try:
            cond = _json.loads(condition) if isinstance(condition, str) and condition else None
        except Exception as e:
            return {"status": "blocked", "reason": "invalid_condition", "detail": str(e)[:120]}
        condition = cond
    return _trade_envelope(ce.fetch_trade(
        action, mode=mode, symbol=symbol, side=side, qty=qty, leverage=leverage,
        profit_target_ratio=profit_target_ratio, sl_price=sl_price, tp_price=tp_price,
        position_id=position_id, close_all=close_all,
        instruction=instruction, in_seconds=(float(in_seconds) if in_seconds else None),
        trigger_at=trigger_at or None, condition=condition or None, title=title or None,
        poll_interval=int(poll_interval), timeout_sec=int(timeout_sec), timeout_action=timeout_action or "silent",
        status=status or "", task_id=task_id,
        review_json=review_json, amount=amount, flags=flags, kind=kind or "penalty", reason=reason or ""))


def correction_review(instruction: str = "",
                      draft_report: str = "",
                      draft: str = "",
                      decision: str = "",
                      sub_agent_reports: Optional[list] = None,
                      evidence_index: Optional[list] = None,
                      positions: Optional[dict] = None,
                      signals: Optional[dict] = None,
                      account_snapshot: Optional[dict] = None,
                      symbol: Optional[str] = None, side: Optional[str] = None,
                      qty: Optional[float] = None,
                      as_of: str = "", market_closed: bool = False) -> dict:
    """审查 Agent（CorrectionAgent / 独立审计官）：对草稿报告或拟执行交易决策做红队复核（**异步**）。

    **异步返回**：立即返回 `{"status":"pending","task_id":"cr_xxx"}`，LLM 审查在后台线程执行
    （服务端 _chat timeout=60s + 限流/超时指数退避重试），**不阻塞调用方**（彻底避开客户端超时）。
    用 `correction_review_status(task_id)` 轮询结果（status: pending → done / error）。

    只读，不落地交易、不改 trade_engine、不覆盖主报告。done 时 `result` 为严格 JSON：
    verdict=pass|revise|blocked|hold + errors[]/missing_queries[]/consistency_gate/coverage_summary/final_instruction。
    hold = 审查不可用（LLM 超时/限流重试耗尽）→ 降级 hold + reason=llm_unavailable（审查不可用 ≠ 否决）；
    typed 硬项（覆盖/归因/矛盾）命中且 LLM 不可用 → blocked（结论确有问题）。
    模型：走 api.yml llm.model（默认 lite）；核心上下文缺失 → blocked(missing_context)；增强缺失 → degraded。
    instruction=审查对象（问题/标的/情景）；draft_report=待审草稿正文（保留 draft 别名，向后兼容）；
    decision=拟执行决策 JSON 字符串（或仅传 symbol/side/qty 构造简单决策）；
    sub_agent_reports/evidence_index/positions/signals/account_snapshot 透传（不提供 → degraded，仍可审）；
    signals=typed 信号字典（beta_alpha/event_timing/technical_volume/liquidity_state/real_rate/corr_gold_nasdaq/mc_gold 等，供归因与宏观检查）；
    as_of/market_closed 供时间对齐与盘况判定。
    """
    d = ce.fetch_trade("correction_review",
                       instruction=instruction or None,
                       draft_report=draft_report or None, draft=draft or None,
                       decision=decision or None,
                       sub_agent_reports=sub_agent_reports,
                       evidence_index=evidence_index,
                       positions=positions, signals=signals,
                       account_snapshot=account_snapshot,
                       symbol=symbol, side=side, qty=qty,
                       as_of=as_of or None, market_closed=market_closed)
    return _trade_envelope(d)


def correction_review_status(task_id: str) -> dict:
    """查询异步审查任务状态（轮询 `correction_review` 返回的 task_id）。

    status: pending（LLM 后台运行中）→ done（result 含 verdict=pass|revise|blocked|hold +
    errors/consistency_gate/coverage_summary/final_instruction）/ error（LLM 调用异常）。
    任务存服务端内存，进程重启后失效（不持久化，不伪造旧结果）；未知 task_id → blocked(unknown_task)。
    """
    d = ce.fetch_trade("correction_review_status", task_id=task_id)
    return _trade_envelope(d)


def mcp_save_experience_graph(event_title: str, graph_json: str) -> dict:
    """保存经验微图（模拟盘复盘因果链图谱，写入 trade.db 的 experience_graphs 表）。

    event_title: 事件标题，如「美国9月核心CPI超预期」。
    graph_json: 标准 JSON 字符串，必须含 trigger_event / transmission_chain
      （非空列表，每项含 node/relation/target）/ core_lesson，可选 is_hard_rule。
    非法 JSON 或结构不符 → blocked invalid_graph:<原因>（不写入、不静默，fail-closed）。
    仅模拟盘复盘 / ReflectionAgent / 决策链调用，不构成真实投资建议。
    """
    return _trade_envelope(_te().save_experience_graph(event_title, graph_json))


def mcp_get_relevant_graphs(keyword: str, limit: int = 10) -> dict:
    """按关键词检索经验微图（大小写不敏感，event_title / graph_json LIKE 匹配）。

    keyword: 必填；空 → blocked invalid_keyword。无命中 → graphs 为空数组（不编造图谱）。
    返回按 created_at 倒序的 [{id, event_title, graph_json, created_at}]。
    """
    return _trade_envelope(_te().get_relevant_graphs(keyword, limit))


def register_mcp(mcp):
    """向 FastMCP 实例注册 模拟交易域 的 5 个 MCP 工具。"""
    for _fn in (sim_trade, correction_review, correction_review_status, mcp_save_experience_graph, mcp_get_relevant_graphs):
        mcp.tool()(_fn)
    return 5
