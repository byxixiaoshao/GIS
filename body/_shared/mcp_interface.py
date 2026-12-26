"""mcp.py — 共享接口层 MCP 工具（monte_carlo, health, vibe_preview, vibe_render, vibe_status）。

每域通过 register_mcp(mcp) 向 FastMCP 实例注册本域工具；
工具签名/信封行为与聚合前完全一致（行为零改动）。
"""
from __future__ import annotations

import os
import sys
from typing import Optional, Literal

import body.core.data_engine.core_engine as ce
from body._shared.mcp_common import _envelope, _vibe_pipeline, _ROOT


def _parse_jump(jump):
    """解析 jump JSON（默认空=关闭）；非法返回 (None, envelope error)。

    返回 (jmp, None) 成功；非法返回 (None, envelope_dict)。
    """
    jmp = None
    if str(jump or "").strip():
        try:
            import json as _json
            _j = _json.loads(str(jump))
        except Exception as e:
            return None, _envelope({"error": "jump 非法 JSON: %s" % str(e)[:120]}, 0, 1)
        if not isinstance(_j, dict):
            return None, _envelope({"error": "jump 必须为 JSON 对象"}, 0, 1)
        jmp = _j
    return jmp, None

def _build_shock(prob, drift_shift, vol_multiplier):
    """构造事件冲击 dict（无冲击返回 None）。"""
    shock = None
    if float(prob or 0) or float(drift_shift or 0) or abs(float(vol_multiplier or 1) - 1) > 1e-9:
        shock = {"prob": float(prob or 0), "drift_shift": float(drift_shift or 0),
                 "vol_multiplier": float(vol_multiplier or 1)}
    return shock


def monte_carlo(asset: str = "GC=F", days: int = 7, simulations: int = 10000,
                current_price: float = 0, prob: float = 0, drift_shift: float = 0,
                vol_multiplier: float = 1, render_chart: int = 0, use_fedwatch: int = 0,
                target_price: float = 0, drift_model: str = "gbm",
                mean_price: float = 0, reversion_speed: float = 0.1,
                reversion_band: float = 0, vol_method: str = "sample",
                window: int = 120, vol_model: str = "hist", jump: str = "",
                vol_style: str = "scale") -> dict:
    """概率推演（Monte Carlo，确定性非 LLM）：未来价格区间 + 上涨概率。

    给定标的（默认黄金 GC=F；也支持 sh510300、NVDA 等股票/基金），自动取当前价 +
    标的自身日收益波动率（非 VIX、非估计），GBM 全向量化模拟未来 days 天价格，
    输出 5%/50%/95% 分位区间 + 上涨概率。数值由 typed code 计算，不伪造。
    事件冲击假设（由 LLM 提议）：prob=事件发生概率（0=无事件，仅纯随机波动）；
    drift_shift=日漂移影响（负=利空，如 -0.02）；vol_multiplier=波动放大倍数（如 1.5）。
    current_price: 显式当前价（0=自动取实时价）；render_chart: 1=生成概率路径区间图并返回路径。
    use_fedwatch: 1=自动取 CME FedWatch 加息概率参与推演（prob 下限=计价概率、
    drift 按“市场已部分计价”折减，确定性），结果含 fedwatch 字段；默认 0 不参与。
    target_price: 目标价位（>0，输出 P(终点达目标)+P(路径内首触)+首触时点分布，T3）。
    drift_model: "gbm"（默认）| "ou"（均值回归，T4，需 mean_price>0）。
    mean_price: OU 长跑均值 μ（>0）；reversion_speed: 回归速度 θ（0~1/天，默认 0.1）。
    reversion_band: OU 回归带 ±%（>0，仅标注，不影响模拟）。
    vol_method: "sample"（默认）| "ewma"（EWMA λ≈0.94），波动率估计方法。
    window: 波动率估计窗口（交易日数，默认 120）。
    vol_model: "hist"（默认）| "garch"（GARCH(1,1)，自动取真实日收益；拟合失败回退 hist）。
    jump: 泊松跳跃叠加的 JSON 字符串（如 {"lambda":0.02,"jump_mean":-0.03,"jump_std":0.02}），
          默认空=关闭；非法 JSON 返回 blocked。
    vol_style: "scale"（默认，事件波动整体缩放）| "additive"（事件超额波动加法式 √(σ²+(volm²-1)σ²·decay)）。
    """
    days = max(1, min(int(days or 7), 365))
    simulations = max(1, min(int(simulations or 10000), 1000000))
    jmp, jerr = _parse_jump(jump)
    if jerr:
        return jerr
    shock = _build_shock(prob, drift_shift, vol_multiplier)
    try:
        d = ce.fetch_monte_carlo(str(asset or "GC=F"), days, simulations,
                                float(current_price or 0) or None,
                                shock, int(render_chart or 0), int(use_fedwatch or 0),
                                target_price=(float(target_price) if float(target_price or 0) > 0 else None),
                                drift_model=str(drift_model or "gbm"),
                                mean_price=(float(mean_price) if float(mean_price or 0) > 0 else None),
                                reversion_speed=float(reversion_speed or 0.1),
                                reversion_band=(float(reversion_band) if float(reversion_band or 0) > 0 else None),
                                vol_method=str(vol_method or "sample"),
                                window=max(20, int(window or 120)),
                                vol_model=str(vol_model or "hist"),
                                jump=jmp, vol_style=str(vol_style or "scale"))
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)
    if isinstance(d, dict) and d.get("status") in ("error", "blocked"):
        return _envelope({"error": d.get("reason")}, 0, 1)
    ok = 1 if isinstance(d, dict) and d.get("median_50pct") else 0
    return _envelope(d, ok, 1)
def health() -> dict:
    """数据源健康快照（与 WebUI /sources 同源，只读）。

    返回全部信息源的健康记录（source/status/reason/updated_at/age_sec/stale）
    + 仍应告警的失败源 snapshot；与 WebUI 健康看板同一 source_health 数据。
    """
    try:
        _mon = os.path.join(_ROOT, "body")
        if _mon not in sys.path:
            sys.path.insert(0, _mon)
        from body.external.webui import source_health as _sh
        rows = _sh.all_rows()
        snap = _sh.snapshot()
        return _envelope({"rows": rows, "snapshot": snap,
                          "ok": sum(1 for r in rows if r["status"] == "ok" and not r["stale"]),
                          "error": sum(1 for r in rows if r["status"] == "error" and not r["stale"]),
                          "stale": sum(1 for r in rows if r["stale"])},
                         1 if rows else 0, 1)
    except Exception as e:
        return _envelope({"error": str(e)[:160]}, 0, 1)


def vibe_preview(topic: str = "gold_rate", moments: str = "", out_dir: str = "") -> dict:
    """数据短视频抽帧预览（秒级，不渲染全片）。

    topic: 预设主题（当前 gold_rate：黄金 3729 与加息 80.4%）。moments: 逗号分隔的抽帧秒（留空自动取 10%/50%/90% 处）。
    out_dir: 输出目录（留空 /tmp/vibe_preview）。返回 {status, topic, end, frames:[{t,path}], out_dir}。
    画面数字来自只读真值；未知主题或数据不足 → blocked（fail-closed，不估算）。
    """
    out = _vibe_pipeline().preview(topic, moments, out_dir)
    ok = 1 if out.get("status") == "ok" else 0
    return _envelope(out, ok, 1)


def vibe_render(topic: str = "gold_rate", duration: int = 0, fps: int = 60,
                bgm: str = "", bgm_db: float = -8.0, sfx: int = 1, out: str = "",
                voice: int = 0, speaker: int = 38, speed: float = 1.0,
                voice_db: float = 0.0, sfx_db: float = -11.0, jobs: int = 4) -> dict:
    """提交数据短视频后台渲染任务（确定性，画面数字=只读真值）。

    topic: 预设主题（当前 gold_rate / daily_report / news_digest）。duration: 目标时长秒（0=按内容自适应；10 秒起；配音版由配音时长决定）。
    fps: 30|60（默认 60，其它值归一到 30/60）。bgm: BGM 路径（留空：无声版用默认 Experience.mp3，配音版默认不加 BGM）。
    bgm_db: BGM 音量 dB（默认 -8，clamp [-24,0]）。sfx: 1=加音效（默认），0=纯 BGM/旁白。
    voice: 1=本地自动配音（Kokoro WASM，TTS 时间轴驱动），0=不加旁白（默认）。
    speaker: 说话人 sid（Kokoro 0-102；默认 38 中文女声；clamp [0,102]）。
    speed: 语速倍数（clamp [0.8,1.4]，默认 1.0）。voice_db: 旁白音量 dB（clamp [-12,0]，默认 0）。
    sfx_db: 音效音量 dB（clamp [-24,0]，默认 -11）。jobs: TTS 并行进程数（clamp [1,16]，默认 4；aarch64+WASM 单进程推理，提升 jobs 无收益，同文本同 sid 建议缓存 wav）。
    out: 输出路径（留空 vibe/outputs/<topic>_<时间戳>_final.mp4，不覆盖旧成品）。立即返回 {task_id}，用 vibe_status 查询。
    配音版失败（无模型/无字幕/TTS 合成异常）→ 任务 failed（fail-closed）。
    """
    fps = 60 if int(fps) >= 60 else 30
    db = max(-24.0, min(0.0, float(bgm_db)))
    spk = max(0, min(102, int(speaker)))
    spd = max(0.8, min(1.4, float(speed)))
    vdb = max(-12.0, min(0.0, float(voice_db)))
    sdb = max(-24.0, min(0.0, float(sfx_db)))
    jb = max(1, min(16, int(jobs)))
    task_id = _vibe_pipeline().submit(topic=topic, duration=int(duration), fps=fps,
                                      bgm=bgm, bgm_db=db, sfx=int(sfx), out=out,
                                      voice=int(voice), speaker=spk, speed=spd,
                                      voice_db=vdb, sfx_db=sdb, jobs=jb)
    return _envelope({"task_id": task_id, "topic": topic, "fps": fps, "bgm_db": db,
                      "voice": int(voice), "speaker": spk, "speed": spd,
                      "voice_db": vdb, "note": "任务后台运行，用 vibe_status 查询"}, 1, 1)


def vibe_status(task_id: str = "") -> dict:
    """查询 vibe 渲染任务状态。

    task_id: 任务 id（留空列出全部任务）。返回 {status, tasks:{task_id:{status,progress,log,out,topic,elapsed,eta}}}；
    task_id 不存在 → blocked。
    """
    out = _vibe_pipeline().status(task_id)
    ok = 1 if out.get("status") == "ok" else 0
    return _envelope(out, ok, 1)


def register_mcp(mcp):
    """向 FastMCP 实例注册 共享接口层 的 5 个 MCP 工具。"""
    for _fn in (monte_carlo, health, vibe_preview, vibe_render, vibe_status):
        mcp.tool()(_fn)
    return 5
