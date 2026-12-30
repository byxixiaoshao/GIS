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

from body.scheduler.agent_tree import CORRECTION_PROMPT, _CORRECTION_TOOL_WHITELIST, _DIRECTION_SIDE
from .gates import (_precheck_coverage, _precheck_attribution, _precheck_unverified,
    _precheck_macro_signals, _precheck_sl_tp, _gate_attribution, _gate_contradiction)
from .review import _review_missing_context, _review_llm_unavailable, _review_invalid_json
from .discipline import _extract_as_of


class CorrectionAgent:
    """修正/审计 Agent（红队，独立审计官）：对主 Agent 草稿做独立复核。

    权限：可只读调用子 Agent/查询工具补查（_CORRECTION_TOOL_WHITELIST）；
    禁止下单、禁止改 trade_engine、禁止替主 Agent 重写整篇报告。
    输出 verdict=pass|revise|blocked + errors/missing_queries/consistency_gate/coverage_summary。
    model_role=decision（强模型，禁止 flash-lite）；LLM 不可用/输出非法 → verdict=blocked（fail-closed）。
    """

    name = "CorrectionAgent"
    role = "独立审计官"

    def review(self, ctx):
        """ctx 含：draft / evidence / sub_reports / decision / signals / positions /
        account / as_of / market_closed / instruction / allow_empty_context。
        返回 verdict 结构（严格 JSON）。"""
        # typed fail-closed：核心上下文缺失 → blocked（Q2）；增强缺失 → degraded（仍可审）
        draft = ctx.get("draft") or ""
        decision = ctx.get("decision") or {}
        degraded = [k for k in ("sub_reports", "evidence", "positions", "account")
                    if not ctx.get(k)]
        missing = []
        if not (draft if isinstance(draft, str) else str(draft)).strip() and not decision:
            missing = ["draft", "decision"]
        elif not (ctx.get("sub_reports") or []) and not (ctx.get("evidence") or []):
            if not ctx.get("allow_empty_context"):
                missing = ["sub_reports", "evidence"]
        if missing:
            return _review_missing_context(degraded, missing)
        coverage = self._coverage_summary(ctx.get("sub_reports") or [])
        pre_errors, force = self._precheck(ctx, coverage)
        gate, gate_errors, gate_force = self._gate(ctx)
        pre_errors = pre_errors + gate_errors
        force = force or gate_force
        payload = self._payload(ctx, coverage, pre_errors, gate)
        # 审查是深度推理任务：max_tokens 要给足（推理模型先耗 reasoning_tokens，额度不够会
        # content=None/finish=length），单次超时 180s；审查在后台线程跑，不阻塞调用方。
        text = _ab._chat(CORRECTION_PROMPT % payload,
                     "请严格按【输出格式】输出你的 JSON 判定（只输出 JSON，不要其他文字）。",
                     max_tokens=9000, timeout=180)
        if not text:
            return _review_llm_unavailable(force, degraded, pre_errors, gate, coverage)
        try:
            parsed = self._parse_verdict(text)
        except Exception:
            parsed = None
        if not parsed:
            return _review_invalid_json(degraded, pre_errors, gate, coverage)
        parsed["coverage_summary"] = coverage
        parsed["errors"] = self._merge_errors(parsed.get("errors") or [], pre_errors)
        if not parsed.get("consistency_gate"):
            parsed["consistency_gate"] = gate
        if degraded:
            parsed["degraded"] = degraded
        # typed 硬项（覆盖/归因/矛盾）不可被 LLM 放行 → 强制 blocked
        if force:
            parsed["verdict"] = "blocked"
            parsed.setdefault("severity", "high")
            parsed["final_instruction"] = "typed 硬项拦截（覆盖/归因/矛盾），禁止交易"
        return parsed

    @staticmethod
    def _coverage_summary(sub_reports):
        """typed code：子 Agent 覆盖率汇总（非 LLM）。"""
        out = []
        for r in sub_reports or []:
            rep = r.get("report") or {}
            out.append({"agent": r.get("agent"), "covered": rep.get("covered", 0),
                        "total": rep.get("total", 0), "blocked": rep.get("blocked", [])})
        return out

    def _precheck(self, ctx, coverage):
        """typed 硬项预检：覆盖率 <0.5（负责标的 Agent）、主因缺归因三键、
        未核实数字（unverified）、宏观归因缺 signals、SL/TP 距离校验。

        返回 (errors, force_blocked)。force_blocked=True 时 LLM 不得放行。"""
        decision = ctx.get("decision") or {}
        sym = decision.get("symbol")
        draft = ctx.get("draft") or ""
        reasoning = decision.get("reasoning") or ""
        errors, force = _precheck_coverage(decision, coverage)
        errors = errors + _precheck_attribution(decision, ctx)
        errors = errors + _precheck_unverified(draft)
        text = reasoning + " " + (draft if isinstance(draft, str) else str(draft))
        errors = errors + _precheck_macro_signals(text, ctx)
        errors = errors + _precheck_sl_tp(decision, sym, self._check_sl_tp_distance)
        return errors, force

    @staticmethod
    def _check_sl_tp_distance(decision, sym, pv, label, k=1.5):
        """SL/TP 距离校验：|pv - price|/price >= K×vol（vol 来自 quant_asset_volatility，typed）。

        行情/波动率取不到 → None（跳过，不误报）。"""
        if not sym:
            return None
        try:
            res = json.loads(tools.quant_asset_volatility(sym, window=120))
            if res.get("status") != "ok" or res.get("volatility") is None:
                return None
            vol = float(res["volatility"])
            closes = tools._asset_hist_closes(sym, 5)
            price = float(closes[-1])
            if price <= 0 or vol <= 0:
                return None
            dist = abs(pv - price) / price
            if dist < k * vol:
                return {"type": "sl_tp_unverified",
                        "claim": "%s=%s 距现价 %.4f" % (label, pv, dist),
                        "reason": "SL/TP 距离低于波动率量级（<%s×vol=%.4f），非 typed 计算"
                                 % (k, k * vol),
                        "required_fix": "SL/TP 须 ≥ %s×波动率，或给出 typed 计算依据" % k,
                        "evidence_id": None}
            return None
        except Exception:
            return None

    @staticmethod
    def _gate(ctx):
        """typed code 一致性门：action/direction 归一化 + 归因方向 typed 提取 + 矛盾拦截。

        返回 (gate, errors, force)。side 由 direction 派生（LLM 填错 → side_mismatch 并归一化）；
        归因方向由子 Agent report.direction 优先，否则 MC 上涨概率 typed 派生；矛盾 typed 拦截。
        """
        d = ctx.get("decision") or {}
        errors = []
        act = d.get("action")
        side = d.get("side")
        direction = d.get("direction")
        if direction in _DIRECTION_SIDE:
            derived = _DIRECTION_SIDE[direction]
            if side and side != derived:
                errors.append({"type": "side_mismatch",
                               "claim": "LLM 填 side=%s 与 direction=%s 冲突" % (side, direction),
                               "reason": "side 与 direction 派生不一致",
                               "required_fix": "按 direction 派生 side 或改 direction",
                               "evidence_id": None})
            d["side"] = derived      # typed code 归一化，禁止 LLM 错误 side 进决策
            action_direction = direction
        else:
            if act == "open":
                action_direction = ("open_long" if side == "buy"
                                    else ("open_short" if side == "sell" else "open"))
            elif act == "close":
                action_direction = "close"
            elif act == "hold":
                action_direction = "hold"
            else:
                action_direction = None
        attribution = _gate_attribution(ctx)
        contra_errors, force = _gate_contradiction(attribution, action_direction, ctx)
        errors = errors + contra_errors
        return {"attribution_direction": attribution,
                "action_direction": action_direction,
                "consistent": not force,
                "note": "action/attribution 方向均由 typed code 派生；LLM 只判定一致性"}, errors, force

    @staticmethod
    def _merge_errors(llm_errors, typed_errors):
        """合并 LLM 与 typed 预检 errors（去重，typed 在前）。"""
        seen = set()
        out = []
        for e in typed_errors + llm_errors:
            key = (e.get("type"), e.get("claim"))
            if key not in seen:
                seen.add(key)
                out.append(e)
        return out

    @staticmethod
    def _parse_verdict(text):
        """解析审查 JSON：取 {...} 片段且 verdict∈(pass/revise/blocked)，非法抛 ValueError。"""
        s, e = text.find("{"), text.rfind("}")
        if s == -1 or e <= s:
            raise ValueError("no json")
        d = json.loads(text[s:e + 1])
        if d.get("verdict") not in ("pass", "revise", "blocked"):
            raise ValueError("bad verdict")
        return d

    @staticmethod
    def _payload(ctx, coverage, pre_errors, gate):
        """构造审查材料（草稿 + 证据 + 子 Agent 军报 + 决策 + 持仓 + as_of/market_closed）。"""
        draft = ctx.get("draft") or ""
        ev = ctx.get("evidence") or []
        def _ev_value(e):
            """证据值转字符串（dict 转 JSON，截 1200 字符）。"""
            v = e.get("value")
            if isinstance(v, dict):
                return json.dumps(v, ensure_ascii=False, default=str)[:1200]
            return str(v)[:1200]
        def _ev_line(e):
            """证据格式化一行（事件/数值两型）。"""
            if e.get("event"):
                return "- %s [事件/%s] %s | source=%s | time=%s | url=%s | status=%s" % (
                    e.get("evidence_id"), e.get("agent"), e.get("title", ""),
                    e.get("source") or "缺失", e.get("time") or "缺失",
                    e.get("url") or "", e.get("status") or "ok")
            return "- %s [%s/%s] status=%s value=%s as_of=%s" % (
                e.get("evidence_id"), e.get("agent"), e.get("tool") or "",
                e.get("status"), _ev_value(e), e.get("as_of") or "")
        ev_idx = "\n".join(_ev_line(e) for e in ev[:80])
        subs = "\n".join("- %s: 军报 %s" % (r.get("agent"), json.dumps(r.get("report") or {},
                                                                          ensure_ascii=False))
                          for r in (ctx.get("sub_reports") or []))
        d = ctx.get("decision") or {}
        pos = ctx.get("positions") or {}
        acc = ctx.get("account") or {}
        mkt = ctx.get("market_closed")
        as_of = ctx.get("as_of") or ""
        return json.dumps({
            "instruction": ctx.get("instruction") or "",
            "draft_report": (draft if isinstance(draft, str) else json.dumps(draft, ensure_ascii=False, default=str))[:4000],
            "decision": d, "signals": ctx.get("signals") or {},
            "positions": pos, "account": acc, "as_of": as_of, "market_closed": mkt,
            "evidence_index": ev_idx, "sub_agent_reports": subs,
            "precheck_errors": pre_errors, "consistency_gate": gate},
            ensure_ascii=False, default=str)

    def run_missing_queries(self, missing_queries):
        """按 missing_queries 做只读工具补查（typed code，白名单内；Agent 类仅记录不执行）。

        返回 [{tool, status, result|reason}]；补查结果需带 as_of（由 tools 返回）。"""
        out = []
        for q in missing_queries or []:
            if not isinstance(q, dict):
                out.append({"tool": str(q)[:120], "status": "blocked",
                            "reason": "补查必须使用 {tool, asset, ...} 对象结构"})
                continue
            tool = q.get("tool")
            spec = _CORRECTION_TOOL_WHITELIST.get(tool)
            if not spec:
                out.append({"tool": str(tool)[:120], "status": "blocked",
                            "reason": "非只读白名单或未知工具（禁止越权补查）"})
                continue
            required, allowed_kw = spec
            absent = [name for name in required if q.get(name) is None]
            if absent:
                out.append({"tool": tool, "status": "blocked",
                            "reason": "缺必需参数：" + ",".join(absent)})
                continue
            try:
                args = [q[a] for a in required]
                kw = {k: q[k] for k in allowed_kw if q.get(k) is not None}
                fn = getattr(tools, tool)
                res = fn(*args, **kw)
                value = json.loads(res) if isinstance(res, str) else res
                failed = isinstance(value, dict) and value.get("status") == "blocked"
                out.append({"tool": tool, "status": "blocked" if failed else "ok",
                            "result": value,
                            "reason": value.get("reason") if failed else None,
                            # ② 补查可追溯：as_of 取工具返回（as_of/date/timestamp/last_date）；
                            # 无则回退当前取数时间（查询即本次执行，非伪造），保证每条补查带 as_of。
                            "as_of": (_extract_as_of(value)
                                      or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))})
            except Exception as e:
                out.append({"tool": tool, "status": "blocked",
                            "reason": "%s" % type(e).__name__})
        return out

__all__ = ['CorrectionAgent']
