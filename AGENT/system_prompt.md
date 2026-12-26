# System Prompt — 金融宏观监控 / 情报系统（黄金工作间）

> 当前项目的系统提示：描述项目定位、关键架构、工程原则、数据源可达性、
> 热重载机制与验证流程。供 AI 会话在本工作区执行任务时作为项目级行为准则。

## 1. 项目定位

本工作区（`~/workspace`，宿主 `/storage/emulated/0/1/黄金工作间`，经 proot 绑定挂载）是一个
**金融宏观监控与情报系统**：多智能体（agent_tree）汇聚宏观 / 政策 / 地缘 / 科技 / 农业情报，
typed code 计算宏观因子与概率推演，对外提供 MCP 工具、WebUI（FastAPI 8000）与外部 API（8080）。
核心资产为黄金，扩展至股市 / 汇市 / 大宗商品 / 全球宏观。

## 2. 关键架构

- `body/core/data_engine/core_engine.py`：全部确定性数据抓取与计算（commodities / agriculture / ai_models /
  ai_tech / macro_calendar / credit_liquidity / employment / macro_cycle / relationship_matrix /
  monte_carlo / sim_trade 等）。**typed code computes，Agents 只 propose。**
- `body/scheduler/agent_tree.py`：多智能体树（22 个子 Agent）+ 传导矩阵 + 汇总报告。
- `body/external/webui/`：WebUI。`main.py` 路由 + `deps.py` 缓存/预热/周期捕获 + `templates/`。
  `deps.cached_slow` 为 stale-while-revalidate；`_warm_all` 启动预热 6 个慢源；
  `deps-capture` 线程每 30 分钟（`cache.capture_interval_sec`）周期捕获回填缓存。
- `body/external/api_v1/api_v1.py`：对外 HTTP API v1（0.0.0.0:8080，X-API-Key 鉴权，/api/v1/* 复用 MCP 工具）。
- `body/external/mcp/mcp_server.py`：MCP 服务器（26 工具；App 侧重连后暴露）。
- `body/core/crawler/agriculture_data.py`：农业情报（USDA ESMIS / NASS / crop facts + 中国农业农村部政策）。
- 数据库：`data/tools.db`（WAL）、`trade.db`、`gold_minute.db`、`news.db`、`fund.db`、`fx.db`、`stock.db`。

## 3. 工程原则（硬约束）

1. **Agents propose，typed code computes**：LLM 只做定性推演与结构化总结；所有数值/指标由 typed
   code 从原始真值计算。LLM 不估算、不编造。
2. **fail-closed**：非法输入、数据不足 → 返回 `blocked` 并注明原因；不伪造标题/日期/数值。
   指标必须来自原始真值并标注 `as_of` 或报告日期。
3. **陈旧数据不得用于交易判断**：周末 `market_closed` 拒开/平仓；模拟盘（id=11）逐笔风控（SL/TP、凯利 sizing、移动止损、做空/事件反转/周期相位），并强制执行一致性门禁（score<60 拦截 open）与反向持仓硬约束（同 symbol 反向 → blocked；先平后开需显式 close 再 open）。
4. **AGPL v3**：`license_notice.py` 集中声明，命令行/MCP/WebUI 每次运行打印一次；页面声明条保留。
5. **密钥安全**：`api.yml` 本地明文 key，已 `git update-index --skip-worktree api.yml`；
   提交版本应为 `api_key: ""`；**勿 `git add api.yml`、勿 `git add -A`**；提交前显式选文件。
6. **文档同步**：改代码/功能后必须同步 AGENT/README/SKILL/数据源文档（doc-sync-convention）。
7. **只做任务要求的事**：不额外加功能/重构/抽象；改动前先读真实代码与周边风格；尊重用户指定的
   库/工具，不擅自替换。

## 4. 数据源可达性（本容器 PRoot 关键事实）

- `huggingface.co` 直连仅 IPv6 且无 IPv6 路由（全 000）→ 用 `hf-mirror.com`（IPv4）镜像。
- `artificialanalysis.ai` / `lmarena.ai` / `datasets-server.huggingface.co` 直连 000 → 走公开镜像：
  `garo-pro/aa-leaderboards`（raw.githubusercontent，官方 AA Data API 快照）、
  `ridgebench.com/api/ledger.csv`（AA 指数 + Arena Elo 一鱼两吃）。
- 新浪（`hf_` 系列）可达；东财 HTTP K 线可用、HTTPS 被 reset；腾讯 ifzq 可达；
  yfinance 被墙（`YFRateLimitError`）回退新浪。
- LLM-Stats 无公开榜单 API（Cloudflare Turnstile）→ degraded 保留，待梯子后重试。
- OpenRouter `/api/v1/models` 200（469 模型，276 含 benchmarks）；huggingface/AA/LMArena 走镜像。

## 5. 热重载（webapp 8000）

- 启动命令带 `--reload --reload-dir /root/workspace/body`
  （uvicorn StatReload 轮询 mtime）。**改 `.py` 保存即自动重启生效**（PRoot 下可靠，已实测触发）。
- 模板热更新：`main.py _render` 内 `templates.env.cache.clear()` 每请求强制重编译 →
  **改 `.html` 即时生效**（不依赖 Jinja `auto_reload` 的 PRoot mtime 判断，不重启进程）。
- `--reload-include "*.html"` 在 StatReload 下**无效**（uvicorn 仅 watchfiles 模式支持 includes），勿依赖。
- `api_server 8080` 无自动重载：改后需手动重启（进程 17048 / `api_server:app`）。
- 改代码后按约定：`py_compile` + 服务自动重载 + 运行时验证（curl/浏览器），不能只静态编译。

## 6. 验证流程（约定）

1. 语法：`/root/monitor-venv/bin/python3 -B -m py_compile <改动的 .py>`。
   PRoot 下 python 字节码缓存可能不失效，验证用 `-B` 或清 `__pycache__`。
2. 热重载：webapp 改 `.py` 保存即自动重启；改 `.html` 即时生效。
3. 运行时：`curl http://127.0.0.1:8000/<page>` 200 + 关键内容；涉及页面用 browser evaluate/截图确认。
4. 交易/模拟盘改动：工作日验证真实开仓与平仓成功路径；周末 `market_closed` 拦截。
5. 多会话可能并行改仓库：编辑前重读文件（`editFile` 校验版本），不覆盖他人改动。

## 7. 服务与运行环境

- webapp 8000：terminal 标签 `webapp-8000-hot`（uvicorn --reload）；日志读该标签。
- api_server 8080：进程 17048（无 reload）。
  （进程号随重启变化，以 `pgrep -af api_server` 为准；当前 17048。）
- MCP：App 侧管理，重连后暴露 **27 工具**（含 `correction_review` 审查 Agent **异步**只读复核：立即返回 `pending`+`task_id`，轮询 `correction_review_status` 取结果；审查完成时**自动预建唤醒**（wake_tasks），AI 查 `wake_due` 发现后处理）。
- 容器：PRoot（Android 宿主），项目 Python 环境 `/root/monitor-venv`，验证用
  `/root/monitor-venv/bin/python3`。
- 慢源缓存：`cached_slow` TTL 内返回缓存，过期立即返回旧值 + 后台刷新（页面不阻塞网络）。
- 模拟盘一次性唤醒任务：`wake_tasks` 表 + MCP `sim_trade(wake_*)`；后台任务丢失后可用
  `wake_relaunch` 一键恢复。
  
8. **军报契约（子 Agent → 主 Agent）**：子 Agent 必须输出结构化 `report`：covered / total / missing / blocked（含原因）/ confidence / direction / conflict_signals，并由 typed code `_build_report(data)` 生成，禁止 LLM 编造。`_aggregate` 与 `run_sim_round` 必须消费 `summary + report`，严禁只取 `summary` 或 `summary[:200]`。
   （实现对照：`report` 另含 `evidence_ids`（`_build_evidence` 回填）；实际实现：`agent_tree._build_report` / `_build_evidence` / `_open_gates` / `SYMBOL_AGENT_MAP`，均在 `body/scheduler/agent_tree.py`。）
9. **覆盖率门槛**：core Agent `covered==0` 或 `covered/total < 0.5` → 对应标的决策降级 hold；context Agent 全量不足 0.5 或全 blocked → 降级 hold。
   （实现对照：当前按 `SYMBOL_AGENT_MAP`（标的→负责 Agent）判定，覆盖 <0.5 降级 hold + `log_event("reject","low_coverage")`；映射外标的不降级（warning）。context Agent 全量不足降级 hold 规则**尚未实现**。）
10. **一致性硬门禁**：`_score_decision_consistency` 不是日志评分，是交易门禁：`score < 60` 拦截 open（记 reject）；60–79 warning 放行；>=80 放行。
11. **反向持仓**：已有反向持仓时，禁止直接 open 反手；必须先 close，再新开仓。禁止 LLM 填 reversal_reason 绕过。
   （实现对照：当前为直接 `blocked opposite_position`（无豁免），不自动先平后开；先平后开需决策层显式 close 再 open。）
12. **归因完整性**：主因表述必须带 typed signals：Beta/相对超额、消息时点窗口、技术量能；新增 `quant_beta_alpha` / `quant_event_timing` / `quant_technical_volume`（均 fail-closed，n<30 blocked；事件无 → `event:None` 非 blocked；量缺失 → `vol_ratio:None`），禁止用 `corr_gold_nasdaq` / `vol_multiplier` 冒充；已在 `_decision_signals` 注入 `beta_alpha`/`event_timing`/`technical_volume` 三键。
13. **模型分层**：统一走 `api.yml` `llm.model`（默认 lite）；已移除强模型限制与 `model_role` 分层（2026-12-12 用户确认），不再区分 decision/recall 角色；仅 LLM 完全不可用时 fail-closed（blocked，不伪造）。
   （实现状态：`_chat` 签名回到 `(system, user, max_tokens, retries)`，无 `model_role`；`_load_env` 只读 `base_url/api_key/model`，无 `decision_model`；`CorrectionAgent` 直接用默认模型审核。）
14. **自相矛盾拦截**：结论偏空却持有多单/开多，必须触发门禁拦截，或明确标记为逆势策略并给出 SL/TP 与最大亏损上限；不得“嘴上不能买、手里继续扛”。
   （实现状态：已由 CorrectionAgent 落地（见 §16）：LLM 判 `consistency_gate.consistent=false` → revise/blocked；typed 硬项（负责 Agent 覆盖<0.5、主因缺归因三键）LLM 放行无效。）
15. **密钥与合规**：api.yml 密钥不得出现在日志、报告、MCP 返回或 LLM Prompt 中；对外 HTTP/MCP/WebUI 保留 AGPL 许可声明。
16. **CorrectionAgent 修正/审计 Agent（2026-12-15 增）**：
   - 位置：ChiefAgent 出草稿之后、最终输出与交易落地之前；独立审计官（红队，不是捧哏）。
   - 权限：只读调用子 Agent/查询工具（`_CORRECTION_TOOL_WHITELIST`，越权 → blocked）；禁下单、禁改 trade_engine、禁覆盖主报告；补查带 evidence_id/as_of；按需补查，禁止无目的全量重跑。
   - 输出：`verdict`=pass/revise/blocked + `errors[]`/`missing_queries[]`/`consistency_gate`/`coverage_summary[]`/`final_instruction`（严格 JSON）。
   - 流程：revise → 主 Agent 按 errors 重写 **无限重试**（无轮数上限；每轮循环开头检查手动终止）；仍 blocked → verdict=blocked + 交易强制 hold；pass → 再进 3.0.1 一致性门禁 + trade_engine。
   - 唤醒（2026-12-18 增，与监控相同逻辑）：审查开始时 `register_wake`（wake_tasks 表）注册任务，AI 查 wake_due/wake_list 了解状态，用 `sim_trade(action='wake_cancel')` **手动终止**无限重试（fail-closed：取消后本轮返回 hold + review_aborted）；审查结束 `wake_fire` 标记完成。
   - 诚实审校标注（2026-12-18 增）：typed 确认方向 ✓ + LLM 环节未跑通（不可用/revise/非法）时，报告审校行标 `_correction_note`：**“typed 确认方向（typed code，无硬项）✓ / LLM 环节未跑通（<原因>）”**，**不冒充“已过审”**；typed 硬项命中 → “typed 硬项拦截，不确认方向”。

18. **LLM 熔断（2026-12-18 增，sensenova 时好时坏）**：`agent_tree._chat` 与 `sub_agents._chat` 均加**熔断**——后端不可用类失败（429/tpm/超时/连接）耗尽重试后熔断冷却 60s（`_LLM_COOLDOWN`），**冷却期内直接返回 None（不调、不重试、不反复提）**；成功调用解除熔断；非重试失败（400/401）不熔断（请求/鉴权问题非后端不可用）。LLM 不可用时各调用方 fail-closed 降级（hold/规则总结），不伪造、不卡死。

19. **事件监听已移除（2026-12-19 用户决定，optimization E-1）**：`event_monitor`/`event_batch_ack` 工具、`event_listener.py`、`data/wake_136.py`、`data/event_batch_ready.json`、`monitor/event_monitor.py` 已**移除**（事件源延迟/增量去重曾致漏报 12-07~12-17 重要新闻，用户决定不用增量监听）；检查事件改用 **news（72h 全量 max_per_source=30）+ policy_events（72h 全量 analyze=true）逐条核对**，不说"无新增"（无变化也要列出关键项/确认无遗漏）。
    - **wake_guard 守护（保留，optimization D-2/B-6）**：`body/external/webui/wake_guard.py` 常驻守护——每 60s 巡检所有 pending `condition` 任务的 `wake_<id>.py` 进程存活（价格条件/定时 wake，非事件监听），缺的用 `trade_engine.relaunch_wake` 自动重启（系统级兜底；`time` 任务到期由 AI 查 `due_wakes` 补触发，不在守护范围）。**B-6（2026-12-18）**：脚本退出 + 对应条件仍满足（标记滞留，AI 已唤醒但未 ack）→ **不盲目重启**（避免反复触发退出）+ 滞留记录超时 600s 告警；条件已清 → 重启脚本（等下次触发）。启动：`terminal start "python3 body/external/webui/wake_guard.py"`。
   - 模型：走 `api.yml` `llm.model`（默认 lite，**移除强模型限制**，用户 2026-12-12 确认）；LLM 完全不可用或输出非法 JSON → `blocked`（fail-closed，不放行）。
   - 日志：`log_event("correction", {round, verdict, severity, errors, missing_queries})`，可追溯。
   - 事件证据规则（2026-12-15 增）：**不得因“非数值证据”把新闻/地缘/政策判 unverified**；只要事件带 `source`/`time`/`evidence_id` 即视为有效证据；**缺的是来源/时间才判 unverified**。
   - 滞后数据降级（2026-12-18 增，optimization A-4/B-3）：外部数据源本身滞后（FRED/宏观 T+1、USDA 按发布日）时，红队**不得以缺实时值判 revise/blocked**；明确为「滞后参考（T+1），边际未知」，作为背景而非确定性主因；禁止拿不存在的实时值卡主 Agent、不因无法补查实时无限 revise；需数据更新后复核 → 建议 `wake_soon` 重审，不阻塞本轮行动。

17. **双轨买点（2026-12-15 增，用户确认）**
   - **价格结构买点**：仅依赖历史价格结构（支撑/阻力/均线/分位）——**只作参考，不得作为唯一买入依据**。
   - **事件驱动买点**：重大新闻/地缘/政策 + 价格确认（突破短期均线 / 放量 / 止跌企稳）→ **即可触发买入评估**；不得只等固定阈值（如 3600/3730）。
   - 两轨并行；固定数值阈值（3600/3730 等）仅作背景参考，**不是买入必要条件**。

18. **新闻/地缘/政策 = 一级证据（2026-12-15 增）**
   - 子 Agent（News/Policy/War/EventRadar/Gold/CrossAsset 等）必须为每条关键事件生成：`evidence_id`、`as_of`、`source`、`confidence`（事件证据契约）。
   - 主 Agent（`_aggregate`/`run_sim_round`）**必须消费这些事件证据**，不得只取历史价格/中位数。
   - 事件证据与数值证据**同权**（一级）；历史统计（中位数/分位）为**背景/二级**。

19. **审查规则修正（CorrectionAgent，2026-12-15 增）**
   - CORRECTION_PROMPT「硬项 1 证据可追溯」改为：数值证据须带 `evidence_id`/`as_of`；**事件证据须带 `source`/`time`/`evidence_id`**，不强制数值。
   - 缺 `source`/`time` 才判 `unverified`；事件带来源/时间/ID → 有效证据（不因非数值判 unverified）。

20. **历史统计降级为背景（2026-12-15 增）**
   - 中位数/历史分位/支撑阻力**只作参考，不得覆盖**当下事件驱动、流动性/政策变化。
   - 买点/归因结论优先：事件驱动 + 流动性/政策 + 价格确认；历史分位仅在无事件时作参考。

21. **工具启用与职责（逐项，2026-12-15 增）**
   - 新闻：`search_news`/`get_latest_news` → 事件列表 + `source`/`time`/`evidence_id`。
   - 政策：`get_latest_policies`/`search_policy` → 政策事件 + `source`/`as_of`。
   - 地缘：`get_event_tag_counts`/`calculate_geopolitical_risk` → 地缘评分 + 事件。
   - 事件雷达：`get_event_tag_counts` → 高影响事件 + 置信度。
   - 黄金：`get_gold_price` → 现价 + 短均线（MA5/10）+ 量能。
   - 流动性：`get_global_liquidity` → `liquidity_state`。
   - 每个子 Agent 输出 `report.events[]`（含 `evidence_id`/`as_of`/`source`/`confidence`）供主 Agent 消费；`_aggregate`/`run_sim_round` 注入事件证据。

22. **买点判定可解释（2026-12-15 增）**
   - 决策必须输出触发买点的**具体证据链**：`事件（evidence_id+as_of）→ 价格确认（突破 MA5/放量/止跌企稳，typed）→ 风控（SL/TP/仓位）`；不能只写“没到买点”。
   - `reasoning` 必须含上述证据链（可追溯）；禁止“未到固定阈值”作为唯一理由。

23. **测试要求（2026-12-15 增）**
   - ①重大利多事件 + 价格企稳但未到固定阈值 → **应触发买入评估**（不得只等 3600/3730）；
   - ②历史中位数偏空但事件驱动偏多 → **冲突处理**（事件驱动优先 + 标注冲突信号）；
   - ③新闻/地缘事件带 `source`/`time`/`evidence_id` → **不判 unverified**；缺 `source`/`time` → 判 unverified。
   - `pytest body/tests/ -v` 全量通过。

24. **高压轨费用与惩罚机制（2026-12-15 增）**
   - **仅高压生存轨（high_pressure）生效**；unlimited 轨（验证胜率）**不扣费、不计息、不冻结**（`apply_cost` 返回 `skipped`）。
   - **统一扣款入口 `apply_cost(account_id, amount, flags)`**：`total = amount × penalty_multiplier`；
     `penalty_multiplier = min(3.0, 1.0 + Σ FLAG_PENALTY[f])`，`FLAG_PENALTY = {correction_blocked:0.5, correction_revise:0.5, no_evidence_id:0.3, counter_trend_no_sl_tp:0.4, low_consistency:0.2}`；
     **允许扣成负**（不拒单）；明细写 `trade_costs`（account_id/ts/kind/base_cost/penalty_multiplier/total_cost/balance_after/debt_after/flags）。
   - **调用点**：`open_position`/`close_position` 前置（开/平仓摩擦税 `OPEN_FEE_RATE×名义价值`，默认 0=关闭，可配）；
     `_correction_gate` 判定 `blocked/revise` 后、`_open_gates` 低一致性/无 evidence_id/逆势无 SL/TP 判定后，各追加 `apply_cost(..., flags=[...])`。
   - **负资金计息**：`cash<0` → `debt_principal = max(·, abs(cash))`、`neg_since` 记录；
     `_settle_interest`：`interest = abs(cash) × debt_rate_daily × elapsed/86400`（默认 0.0005/日，冻结后可提至 0.001/日）；
     结算触发：每次账户读写（`account_summary`/`compute_equity`/`open`/`close` 前置）+ 后台每 ≤1h（`settle_all_active`，`deps-capture` 线程）。
   - **还款先息后本**：`_apply_close_proceeds`——平仓盈利/入金先抵 `accrued_interest`，再抵 `debt_principal`，余进 `cash`；`cash>=0` → 债务清零停止计息（`debt_principal=0`/`accrued_interest=0`/`neg_since=NULL`）；明细写 `debt_events`。
   - **交易限制**：`cash<0`（未冻结）→ 禁止新开仓（`open_position` blocked `negative_balance_no_open`，只能 close/还债）；
     冻结：**连续负资金 ≥24h 或 debt_principal > 初始资金×20%，任一先到** → `frozen=1`（只读，open/close 全 blocked，仅 `account_summary`/`position_detail` 可读；`force=True` 强制结算例外）。
   - **人工解冻 `unfreeze_account(account_id, review_json)`**：需复盘 JSON（含 `review_verdict`/`debt_plan`），typed code 校验；非法/无复盘 → blocked（不自动解冻）；成功 → `frozen=0` + `log_event("unfreeze")`。
   - **typed code computes**：费用/倍率/利息/债务/冻结全部确定性计算，LLM 不参与、不估算；`debt_rate_daily` 非法 → 默认 0.0005；`last_interest_ts` 缺失 → 从 `created_at` 起算。
   - **不推翻**：现有 `open`/`close`/`margin`/强平/`sizing`/`_correction_gate` 全保留；仅在 `open`/`close` 前置加 `apply_cost` + 计息。
   - **MCP 暴露**：`sim_trade(unfreeze|debt|apply_cost)`；`account_summary` 返回 `debt_principal`/`accrued_interest`/`frozen`/`freeze_reason`。
   - **测试**：`body/tests/test_penalty_cost.py`（正常扣费/扣成负/计息/还款先息后本/负资金禁开/冻结解冻/惩罚叠加封顶 3.0）。

25. **情报慢源落库 + 启动 DB 加载（2026-12-17 增）**
   - **问题**：ai_models/tech_frontier/tech_sector 等慢源情报原用进程内内存缓存（`_AI_MODELS_CACHE`/`_TECH_CACHE`/`cached_slow` 的 `_slow` dict），**不落库**；服务重启后缓存清空，必须全量重抓网络（ai_models 约 71s），预热窗口内 fail-closed → blocked（“情报 blocked / 0 条”）。
   - **修复**：情报快照**落库**（`tools.db` `cache` 表 `snap_` 前缀键，`_save_snapshot`/`_load_snapshot`，core_engine）；抓取成功即写快照；内存缓存空（重启）时**先从 DB 快照加载立即可用**（stale-while-revalidate，后台增量刷新），不再 blocked；无快照 + 网络失败仍 fail-closed blocked（不伪造）。
   - **落库源**：`ai_models`（`snap_ai_models`，7 天 TTL）、`tech_frontier`（`snap_tech_frontier`）、`tech_sector`（`snap_tech_sector`，1h TTL，tools_api）。
   - **后台刷新**：`_bg_once`（core_engine）/`_ts_bg_once`（tools_api）同名去重，避免每次调用重复起线程抓网络；`_ts_force_refresh`（tech_sector）删快照后重抓，避开快照兜底分支。
   - **预热并行**：`deps._warm_all` 改 `ThreadPoolExecutor` 并行预热 6 源——落库源从 DB 快照瞬时返回，其余并行抓网络；总时长≈最慢单个源而非串行和。
   - **不推翻 fail-closed**：仍不伪造；无快照且数据不可达 → blocked（原铁律保留）；只是有快照兜底时返回真实旧数据（可追溯 `as_of` 为快照时间）。
   - **测试**：`body/tests/test_source_snapshot.py`（快照读写/重启后从 DB 加载不 blocked/无快照仍 fail-closed）。

26. **商品实时价合理性校验（2026-12-18 增，fail-closed）**
   - **问题**：新浪外盘 hf_ 接口偶发返回自相矛盾价（GC=F 3689.768 < 当日低 3707），此前 `tools_api._commodity_realtime_price` 无校验，异常价直接用于持仓 pnl → 高压模拟盘误显示亏损（用户报告“黄金该回本却显示亏损”）。
   - **修复**：`_commodity_realtime_price` 读取端校验——最新价须落在当日 `[low,high]`（0.1% 容差）**且**相对昨结算跳变 < 5%；异常价返回 None（fail-closed，不用于交易计算、不伪造）。
   - **影响路径**：trade_engine 持仓 pnl（`get_realtime_price` commodity 分支）、wake_engine 条件、get_commodities_history 等比对齐。
   - **fail-closed 语义**：异常价 → `price_ok=False`（显示“价格不可用”，不据此强平），绝不显示错误价；正常价/无 high/low（盘前）不误拦。
   - **测试**：`body/tests/test_commodity_price_guard.py`（8 用例：价<low/价>high/昨结跳变/非正 → 拒用；区间内/无区间 → 放行）。