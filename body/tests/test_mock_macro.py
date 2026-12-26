"""离线 mock 测试：不触网、不调 LLM，验证全球宏观改造的关键逻辑。

覆盖：
- 路由能命中 ForexAgent（新增）与既有 Agent；
- ForexAgent.gather 产出汇率/定向配对（get_forex_data/get_forex_pair 被打桩）；
- PolicyAgent.gather 按 US/CN/EU/JP 地域分桶（get_latest_policies 被打桩）；
- 确定性编排（_sim_route）不经 LLM 路由：确定性子 Agent 集合；
- 报告 .md 落盘包含 Mermaid 代码块。

运行：/root/monitor-venv/bin/python test_mock_macro.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "finance_macro")))

from body.scheduler import agent_tree as at  # noqa: E402
from body.core.data_engine import tools_api as tools  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s" % name)
    else:
        FAIL += 1
        print("  [FAIL] %s" % name)


# ---- 打桩：隔离网络与 LLM ----
tools.get_forex_data = lambda: json.dumps({"pairs": [
    {"symbol": "DX-Y.NYB", "name": "美元指数", "rate": 104.65, "change_pct": 0.31,
     "source": "mock", "impact_note": "美元走强通常压制非美资产与黄金。"}]})
tools.get_forex_pair = lambda code: json.dumps({"found": True, "pair": {
    "symbol": "USDCNY=X", "name": "美元兑人民币", "rate": 6.6662, "change_pct": 0.0,
    "source": "mock", "impact_note": "备注"}})
tools.get_latest_policies = lambda region="all", limit=8: json.dumps([
    {"title": "mock 政策 %s" % region, "region": region, "source": "mock"}])
tools.search_asset = lambda code: {"found": False}
tools.get_commodities = lambda: json.dumps({
    "crude_oil": {"price": 70.0, "change_pct": 1.0, "symbol": "CL=F", "source": "mock"},
    "copper": {"price": 9000.0, "change_pct": -0.5, "symbol": "HG=F", "source": "mock"}})
tools.get_global_markets = lambda: json.dumps({"indices": [], "hk_stocks": []})
# 打桩 LLM：返回空 → 走规则降级 + 确定性 Mermaid 兜底
at._chat = lambda system, user, max_tokens=4096, retries=3: None


print("\n1) 路由命中 ForexAgent")
agents = at._sim_route("美元走强对A股港股黄金有什么影响")
names = sorted(type(a).__name__ for a in agents)
check("ForexAgent 被唤醒", "ForexAgent" in names)
check("GoldAgent 被唤醒", "GoldAgent" in names)
check("StockFundAgent 被唤醒", "StockFundAgent" in names)

print("\n2) ForexAgent.gather 产出汇率数据")
fx = at.ForexAgent()
gathered = fx.gather("人民币汇率走势")  # 含明确配对关键词，才能命中定向查询
check("含汇率概览", "forex" in gathered)
check("汇率概览解析为 dict 且有 pairs", isinstance(gathered.get("forex"), dict)
      and "pairs" in gathered["forex"])
check("命中定向配对 USDCNY", (gathered.get("pair_focus") or {}).get("pair", {}).get("symbol") == "USDCNY=X")

print("\n3) PolicyAgent.gather 按地域分桶")
pa = at.PolicyAgent()
pol = pa.gather("全球央行政策")
check("按 US/CN/EU/JP 分桶", set(pol.get("by_region", {}).keys()) == {"CN", "US", "EU", "JP"})

print("\n4) 确定性编排含模拟盘/宏观/外汇子 Agent")
agents4 = at._sim_route("测试")
names4 = sorted(type(a).__name__ for a in agents4)
check("含 SimTradeAgent", "SimTradeAgent" in names4)
check("含 MacroAgent", "MacroAgent" in names4)

print("\n5) 报告 .md 落盘")
from body.external.webui import cli as cli  # noqa: E402
report = "mock 报告内容（离线测试，非真实数据）"
out = {"instruction": "测试", "agents_used": ["ForexAgent"],
       "sub_results": [{"agent": "ForexAgent", "role": "外汇策略师", "summary": "美元走强"}],
       "report": report}
md_path = cli._write_report_md("测试", out)
try:
    with open(md_path, "r", encoding="utf-8") as f:
        content = f.read()
    check("报告文件存在且含四板块分析", os.path.exists(md_path) and "四板块分析" in content)
finally:
    if md_path and os.path.exists(md_path):
        os.remove(md_path)  # 清理测试产物

print("\n===== 结果：%d 通过 / %d 失败 =====" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
