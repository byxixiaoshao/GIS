#!/usr/bin/env python3
# trade.py — core_engine 拆分模块（原 core_engine.py 单文件，S7 超大文件重构）。
import datetime
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
import feedparser
from curl_cffi import requests as creq
log = logging.getLogger("core_engine")


def _pkg():
    from body.core.data_engine import core_engine as _m
    return _m
from .config import ROOT
from .config import log
from body._shared import review_framework as _rf  # noqa: E402


_SIM_TASK_DB = os.path.join(ROOT, "body", "data", "trade.db")  # E：统一 body/data/trade.db（与 trade_engine 同库，防双库）

_SIM_TASK_SCHEMA_LOCK = threading.Lock()

_SIM_TASK_SCHEMA_READY = set()

_SIM_STEP_LOCK = threading.Lock()

_SIM_STEP_ACTIVE = None

_SIM_STEP_OWNER = uuid.uuid4().hex

_SIM_STEP_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sim-round")

def _sim_task_conn():
    """Open the trade DB used for durable sim-round task status/results."""
    os.makedirs(os.path.dirname(_pkg()._SIM_TASK_DB), exist_ok=True)
    conn = sqlite3.connect(_pkg()._SIM_TASK_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn

def _ensure_sim_task_store():
    """Persist task state and mark tasks from dead MCP processes interrupted."""
    db_key = os.path.abspath(_pkg()._SIM_TASK_DB)
    if db_key in _pkg()._SIM_TASK_SCHEMA_READY:
        return
    with _pkg()._SIM_TASK_SCHEMA_LOCK:
        if db_key in _pkg()._SIM_TASK_SCHEMA_READY:
            return
        conn = _pkg()._sim_task_conn()
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS sim_round_tasks (
                task_id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                owner_pid INTEGER NOT NULL,
                mode TEXT NOT NULL,
                instruction TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
            columns = {r[1] for r in conn.execute("PRAGMA table_info(sim_round_tasks)")}
            if "owner_pid" not in columns:
                conn.execute("ALTER TABLE sim_round_tasks ADD COLUMN owner_pid INTEGER NOT NULL DEFAULT 0")
            # 多个服务进程可共享 trade.db。只将确实不存在的 owner PID 对应任务
            # 标为 interrupted，避免新进程误判另一个仍在工作的服务任务。
            owners = conn.execute("""SELECT DISTINCT owner_id,owner_pid FROM sim_round_tasks
                                    WHERE status IN ('pending','running')""").fetchall()
            dead_owners = []
            for owner_id, owner_pid in owners:
                try:
                    os.kill(int(owner_pid), 0)
                except (OSError, TypeError, ValueError):
                    if owner_id != _pkg()._SIM_STEP_OWNER:
                        dead_owners.append(owner_id)
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for owner_id in dead_owners:
                conn.execute("""UPDATE sim_round_tasks
                                SET status='interrupted',
                                    error='MCP process exited before task completion',
                                    updated_at=?
                                WHERE status IN ('pending','running') AND owner_id=?""",
                             (now, owner_id))
            conn.commit()
            _SIM_TASK_SCHEMA_READY.add(db_key)
        finally:
            conn.close()

def _submit_sim_round_step(instruction, mode):
    """异步运行完整确定性决策链，避免 MCP 客户端 120s 超时丢失结果。

    同一 MCP 进程同时只允许一轮执行；重复提交在运行中返回现有 task_id，
    防止客户端超时重试造成重复决策/交易。任务结果驻留内存供轮询读取。
    """
    # global (经包查找)
    _pkg()._ensure_sim_task_store()
    with _pkg()._SIM_STEP_LOCK:
        if _pkg()._SIM_STEP_ACTIVE:
            active = _pkg()._sim_round_status(_pkg()._SIM_STEP_ACTIVE)
            if active.get("status") in ("pending", "running"):
                return {"status": "pending", "task_id": _pkg()._SIM_STEP_ACTIVE,
                        "deduplicated": True}
        conn = _pkg()._sim_task_conn()
        try:
            # Cross-process/API retry dedup: reuse any task whose owner PID is still alive.
            active = conn.execute("""SELECT task_id,owner_pid FROM sim_round_tasks
                                    WHERE status IN ('pending','running')
                                    ORDER BY created_at LIMIT 1""").fetchone()
            if active:
                try:
                    os.kill(int(active["owner_pid"]), 0)
                except (OSError, TypeError, ValueError):
                    active = None
                if active:
                    return {"status": "pending", "task_id": active["task_id"],
                            "deduplicated": True}
            task_id = "sim_" + uuid.uuid4().hex[:12]
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # owner_pid 先以 0 占位，worker 启动后回填真实 pid（见下）。
            conn.execute("""INSERT INTO sim_round_tasks
                (task_id,owner_id,owner_pid,mode,instruction,status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (task_id, _pkg()._SIM_STEP_OWNER, 0, mode, str(instruction or ""),
                 "pending", now, now))
            conn.commit()
        finally:
            conn.close()
        _pkg()._SIM_STEP_ACTIVE = task_id
    return _pkg()._sim_spawn_worker(task_id, mode, instruction)

def _sim_spawn_worker(task_id, mode, instruction):
    """决策链在独立子进程执行（start_new_session=True 脱离本进程会话/进程组）：
    使 MCP 主进程因宿主断开 stdin（stdio EOF）而退出时不连带杀死进行中的决策，
    根治 sim 任务被标 interrupted 的问题。结果仍写 trade.db，_sim_round_status
    从 DB 读取，重启后的新进程同样能查到。
    """
    worker = os.path.join(ROOT, "finance_macro", "workers", "sim_round_worker.py")
    log_path = os.path.join(ROOT, "logs", "sim_round_worker.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
    except Exception:
        log_path = os.devnull
    try:
        proc = subprocess.Popen(
            [sys.executable, worker, task_id, _pkg()._SIM_STEP_OWNER, mode,
             str(instruction or ""), _pkg()._SIM_TASK_DB],
            stdout=subprocess.DEVNULL,
            stderr=open(log_path, "a", buffering=1),
            start_new_session=True, cwd=ROOT)
    except Exception as exc:
        log.warning("sim_round worker 启动失败 task=%s: %s", task_id, exc)
        return {"status": "error", "task_id": task_id,
                "error": "worker_spawn_failed: %s" % type(exc).__name__}
    conn = _pkg()._sim_task_conn()
    try:
        conn.execute("UPDATE sim_round_tasks SET owner_pid=?,updated_at=? "
                     "WHERE task_id=? AND owner_id=?",
                     (proc.pid, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      task_id, _pkg()._SIM_STEP_OWNER))
        conn.commit()
    finally:
        conn.close()
    return {"status": "pending", "task_id": task_id, "deduplicated": False}

def _sim_round_status(task_id):
    """查模拟任务状态（status/task_id/created/updated/result/error）；未知 task_id → blocked。"""
    if not task_id:
        return {"status": "blocked", "reason": "unknown_task"}
    _pkg()._ensure_sim_task_store()
    conn = _pkg()._sim_task_conn()
    try:
        row = conn.execute("SELECT * FROM sim_round_tasks WHERE task_id=?",
                           (str(task_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"status": "blocked", "reason": "unknown_task"}
    out = {"status": row["status"], "task_id": row["task_id"],
           "created_at": row["created_at"], "updated_at": row["updated_at"]}
    if row["status"] == "done":
        try:
            out["result"] = json.loads(row["result_json"] or "null")
        except Exception:
            out.update({"status": "error", "error": "invalid_persisted_result"})
    if row["error"]:
        out["error"] = row["error"]
    return out

def _load_trade_engine():
    """加载 trade_engine 域引擎；包（新）/文件门面（旧）均可；不可用 → None。"""
    # 新结构：trade_engine/ 包（S6 拆分后原 trade_engine.py 已删），直接包导入。
    import sys as _sys
    try:
        import body.strategy.sim_trade.trade_engine as _te_mod
        if hasattr(_te_mod, "open_position"):
            return _te_mod
        _real_te = _sys.modules.get("body.strategy.sim_trade.trade_engine")
        if _real_te is not None and _real_te is not _te_mod:
            return _real_te
    except Exception:
        pass
    # 旧结构：monitor/trade_engine 文件门面（spec 加载 + sys.modules 替换）
    import importlib.util as _ilu
    _tp = os.path.join(ROOT, "body", "strategy", "sim_trade", "trade_engine.py")
    if not os.path.exists(_tp):
        return None
    _mon_dir = os.path.join(ROOT, "body", "strategy", "sim_trade")
    if _mon_dir not in _sys.path:
        _sys.path.insert(0, _mon_dir)  # trade_engine / sim_round_step(确定性编排) 的 plain import
    _spec = _ilu.spec_from_file_location("_trade_engine", _tp)
    _te = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_te)
    _real_te = _sys.modules.get("_trade_engine")
    if _real_te is not None and _real_te is not _te:
        _te = _real_te
    return _te

def _trade_active_or_new(_te, mode, leverage, ptr):
    """取 mode 对应轨活跃账户，无则 start_round 新建；返回 (account_id, err)。"""
    # T17：按 mode 定向取对应轨活跃账户（不再忽略 mode 取全局最近账户，避免双轨误开仓）
    acc = _te.get_active_account(mode)
    if acc:
        return acc["id"], None
    r = _te.start_round(mode or "high_pressure", leverage=leverage,
                        profit_target_ratio=ptr)
    if r.get("status") != "ok":
        return None, r
    return r["account_id"], None

def _trade_wake_condition(_te, kw):
    """wake_condition：注册条件唤醒任务并生成轮询脚本提示（逐字搬移）。"""
    import json as _json
    cond = kw.get("condition")
    if isinstance(cond, (dict, list)):
        cond = _json.dumps(cond, ensure_ascii=False)
    pi = int(kw.get("poll_interval") or 60)
    to = int(kw.get("timeout_sec") or 0)
    ta = str(kw.get("timeout_action") or "silent")
    r = _te.register_wake(kw.get("instruction"), condition=cond,
                          title=kw.get("title"), trigger_type="condition",
                          poll_interval=pi, timeout_sec=to, timeout_action=ta)
    if r.get("status") != "ok":
        return r
    from body.external.webui.wake_engine import wake_poll_script
    script = wake_poll_script(r["task_id"], cond,
                             poll_interval=pi, timeout_sec=to, timeout_action=ta)
    r["script_path"] = script
    r["poll_command"] = "/root/monitor-venv/bin/python3 %s" % script
    r["poll_interval"] = pi
    r["timeout_sec"] = to
    r["timeout_action"] = ta
    r["launch_hint"] = ("terminal action=start、notify=true、command='%s'、title='wake-%d'"
                        "（条件满足 exit 1→fire；超时 TIMEOUT exit 0[silent] 不 fire）"
                        % (r["poll_command"], r["task_id"]))
    return r

def _trade_apply_cost(_te, kw):
    """apply_cost：统一扣款入口（高压轨；仅测试/诊断用，typed code 确定性计算）。"""
    acc = _te.get_active_account(kw.get("mode"))
    if not acc:
        return {"status": "blocked", "reason": "no_active_account"}
    flags = kw.get("flags") or []
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except Exception:
            return {"status": "blocked", "reason": "invalid_flags"}
    return _te.apply_cost(acc["id"], float(kw.get("amount") or 0.0),
                          flags=flags, kind=kw.get("kind") or "penalty",
                          reason=kw.get("reason") or "apply_cost")

def _trade_correction_review(kw):
    """correction_review/correction_review_submit：异步审查入队（只读不落地交易）。"""
    ctx = _rf.build_review_ctx(kw)
    if "_invalid" in ctx:
        return ctx["_invalid"]
    tid = _rf.submit_review(ctx)
    return {"status": "pending", "task_id": tid,
            "note": "审查已入队（后台 LLM，只读不落地交易）；轮询 correction_review_status(task_id)"}

def fetch_trade(op, **kw):
    """模拟盘交易（双轨制，确定性非 LLM）：复用 monitor/trade_engine.py，不新建实现。

    op ∈ open/close/summary/detail/sim_round_step/wake_soon/wake_fire/wake_list/wake_due/wake_cancel，与 WebUI /sim-trade、agent_tree 决策层同一来源。
    fail-closed：无活跃账户 no_active_account；取价失败 no_quote；乘数缺失 unknown_contract。
    全程模拟盘，仅供验证预测胜率，不构成投资建议。
    """
    _te = _pkg()._load_trade_engine()
    if _te is None:
        return {"status": "blocked", "reason": "monitor/trade_engine.py 不存在"}

    try:
        if op == "open":
            aid, err = _pkg()._trade_active_or_new(_te, kw.get("mode"), kw.get("leverage"),
                                            kw.get("profit_target_ratio"))
            if err:
                return err
            return _te.open_position(aid, kw.get("symbol"), kw.get("side"),
                                     kw.get("qty"), leverage=kw.get("leverage"),
                                     sl_price=kw.get("sl_price"), tp_price=kw.get("tp_price"))
        if op == "close":
            acc = _te.get_active_account(kw.get("mode"))  # T18：按 mode 取轨
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.close_position(acc["id"], position_id=kw.get("position_id"),
                                      symbol=kw.get("symbol"), side=kw.get("side"),
                                      close_all=bool(kw.get("close_all")))
        if op == "summary":
            acc = _te.get_active_account(kw.get("mode"))  # T18：按 mode 取轨
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.account_summary(acc["id"])
        if op == "detail":
            acc = _te.get_active_account(kw.get("mode"))  # T18：按 mode 取轨
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.position_detail(acc["id"])
        if op == "sim_round_step":
            return _pkg()._submit_sim_round_step(kw.get("instruction"),
                                          kw.get("mode") or "high_pressure")
        if op == "sim_round_status":
            return _pkg()._sim_round_status(kw.get("task_id"))
        if op == "wake_soon":
            return _te.register_wake(kw.get("instruction"), in_seconds=kw.get("in_seconds"),
                                     trigger_at=kw.get("trigger_at"), condition=kw.get("condition"),
                                     title=kw.get("title"))
        if op == "wake_fire":
            return _te.fire_wake(kw.get("task_id"))
        if op == "wake_list":
            return {"status": "ok", "tasks": _te.list_wakes(kw.get("status") or "pending")}
        if op == "wake_due":
            return {"status": "ok", "tasks": _te.due_wakes()}
        if op == "wake_cancel":
            return _te.cancel_wake(kw.get("task_id"))
        if op == "wake_condition":
            return _pkg()._trade_wake_condition(_te, kw)
        if op == "wake_relaunch":
            return _te.relaunch_wake(kw.get("task_id"))
        if op == "unfreeze":
            # 人工解冻（需复盘 JSON，typed code 校验；非法 → blocked）
            acc = _te.get_active_account(kw.get("mode"))
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.unfreeze_account(acc["id"], kw.get("review_json"))
        if op == "debt":
            # 只读：高压轨债务/冻结快照
            acc = _te.get_active_account(kw.get("mode"))
            if not acc:
                return {"status": "blocked", "reason": "no_active_account"}
            return _te.get_account_debt(acc["id"])
        if op == "apply_cost":
            return _pkg()._trade_apply_cost(_te, kw)
        if op in ("correction_review", "correction_review_submit"):
            return _pkg()._trade_correction_review(kw)
        if op == "correction_review_status":
            return _rf.get_review(kw.get("task_id"))
        return {"status": "blocked", "reason": "unknown_op"}
    except Exception as e:
        return {"status": "blocked", "reason": str(e)[:160]}

def fetch_relationship_matrix(hours=24, watched=None):
    """关系矩阵（确定性）：复用 monitor/relationship.py 聚合（tools_api 缓存 + 规则 A/B/C）。

    不新建抓取逻辑：关系矩阵的流动性/事件/股市/黄金数据与规则判定全部委托
    monitor/relationship.py（与 CrossAssetAgent、WebUI 同一来源，避免多处漂移）。
    watched: 显式监控标的列表（{symbol,kind}）；None 时用 MCP 默认监控组合。
    """
    try:
        import importlib.util as _ilu
        import sys as _sys
        _p = os.path.join(ROOT, "body", "core", "crawler", "relationship.py")
        if not os.path.exists(_p):
            return {"status": "error", "reason": "monitor/relationship.py 不存在"}
        _mon_dir = os.path.join(ROOT, "body")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)  # relationship.py 顶层 import server_config（与其余加载点一致）
        _spec = _ilu.spec_from_file_location("_relationship", _p)
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        return _mod.relationship_matrix(hours, watched)
    except Exception as e:
        log.warning("relationship_matrix 失败: %s", e)
        return {"status": "error", "reason": str(e)}

_TE_MOD = None

def _trade_engine():
    """monitor/trade_engine 延迟导入（带模块级缓存，供 MC 存档落库）。"""
    # global (经包查找)
    if _pkg()._TE_MOD is None:
        import importlib.util as _ilu
        import sys as _sys
        _tp = os.path.join(ROOT, "body", "strategy", "sim_trade", "trade_engine.py")
        _mon_dir = os.path.join(ROOT, "body", "strategy", "sim_trade")
        if _mon_dir not in _sys.path:
            _sys.path.insert(0, _mon_dir)
        _spec = _ilu.spec_from_file_location("_trade_engine", _tp)
        _pkg()._TE_MOD = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_pkg()._TE_MOD)
        # 门面 trade_engine.py 用 sys.modules[__name__] = _e 替换为域 engine；
        # _pkg()._TE_MOD 仍是原门面桩，需取替换后的真实 engine。
        _real_te = _sys.modules.get("_trade_engine")
        if _real_te is not None and _real_te is not _pkg()._TE_MOD:
            _pkg()._TE_MOD = _real_te
    return _pkg()._TE_MOD

def fetch_monte_carlo(asset="GC=F", days=7, simulations=10000, current_price=None,
                      event_shock=None, render_chart=0, use_fedwatch=0,
                      target_price=None, drift_model="gbm",
                      mean_price=None, reversion_speed=0.1, reversion_band=None,
                      vol_method="sample", window=120, vol_model="hist",
                      jump=None, vol_style="scale"):
    """Monte Carlo 概率推演（实现迁 finance_macro/_shared/quant/monte_carlo.py，S5 共享量化层）。"""
    from body._shared.quant.monte_carlo import fetch_monte_carlo as _f
    return _f(asset=asset, days=days, simulations=simulations, current_price=current_price,
              event_shock=event_shock, render_chart=render_chart, use_fedwatch=use_fedwatch,
              target_price=target_price, drift_model=drift_model, mean_price=mean_price,
              reversion_speed=reversion_speed, reversion_band=reversion_band,
              vol_method=vol_method, window=window, vol_model=vol_model,
              jump=jump, vol_style=vol_style)
