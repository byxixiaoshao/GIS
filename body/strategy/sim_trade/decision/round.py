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

from body.strategy.sim_trade.trade_config import load_trade_whitelist


from body.scheduler.agent_tree import TRADING_DECISION_PROMPT, _decision_signals
from body._shared.agent_base import _LLM_COOLDOWN, _eid
from .scores import _score_decision_consistency
from .gates import _open_gates
from .discipline import _enforce_decision_discipline, _compute_penalty_flags, _apply_reject_penalty
from .evidence import _build_evidence, _parse_trade_decision, _sim_route, ALL_AGENTS
from .graph import _extract_graph_keywords, _format_graph_lesson
from .attribution import _apply_position_sizing, _typed_attribution, _attribution_note
from .agent import CorrectionAgent


TRADEABLE_SYMBOLS = load_trade_whitelist()["symbols"]


DEFAULT_SIM_CTX = ("全球金融市场宏观监控（模拟盘决策）：原油 CL=F、布伦特 BZ=F、黄金 GC=F、"
                   "伦敦金 XAUUSD=X、美元指数、美股英伟达 NVDA、苹果 AAPL、"
                   "A股沪深300 510300、中证500 510500、黄金ETF 518880、"
                   "全球流动性、美联储政策、地缘风险、就业与通胀")


def run_sim_round(instruction, mode=None):
    """模拟交易一局的一步决策。子 Agent 情报 + 持仓只读总结 → 统一汇入 →
    LLM 输出结构化交易决策 → trade_engine typed code 落地（价格/保证金/净值/强平全确定性）
    → 记决策链 → 高压强平/达标判断。LLM 只提方向/标的/数量，不碰数值。
    """
    from body.strategy.sim_trade import trade_engine as te
    acc = te.get_active_account(mode or "high_pressure")
    if not acc:
        r = te.start_round(mode or "high_pressure")
        if r.get("status") != "ok":
            return {"status": "blocked", "reason": r.get("reason")}
        acc = te.get_account(r["account_id"])
    account_id = acc["id"]
    # 1) 子 Agent 情报 + 持仓只读总结（SimTradeAgent 必唤醒，仅只读）
    agents = _pkg()._sim_route(instruction)
    if "SimTradeAgent" not in [type(a).__name__ for a in agents]:
        agents.append(ALL_AGENTS["SimTradeAgent"]())
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(agents)) as ex:
        futs = {ex.submit(a.run, instruction or DEFAULT_SIM_CTX): a for a in agents}
        results = [f.result() for f in concurrent.futures.as_completed(futs)]
    # 证据总线（typed code，可追溯）：子 Agent 量化调用 + 逐条原始事件
    quant_calls = []
    for a in futs.values():
        quant_calls.extend(getattr(a, "quant_calls", []))
    evidence = _build_evidence(results, quant_calls)
    # 情报 + 军报 + 逐条事件证据：决策 LLM 可见来源/时间，摘要不再是唯一输入。
    intel_parts = []
    for r in results:
        intel_parts.append("- %s: %s" % (r.get("agent"),
                                          ce.sanitize_news(r.get("summary", ""))))
        intel_parts.append("  军报: %s" % json.dumps(r.get("report") or {},
                                                      ensure_ascii=False, default=str))
    event_rows = [e for e in evidence if e.get("event")]
    for e in event_rows[:80]:
        intel_parts.append("  事件证据: %s | %s | source=%s | time=%s | url=%s" % (
            e["evidence_id"], ce.sanitize_news(e.get("title", ""))[:180],
            ce.sanitize_news(e.get("source", ""))[:80], e.get("time") or "未知",
            e.get("url") or ""))
    intel = "\n".join(intel_parts)
    # 2) 账户只读现状（经 trade_engine 只读接口，非子 Agent 写路径）
    summary = te.account_summary(account_id)
    positions = te.position_detail(account_id)
    # 2b) 各市场开闭市状态（让决策 LLM 像真实市场一样“等开盘/换标的”）
    try:
        from body.core.crawler import market_clock as mkt
        mkt_rows = [{"market": r["market_label"], "session": r["session"], "label": r["label"],
                     "can_trade": r["allow"],
                     "next_open": r["next_open_label"]} for r in
                    mkt.market_status(list(TRADEABLE_SYMBOLS.keys()))]
    except Exception as e:
        log.warning("market_status for decision failed: %s", e)
        mkt_rows = []
    acct_ctx = json.dumps({"market_status": mkt_rows,
                           "summary": summary,
                           "positions": positions.get("positions", [])},
                          ensure_ascii=False, default=str)
    # 3) LLM 结构化交易决策（只提方向/标的/数量）
    symbols = "\n".join("  %s: %s" % (k, v) for k, v in TRADEABLE_SYMBOLS.items())
    mkt_txt = "\n".join("  %s: %s（%s）%s" % (r["market"], r["label"], r["session"],
                                             "· " + r["next_open"] if r.get("next_open") else "")
                        for r in mkt_rows) or "  未知（fail-open，正常交易）"
    # 3a) 历史血泪教训（图谱检索，typed code）：指令/情报/账户上下文提取关键词 → 检索 → 注入第五段
    try:
        from body.strategy.sim_trade import trade_engine as te
        kws = _pkg()._extract_graph_keywords([instruction, intel, acct_ctx])
        hit_graphs, hit_ids = [], set()
        for kw in kws[:6]:
            gr = (te.get_relevant_graphs(kw, limit=5).get("graphs") or [])
            for g in gr:
                if g["id"] not in hit_ids:
                    hit_ids.add(g["id"])
                    hit_graphs.append(g)
        hit_graphs = hit_graphs[:10]
        lesson_txt = _pkg()._format_graph_lesson(hit_graphs)
        te.log_event(account_id, "intel", {"graph_keywords": kws,
                                           "graph_ids": sorted(hit_ids),
                                           "note": "确定性编排决策前图谱检索（可追溯）"})
    except Exception as e:
        log.warning("图谱检索失败（降级为无教训段）: %s", e)
        kws, hit_ids, lesson_txt = [], set(), "（无历史图谱命中）"
    # 3b) 模型信号快照（typed code）：MC 分位 + liquidity_state + rule A/B/C + corr
    # 模型信号快照：dec 本地被 monkeypatch（model 场景）→ 用 dec；否则经 _at 动态
    # （degrades 场景 patch at._decision_signals，与后续 _get_at()._schedule_review_retry 引用方式一致）
    try:
        _ds = _pkg()._decision_signals
        if _ds is not _ORIG_DECISION_SIGNALS:
            signals = _ds()
        else:
            signals = _get_at()._decision_signals()
    except Exception as e:
        log.warning("决策信号快照失败: %s", e)
        signals = {"liquidity_state": None, "rules_triggered": [],
                   "corr_gold_nasdaq": None, "mc_gold": None,
                   "window_hours": 24, "degraded": ["%s" % type(e).__name__]}
    sig_txt = json.dumps(signals, ensure_ascii=False, default=str)
    sys_p = TRADING_DECISION_PROMPT % (mkt_txt, symbols, acct_ctx, intel, lesson_txt,
                                        sig_txt)
    user_p = "市场研判指令：%s\n请给出本步 JSON 交易决策。" % ce.sanitize_news(instruction)
    raw = _ab._chat(sys_p, user_p, max_tokens=4096)
    if raw is None:
        # 首席决策模型不可用时直接停止本轮交易链：明确记账、fail-closed hold；
        # 不再用另一条 LLM 审查调用伪装“决策已完成”。可恢复故障仅安排一次新鲜数据重跑。
        failure = _ab._last_llm_failure() or {}
        retryable = failure.get("kind") in (
            "rate_limit", "backend_unavailable", "circuit_open")
        retry_after = (max(_LLM_COOLDOWN, float(failure.get("retry_after_sec") or 0))
                       if retryable else None)
        decision_chain_status = "unavailable"
        decision = {"action": "hold", "reasoning":
                    "决策链不可用（模型服务暂不可用），本轮 fail-closed 观望"}
        consistency = {"score": None, "items": [], "status": "unavailable"}
        corr_chain = [{"round": 0, "verdict": "hold", "reason": "llm_unavailable",
                       "retryable": retryable, "retry_after_sec": retry_after,
                       "errors": [], "final_instruction": "首席决策模型不可用，禁止本轮开仓/平仓"}]
        retry_task = (_get_at()._schedule_review_retry(instruction, retry_after, "首席决策")
                      if retry_after else None)
        corr_chain[0]["retry_task"] = retry_task
        te.log_event(account_id, "intel", {"instruction": instruction,
                                           "agents": [r.get("agent") for r in results],
                                           "intel": intel[:2000]})
        te.log_event(account_id, "decision", {"status": "unavailable",
                                              "reason": failure.get("kind") or "llm_unavailable",
                                              "retry_after_sec": retry_after,
                                              "decision": decision,
                                              "signals": signals,
                                              "consistency": consistency})
        te.log_event(account_id, "correction", corr_chain[0])
    else:
        decision_chain_status = "complete"
        decision = _parse_trade_decision(raw)
        # 归因三键按决策标的重算（signals 默认黄金；决策非黄金时用决策标的自身，防资产错配）
        _sym = decision.get("symbol")
        if _sym and _sym.upper() not in ("GC=F", "XAUUSD=X", "XAU"):
            import tools as _tools
            for _k, _fn, _args in (("beta_alpha", "quant_beta_alpha", (_sym,)),
                                   ("event_timing", "quant_event_timing", (_sym, 72)),
                                   ("technical_volume", "quant_technical_volume", (_sym,))):
                try:
                    _r = json.loads(getattr(_tools, _fn)(*_args))
                    if isinstance(_r, dict) and _r.get("status") == "ok":
                        signals[_k] = (_r.get("event") if _fn == "quant_event_timing" else _r)
                    else:
                        signals[_k] = None
                        signals.setdefault("degraded", []).append(
                            "%s:%s" % (_k, (_r or {}).get("reason") or "not_ok"))
                except Exception as _e:
                    signals[_k] = None
                    signals.setdefault("degraded", []).append(
                        "%s:%s" % (_k, type(_e).__name__))
        consistency = _pkg()._score_decision_consistency(decision, signals)
        # H-5 typed 归因注入（非 LLM，确定性）：完整归因字典 + reasoning 追加归因摘要，
        # 供 CorrectionAgent 审 reasoning 可见完整归因（减少"归因不完整/缺 evidence_id"误判）
        try:
            _attr = _typed_attribution(signals)
            if _attr:
                decision["attribution"] = _attr
                _note = _attribution_note(_attr)
                if _note:
                    decision["reasoning"] = ((decision.get("reasoning") or "").rstrip()
                                             + "\n【typed 归因（typed code 计算，非 LLM）】" + _note).strip()
        except Exception as _e:
            log.warning("H-5 归因注入失败: %s", _e)
        te.log_event(account_id, "intel", {"instruction": instruction,
                                           "agents": [r.get("agent") for r in results],
                                           "intel": intel[:2000]})
        te.log_event(account_id, "decision", {"llm_raw": raw[:1000],
                                              "decision": decision,
                                              "signals": signals,
                                              "consistency": consistency})
        # 4) 提交前 typed 硬校验（决策 LLM 输出 reasoning 后、CorrectionAgent 审查前）
        decision, discipline_blocks = _enforce_decision_discipline(
            decision, signals, account_id)
        if discipline_blocks:
            te.log_event(account_id, "reject", {"reason": "hard_block_discipline",
                                                "hard_blocks": [b["type"] for b in discipline_blocks],
                                                "required_fix": [b.get("required_fix") for b in discipline_blocks]})
        # 4b) CorrectionAgent 独立复核（红队）：审查侧保持严格（discipline 不削弱）。
        decision, corr_chain = _correction_gate(
            instruction, decision, signals, results, positions, summary,
            account_id, evidence,
            (mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt))
        # 4c) 纪律拦截强制 hold（不可逆：审查 revise 不得绕过，落地前重新应用）。
        if discipline_blocks:
            decision = dict(decision)
            decision["action"] = "hold"
            decision["discipline_blocks"] = [b["type"] for b in discipline_blocks]
    # 5) 落地（typed code）：仅 open/close；hold/解析失败不交易
    act = decision.get("action")
    if act == "open":
        # P0+P1 硬门禁（typed code）：反向持仓 / 一致性 / 归因完整性 / 覆盖门槛
        gate = _open_gates(decision, signals, consistency, positions, results)
        for w in gate.get("warnings", []):
            te.log_event(account_id, "decision",
                         {"consistency_warning": True, "note": w})
        if gate.get("hold_reason"):
            te.log_event(account_id, "reject", {"reason": gate["hold_reason"],
                                                "symbol": decision.get("symbol"),
                                                "note": gate.get("warnings", [])})
            execution = {"status": "ok", "action": "hold",
                         "note": "覆盖不足（%s），该标的本步降级观望"
                                 % gate["hold_reason"]}
        elif gate.get("blocked"):
            _b = gate["blocked"]
            te.log_event(account_id, "reject", {"reason": _b.get("reason"),
                                                "symbol": decision.get("symbol"),
                                                "score": _b.get("score"),
                                                "note": _b.get("note")})
            execution = _b
        else:
            execution = None
        if execution is None:
            qty = decision.get("qty")
            try:
                qty = float(qty) if qty is not None else None
            except (TypeError, ValueError):
                qty = None
            sl_px, tp_px = decision.get("sl_price"), decision.get("tp_price")
            # T52 概率加权 sizing：决策未显式给 qty 时用模型信号（凯利+波动缩放+2%预算）
            if qty is None or qty <= 0:
                sized = _apply_position_sizing(decision, signals, account_id)
                decision = dict(decision)
                decision["sizing"] = sized
                if sized.get("status") == "ok" and sized.get("qty", 0) > 0:
                    qty = sized["qty"]
                    sl_px = sl_px if sl_px is not None else sized.get("sl_price")
                    tp_px = tp_px if tp_px is not None else sized.get("tp_price")
                    decision["qty"] = qty
            if qty is None or qty <= 0:
                execution = {"status": "blocked", "reason": "invalid_qty",
                             "note": "决策未给 qty 且模型 sizing 不可用"}
            else:
                execution = te.open_position(account_id, decision.get("symbol"),
                                             decision.get("side"), qty,
                                             sl_price=sl_px, tp_price=tp_px)
    elif act == "close":
        execution = te.close_position(account_id, symbol=decision.get("symbol"),
                                      side=decision.get("side"))
    else:
        execution = {"status": "ok", "action": "hold"}
    # 高压轨惩罚扣款（typed code；仅 high_pressure 生效，unlimited 跳过；flags 叠加封顶 3.0）。
    # flags 来源：correction verdict / no_evidence_id / counter_trend_no_sl_tp / low_consistency；
    # 被其他硬项拦截的仍计费（§5）。扣款明细写 trade_costs（可追溯）。
    _pflags = _compute_penalty_flags(decision, corr_chain, consistency, signals, results, execution)
    _pc = None
    if _pflags:
        # 每日上限 + 同一决策去重（只记一次；重复/超限 → skipped，不重复扣）
        _cap = te.penalty_daily_ok(account_id, te.PENALTY_BASE_COST, _pflags)
        if _cap.get("ok"):
            _pc = te.apply_cost(account_id, te.PENALTY_BASE_COST, flags=_pflags,
                                kind="penalty", reason="run_sim_round")
            _pc["flags"] = _pflags
        else:
            te.log_event(account_id, "reject", {"action": "penalty_skipped",
                                                "reason": _cap.get("reason"),
                                                "flags": _pflags})
            _pc = {"status": "skipped", "reason": _cap.get("reason"), "flags": _pflags}
    else:
        # 未成交/被拦截：不扣余额，只降 credit + 冷却（拒单副作用）
        _rjp = _apply_reject_penalty(account_id, decision, execution, corr_chain, consistency)
        if _rjp:
            te.log_event(account_id, "reject", _rjp)
    te.log_event(account_id, "mcp_call", {"step": "execution",
                                          "decision": decision, "result": execution,
                                          "penalty": _pc})
    return {"status": "ok", "account_id": account_id, "mode": acc["mode"],
            "decision_chain_status": decision_chain_status,
            "decision": decision, "execution": execution,
            "correction": corr_chain,
            "penalty": _pc,
            "account": te.account_summary(account_id),
            "agents_used": [r.get("agent") for r in results]}



def _correction_gate(instruction, decision, signals, results, positions,
                     summary, account_id, evidence, prompt_args):
    """CorrectionAgent 审核循环：首审+一次修订复审，仍 revise 则 fail-closed hold。

    pass → 原样返回（随后进 _open_gates typed 门禁 + trade_engine）；
    blocked/hold → 强制 hold；每轮可执行白名单只读补查并回灌证据及重写上下文。
    wake_cancel 仍可提前终止审查。
    返回 (final_decision, review_chain)。
    """
    from body.strategy.sim_trade import trade_engine as te
    corr = CorrectionAgent()
    review_chain = []
    d = dict(decision)
    evidence = list(evidence or [])
    wake_id = _get_at()._review_wake(account_id, "交易审查")
    rnd = 0
    max_rounds = 2
    while rnd < max_rounds:
        rnd += 1
        # 手动终止：用户 wake_cancel 对应唤醒任务 → 终止无限重试（fail-closed 返回 hold）
        if _get_at()._review_aborted(wake_id):
            te.log_event(account_id, "reject", {"reason": "review_aborted", "round": rnd})
            return {"action": "hold",
                    "reasoning": "审查被手动终止（wake_cancel），强制观望",
                    "correction": None}, review_chain
        ctx = {"draft": "", "evidence": evidence, "sub_reports": results,
               "decision": d, "signals": signals, "positions": positions,
               "account": summary, "as_of": None, "market_closed": None,
               "instruction": instruction}
        rev = corr.review(ctx)
        review_chain.append({"round": rnd, "verdict": rev.get("verdict"),
                             "severity": rev.get("severity"),
                             "reason": rev.get("reason"),
                             "retryable": rev.get("retryable", False),
                             "retry_after_sec": rev.get("retry_after_sec"),
                             "errors": rev.get("errors", []),
                             "consistency_gate": rev.get("consistency_gate")})
        te.log_event(account_id, "correction", {"round": rnd,
                                                 "verdict": rev.get("verdict"),
                                                 "severity": rev.get("severity"),
                                                 "errors": rev.get("errors", []),
                                                 "missing_queries": rev.get("missing_queries", [])})
        # 只读补查（白名单工具）；结果仅记录，不伪造
        mq_res = corr.run_missing_queries(rev.get("missing_queries") or [])
        if mq_res:
            # 补查结果回灌证据总线和下一轮重写上下文，不只写日志。
            for item in mq_res:
                payload = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
                evidence.append({"evidence_id": _eid("supp", item.get("tool"), payload),
                                 "agent": "CorrectionAgent", "tool": item.get("tool"),
                                 "status": item.get("status"),
                                 "value": item.get("result"), "reason": item.get("reason"),
                                 # ② 补查可追溯：带 evidence_id + as_of（由白名单工具返回）
                                 "as_of": item.get("as_of"),
                                 "deterministic": True})
            mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt = prompt_args
            intel += "\n审查补查结果（可引用证据总线 ID）：\n" + json.dumps(
                evidence[-len(mq_res):], ensure_ascii=False, default=str)
            prompt_args = (mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt)
            te.log_event(account_id, "correction", {"round": rnd, "supplemental": mq_res})
        verdict = rev.get("verdict")
        if verdict == "pass":
            # ④ 审查出结果：除 fire_wake 外，再 register_wake「审查结果处理」唤醒（工具端 Agent 查 wake_due 处理）
            _get_at()._review_done(wake_id, result_instruction=(
                "交易审查通过（verdict=pass，round=%d）：CorrectionAgent 已放行，决策进入一致性门禁与 trade_engine。"
                "可查 sim_trade(action='summary') 或账本核对执行结果。" % rnd))
            return d, review_chain
        if verdict == "blocked":
            _get_at()._review_done(wake_id, result_instruction=(
                "交易审查 blocked（verdict=blocked，round=%d）：CorrectionAgent 禁止交易动作，已强制 hold。"
                "修正要求：%s。可查 sim_trade(action='sim_round_status') 或账本核对。"
                % (rnd, rev.get("final_instruction") or "见审查链 errors")))
            te.log_event(account_id, "reject", {"reason": "correction_blocked",
                                                "round": rnd,
                                                "errors": rev.get("errors", [])})
            return {"action": "hold", "reasoning": "CorrectionAgent blocked：禁止交易动作",
                    "correction": rev.get("final_instruction")}, review_chain
        if verdict == "hold":
            # 限流只暂缓当前交易；保持 hold，并安排一次延迟唤醒重跑全新情报/决策审查。
            # ④ 注：hold 非「正常出结果」，由下方 retry 唤醒通知，不再重复建结果唤醒。
            _get_at()._review_done(wake_id)
            retry_after = rev.get("retry_after_sec") if rev.get("retryable") else None
            retry_task = None
            if retry_after:
                try:
                    retry_task = te.register_wake(
                        instruction=("CorrectionAgent 遇到暂时限流/后端不可用，当前动作已安全降级 hold。"
                                     "请重新运行 sim_trade(action='sim_round_step') 获取新鲜情报后完整重审；"
                                     "这次是一次延迟补审任务，不沿用旧价格。"),
                        in_seconds=max(60, min(86400, int(retry_after))),
                        title="交易审查限流后补审", trigger_type="time")
                except Exception as e:
                    log.warning("注册限流后补审唤醒失败: %s", type(e).__name__)
            return {"action": "hold",
                    "reasoning": "CorrectionAgent 审查暂不可用（llm_unavailable），当前降级观望%s" %
                                ("；已安排一次延迟补审" if retry_task else "；请稍后手动重审"),
                    "correction": rev.get("final_instruction"),
                    "retry_after_sec": retry_after,
                    "retry_task": retry_task}, review_chain
        # revise → 最多一次重写；第二轮仍 revise 时 fail-closed hold。
        if rnd >= max_rounds:
            _get_at()._review_done(wake_id, result_instruction=(
                "交易审查两轮后仍 revise（verdict=revise，round=%d）：已降级观望（fail-closed）。"
                "查 log_event('correction') 核对修正要求，补数据后重跑。" % rnd))
            te.log_event(account_id, "reject", {"reason": "correction_revision_limit",
                                                "round": rnd,
                                                "errors": rev.get("errors", [])})
            return {"action": "hold", "reasoning": "CorrectionAgent 两轮后仍要求修订，降级观望",
                    "correction": rev.get("final_instruction")}, review_chain
        d = _pkg()._rewrite_decision(instruction, prompt_args, d, rev, account_id)



def _rewrite_decision(instruction, prompt_args, decision, review, account_id):
    """主 Agent 按 CorrectionAgent 修正要求重写交易决策（每次审查最多调用一次）。"""
    mkt_txt, symbols, acct_ctx, intel, lesson_txt, sig_txt = prompt_args
    fix_txt = json.dumps(review.get("errors") or [], ensure_ascii=False)
    sys_p = TRADING_DECISION_PROMPT % (mkt_txt, symbols, acct_ctx, intel, lesson_txt,
                                        sig_txt)
    user_p = ("市场研判指令：%s\n前一版决策：%s\n独立审计官修正要求（必须修正）：%s\n"
              "请重写 JSON 交易决策（只提方向/标的/数量，禁止编造数值）。" % (
                  ce.sanitize_news(instruction),
                  json.dumps(decision, ensure_ascii=False, default=str),
                  fix_txt))
    raw = _ab._chat(sys_p, user_p, max_tokens=4096)
    return _parse_trade_decision(raw)



def _pkg():
    """经包查找：测试 monkeypatch dec.X 时，调用点读包属性而非模块级名。"""
    import body.strategy.sim_trade.decision as _d
    return _d


_at = None  # 惰性（打破 decision↔agent_tree 循环导入）


def _get_at():
    """惰性获取 agent_tree（循环导入防护：agent_tree 模块级 import decision）。"""
    global _at
    if _at is None:
        from body.scheduler import agent_tree as _at_mod
        _at = _at_mod
    return _at


_ORIG_DECISION_SIGNALS = _decision_signals

__all__ = ['TRADEABLE_SYMBOLS', 'DEFAULT_SIM_CTX', '_get_at', '_at', '_ORIG_DECISION_SIGNALS', 'run_sim_round', '_correction_gate', '_rewrite_decision', '_decision_signals']
