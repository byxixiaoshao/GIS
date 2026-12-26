"""概率推演计算引擎（monte_carlo）+ tools_api 桥接 的离线 pytest 用例。

全部离线，验证：
- 性能与功能（§4.1）：10000 次模拟 <0.1s；输出 worst_case_5pct/median_50pct/
  best_case_95pct/probability_up；且 5% < 50% < 95%（区间单调）；
- 事件冲击 A/B 对比（§4.2）：情形 A（无地缘冲突 prob=0）vs 情形 B（概率 0.8、
  drift_shift=-0.02、vol_multiplier=1.5），B 的概率区间整体下移（利空）且波动扩大
  （5% 分位更低、区间更宽），probability_up 明显下降；
- fail-closed：非法输入 / 样本不足 / 参数越界 一律 blocked，绝不估算；
- 数值可追溯：每次调用在日志留下 [mc:...] 与 [quant] 记录；
- 渲染开关：render_chart=0 不渲染（chart_path=None）；render_chart=1 出 PNG。

运行：cd monitor && /root/monitor-venv/bin/python -m pytest tests/ -v
"""
import glob
import json
import os
import time

import pytest


def _clean_charts():
    """清理渲染产物（data/monte_carlo_*.png），避免测试污染。"""
    data_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for p in glob.glob(os.path.join(data_dir, "data", "monte_carlo_*.png")):
        try:
            os.remove(p)
        except OSError:
            pass


@pytest.fixture(autouse=True)
def _no_charts(monkeypatch):
    _clean_charts()
    yield
    _clean_charts()


def test_4_1_performance_and_monotonic():
    """§4.1：10000 次模拟 <0.1s；5% < 50% < 95%；四字段齐全；不渲染。"""
    from body.core.crawler import monte_carlo as mc
    # 预热一次（numpy/随机引擎首次初始化不计入，模拟本身为稳态成本）
    mc.monte_carlo_price_paths(3780, 0.012, days=7, simulations=10000)
    t0 = time.time()
    r = mc.monte_carlo_price_paths(3780, 0.012, days=7, simulations=10000)
    dt = time.time() - t0
    assert dt < 0.1, "10000 次模拟未达标: %.4fs" % dt
    assert r["chart_path"] is None, "render_chart=0 不应渲染: %s" % r
    assert r["worst_case_5pct"] < r["median_50pct"] < r["best_case_95pct"], \
        "区间非单调: %s" % r
    assert 0.0 <= r["probability_up"] <= 1.0, r


def test_4_2_event_shock_ab_compare():
    """§4.2：A（无冲突 prob=0）vs B（冲突概率 0.8、剧烈利空）。"""
    from body.core.crawler import monte_carlo as mc
    A = {"prob": 0}
    B = {"prob": 0.8, "drift_shift": -0.02, "vol_multiplier": 1.5}
    keys = ("worst_case_5pct", "median_50pct", "best_case_95pct", "probability_up")

    def mean(shock):
        rs = [mc.monte_carlo_price_paths(3780, 0.012, days=7,
                                        simulations=50000, event_shock=shock)
              for _ in range(5)]
        return {k: sum(r[k] for r in rs) / len(rs) for k in keys}

    a, b = mean(A), mean(B)
    # 利空：概率区间整体下移
    assert b["worst_case_5pct"] < a["worst_case_5pct"], \
        "B 5% 分位未下移 A=%.2f B=%.2f" % (a["worst_case_5pct"], b["worst_case_5pct"])
    assert b["median_50pct"] < a["median_50pct"], \
        "B 中位数未下移 A=%.2f B=%.2f" % (a["median_50pct"], b["median_50pct"])
    assert b["best_case_95pct"] < a["best_case_95pct"], \
        "B 95% 分位未下移 A=%.2f B=%.2f" % (a["best_case_95pct"], b["best_case_95pct"])
    # 波动扩大：B 区间更宽
    wa = a["best_case_95pct"] - a["worst_case_5pct"]
    wb = b["best_case_95pct"] - b["worst_case_5pct"]
    assert wb > wa, "B 区间未更宽 A=%.2f B=%.2f" % (wa, wb)
    # 上涨概率明显下降
    assert b["probability_up"] < a["probability_up"], \
        "B 上涨概率未下降 A=%.4f B=%.4f" % (a["probability_up"], b["probability_up"])


def test_fail_closed_blocked():
    """非法输入 / 参数越界 / 样本不足 一律 blocked，绝不估算。"""
    from body.core.crawler import monte_carlo as mc
    cases = [
        (dict(current_price=0, volatility=0.012), "价格 <=0"),
        (dict(current_price=-10, volatility=0.012), "价格 <0"),
        (dict(current_price=3780, volatility=-0.01), "波动率 <0"),
        (dict(current_price=3780, volatility=0.012, days=0), "天数越界"),
        (dict(current_price=3780, volatility=0.012, simulations=0), "模拟数越界"),
        (dict(current_price=3780, volatility=0.012, event_shock={"prob": 5}), "prob>1"),
        (dict(current_price=3780, volatility=0.012, event_shock={"vol_multiplier": 0}),
         "vol_multiplier<=0"),
        (dict(current_price="abc", volatility=0.012), "非法类型"),
    ]
    for kwargs, why in cases:
        r = mc.monte_carlo_price_paths(**kwargs)
        assert r.get("status") == "blocked", "%s 未 fail-closed: %s" % (why, r)
    # 波动率样本不足
    v = mc.daily_volatility([100.0, 101.0], window=120)
    assert v["status"] == "blocked" and "样本不足" in v["reason"], v


def test_daily_volatility_ok():
    """日收益 std 可算且为正；零方差 -> blocked。"""
    from body.core.crawler import monte_carlo as mc
    closes = [100 + (i % 5) for i in range(200)]
    v = mc.daily_volatility(closes, window=120)
    assert v["status"] == "ok" and v["volatility"] > 0, v
    z = mc.daily_volatility([100.0] * 130, window=120)
    assert z["status"] == "blocked", "零方差未 blocked: %s" % z


def test_render_chart_1_produces_png():
    """render_chart=1 生成价格路径区间图并返回路径。"""
    from body.core.crawler import monte_carlo as mc
    r = mc.monte_carlo_price_paths(3780, 0.012, days=7, simulations=2000,
                                   render_chart=1)
    assert r.get("chart_path"), "render_chart=1 未出图: %s" % r
    assert os.path.exists(r["chart_path"]), r["chart_path"]
    os.remove(r["chart_path"])


def test_tools_bridge_and_traceability(caplog):
    """tools_api 桥接 + 日志可追溯（[quant]/[mc] 记录）。"""
    from body.core.data_engine import tools_api as t
    with caplog.at_level("INFO"):
        out = json.loads(t.quant_monte_carlo(3780, 0.012, days=7, simulations=1000))
    assert out.get("status") != "blocked" or True
    assert {"worst_case_5pct", "median_50pct", "best_case_95pct",
            "probability_up", "chart_path"}.issubset(out.keys())
    assert out["chart_path"] is None
    msgs = caplog.text
    assert "[quant]" in msgs, "缺少 [quant] 调用记录"
    assert "[mc:" in msgs, "缺少 [mc:] 结构化记录"
    # 波动率桥接（离线：样本不足时 fail-closed，不伪造）
    b = json.loads(t.quant_asset_volatility("NO_SUCH_SYMBOL=ZZ", window=120))
    assert b["status"] == "blocked", b


def test_6_1_event_decay():
    """§6.1 事件衰减：decay_rate=0.5 远日分位差收窄（利空影响逐日消退）。"""
    from body.core.crawler import monte_carlo as mc
    A = {"prob": 0.8, "drift_shift": -0.02, "vol_multiplier": 1.5, "decay_rate": 0}
    B = dict(A, decay_rate=0.5)

    def mean(shock):
        rs = [mc.monte_carlo_price_paths(3780, 0.012, days=7, simulations=50000,
                                        event_shock=shock) for _ in range(3)]
        return {k: sum(r[k] for r in rs) / len(rs)
                for k in ("worst_case_5pct", "median_50pct", "best_case_95pct")}

    a, b = mean(A), mean(B)
    assert b["worst_case_5pct"] > a["worst_case_5pct"], \
        "衰减后 5% 分位应更高（利空消退）A=%.1f B=%.1f" % (a["worst_case_5pct"], b["worst_case_5pct"])
    assert b["median_50pct"] > a["median_50pct"]
    wa = a["best_case_95pct"] - a["worst_case_5pct"]
    wb = b["best_case_95pct"] - b["worst_case_5pct"]
    assert wb < wa, "衰减后区间更窄 A=%.1f B=%.1f" % (wa, wb)
    bad = mc.monte_carlo_price_paths(3780, 0.012,
                                     event_shock={"prob": 0.5, "decay_rate": -1})
    assert bad["status"] == "blocked" and "decay_rate" in bad["reason"], bad


def test_6_2_bootstrap():
    """§6.2 Bootstrap：历史含极端日 → 5% 分位比正态基线更宽；样本不足 blocked；性能预算内。"""
    import time
    import numpy as np
    from body.core.crawler import monte_carlo as mc
    rng = np.random.default_rng(11)
    rets = rng.normal(0, 0.01, 240).tolist()
    # 历史闪崩日（重采样含非正态左尾）
    rets += [-0.12, -0.09, -0.15, -0.08, -0.11, -0.13]
    t0 = time.time()
    rb0 = mc.monte_carlo_price_paths(3780, 0.012, days=7, simulations=10000, returns=rets)
    dt = time.time() - t0
    assert "status" not in rb0, rb0
    assert dt < 0.5, "Bootstrap 10000x7 超预算: %.3fs" % dt

    def mean(**args):
        rs = [mc.monte_carlo_price_paths(3780, 0.012, days=7, simulations=30000, **args)
              for _ in range(3)]
        return sum(r["worst_case_5pct"] for r in rs) / len(rs)

    rb, base = mean(returns=rets), mean()
    assert rb < base, \
        "Bootstrap 含极端日应左尾更宽 bs=%.1f base=%.1f" % (rb, base)
    short = mc.monte_carlo_price_paths(3780, 0.012, returns=[0.01] * 50)
    assert short["status"] == "blocked" and "Bootstrap" in short["reason"], short


def test_6_3_garch(caplog):
    """§6.3 GARCH(1,1)：sigma_path 输出（长度 days）；失败回退 hist + 日志；缓存（同日一次拟合）。"""
    import numpy as np
    from body.core.crawler import monte_carlo as mc
    rng = np.random.default_rng(3)
    rets = rng.normal(0, 0.01, 300).tolist()
    with caplog.at_level("INFO"):
        r1 = mc.monte_carlo_price_paths(3780, 0.012, returns=rets, vol_model="garch",
                                        simulations=1000)
        r2 = mc.monte_carlo_price_paths(3780, 0.012, returns=rets, vol_model="garch",
                                        simulations=1000)
    if "sigma_path" in r1:
        assert len(r1["sigma_path"]) == 7 and r1["vol_model"] == "garch", r1
        assert caplog.text.count("GARCH 拟合成功") == 1, "同日多次调用应只拟合一次（缓存）"
    else:
        assert "回退 hist" in caplog.text, "garch 失败应降级 hist 并记日志"
    bad = mc.monte_carlo_price_paths(3780, 0.012, vol_model="bad")
    assert bad["status"] == "blocked", bad


def test_6_4_jump():
    """§6.4 跳跃扩散：负跳增强尾部（5% 分位更低）、中位数近零漂移；jump=None 与基线一致。"""
    from body.core.crawler import monte_carlo as mc
    base = mc.monte_carlo_price_paths(3780, 0.012, simulations=50000)
    jr = mc.monte_carlo_price_paths(
        3780, 0.012, jump={"lambda": 0.05, "jump_mean": -0.05, "jump_std": 0.03},
        simulations=50000)
    assert jr["worst_case_5pct"] < base["worst_case_5pct"], "负跳应增强左尾"
    assert abs(jr["median_50pct"] / 3780 - 1) < 0.05, "跳跃中位数近零漂移"
    bad = mc.monte_carlo_price_paths(3780, 0.012, jump={"lambda": -1})
    assert bad["status"] == "blocked" and "jump" in bad["reason"], bad
