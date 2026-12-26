"""通用审查框架（跨域基础设施，S1 共享层下沉）。

从 finance_macro/core_engine.py 迁移：CorrectionAgent 审查任务的状态容器、
异步提交、延迟补审（429/后端暂不可用最多一次）、完成自动预建唤醒。

关键解耦：本模块**不 import agent_tree / trade_engine**（否则 core_engine ↔
monitor 运行时循环依赖）。审查执行器与唤醒注册通过 set_review_runner /
set_wake_register 注入，由启动方（mcp_server / webapp）在 import 时设置。

对外接口：
    build_review_ctx(kw)      从 MCP 参数构造审查 ctx
    submit_review(ctx)        提交后台审查，立即返回 task_id
    get_review(task_id)       轮询审查状态
    set_review_runner(fn)     注入审查执行器 fn(ctx)->dict（如 lambda c: CorrectionAgent().review(c)）
    set_wake_register(fn)     注入唤醒注册 fn(**kw)（如 register_wake）
    get_review_runner/get_wake_register

行为约定：runner 未注入 → 返回 hold(review_runner_unavailable)（fail-closed，不伪造）；
wake_register 未注入 → 降级（AI 可轮询 correction_review_status），不阻塞、不抛错。
"""
import datetime
import json
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("_shared.review_framework")

# ---- 审查任务状态（进程内，非持久化；重启后 unknown_task） ----
_REVIEW_TASKS = {}          # task_id -> {status, result, error, created_at}
_REVIEW_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="corr-review")
_review_lock = threading.Lock()

# ---- 依赖注入（清循环依赖：core_engine 不再 import agent_tree/trade_engine） ----
_review_runner = None
_wake_register = None


def set_review_runner(fn):
    global _review_runner
    _review_runner = fn


def get_review_runner():
    return _review_runner


def set_wake_register(fn):
    global _wake_register
    _wake_register = fn


def get_wake_register():
    return _wake_register


def build_review_ctx(kw):
    """从 MCP 参数构造审查 ctx（decision 解析 + 上下文透传，不硬编码空）。"""
    decision = kw.get("decision")
    if isinstance(decision, str) and decision:
        try:
            decision = json.loads(decision)
        except Exception:
            decision = None
    elif kw.get("symbol"):
        decision = {"action": kw.get("action") or "hold", "symbol": kw.get("symbol"),
                    "side": kw.get("side"), "qty": kw.get("qty")}
    else:
        decision = decision or {}
    if not isinstance(decision, dict):
        return {"_invalid": {"status": "blocked", "reason": "invalid_decision",
                             "detail": "decision 需为 JSON 对象字符串"}}
    return {"draft": kw.get("draft_report") or kw.get("draft") or "",
            "evidence": kw.get("evidence_index") or [],
            "sub_reports": kw.get("sub_agent_reports") or [],
            "decision": decision,
            "signals": kw.get("signals") or {},
            "positions": kw.get("positions") or {"positions": []},
            "account": kw.get("account_snapshot") or {},
            "as_of": kw.get("as_of") or None,
            "market_closed": bool(kw.get("market_closed")),
            "instruction": kw.get("instruction") or ""}


def submit_review(ctx):
    """后台审查；语义修订轮数独立于 transport retry，429/后端暂不可用最多延迟补审一次。"""
    tid = "cr_" + uuid.uuid4().hex[:12]
    with _review_lock:
        _REVIEW_TASKS[tid] = {"status": "pending", "result": None, "error": None,
                              "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    def _run(attempt=0):
        """异步执行审查 runner；LLM 不可用可延迟补审一次；最终写回 result 并触发唤醒。"""
        verdict = "done"
        try:
            runner = get_review_runner()
            if runner is None:
                # fail-closed：无注入执行器时返回 hold，不伪造审查结论。
                res = {"verdict": "hold", "reason": "review_runner_unavailable",
                       "retryable": False,
                       "error": "review runner not injected (startup must set_review_runner)"}
            else:
                res = runner(ctx)
            if (attempt == 0 and isinstance(res, dict)
                    and res.get("verdict") == "hold" and res.get("reason") == "llm_unavailable"
                    and res.get("retryable")):
                # 延迟补审不计入语义修订轮数；只安排一次，当前业务结论保持 hold。
                delay = max(60.0, min(86400.0, float(res.get("retry_after_sec") or 60.0)))
                retry_at = datetime.datetime.now() + datetime.timedelta(seconds=delay)
                with _review_lock:
                    t = _REVIEW_TASKS.get(tid)
                    if t:
                        t.update({"status": "pending", "retry_count": 1,
                                  "retry_at": retry_at.strftime("%Y-%m-%d %H:%M:%S"),
                                  "retry_reason": "llm_rate_limit_or_backend_unavailable",
                                  "last_result": res})
                timer = threading.Timer(delay, _run, args=(1,))
                timer.daemon = True
                timer.start()
                log.info("correction_review task %s 暂不可用；%0.0fs 后补审一次", tid, delay)
                return
            with _review_lock:
                t = _REVIEW_TASKS.get(tid)
                if t:
                    t.update({"status": "done", "result": res,
                              "retry_count": attempt})
            verdict = res.get("verdict", "done") if isinstance(res, dict) else "done"
        except Exception as e:
            log.warning("correction_review task %s 失败: %s", tid, type(e).__name__)
            verdict = "error"
            with _review_lock:
                t = _REVIEW_TASKS.get(tid)
                if t:
                    t.update({"status": "error", "error": type(e).__name__})
        # 唤醒只在最终结果发出；延迟补审期间保持 pending。
        _fire_review_wake(tid, verdict)

    _REVIEW_POOL.submit(_run)
    return tid


def _fire_review_wake(tid, verdict):
    """审查完成自动预建唤醒（原生集成）：写入 wake_tasks（pending），AI 侧查 wake_due 发现后
    按 instruction 取 task_id + verdict 处理。wake_register 未注入 → 降级（AI 仍可轮询
    correction_review_status），不阻塞、不抛错。"""
    wake_fn = None
    try:
        wake_fn = get_wake_register()
    except Exception as e:
        log.warning("get_wake_register 异常: %s", e)
        return None
    if wake_fn is None:
        log.warning("register_wake 未注入（审查完成不自动建唤醒，AI 可轮询）")
        return None
    try:
        return wake_fn(
            instruction=("审查完成（verdict=%s）：correction_review_status('%s') 查结果；"
                         "若返回 unknown_task 说明服务端已重启、任务丢失，需重提。"
                         % (verdict, tid)),
            in_seconds=5, title="审查完成：%s" % tid, trigger_type="time")
    except Exception as e:
        log.warning("审查完成建唤醒失败: %s", e)
        return None


def get_review(tid):
    """查询审查任务状态（轮询）。"""
    with _review_lock:
        t = _REVIEW_TASKS.get(tid)
        if not t:
            return {"status": "blocked", "reason": "unknown_task"}
        out = dict(t)
    if out.get("status") == "done" and isinstance(out.get("result"), dict):
        out.setdefault("verdict", out["result"].get("verdict"))
    return out
