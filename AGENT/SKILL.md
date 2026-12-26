---
name: finance-macro-router
description: 智能中枢问题路由技能。当收到用户问题、需要决定唤醒哪些子 Agent 组合时使用；按问题类型给出 Agent 组合调用规则与联调规范。含最终形态的 7 大宏观因子层。
---

# SKILL.md — 问题 → 子 Agent 组合调用规则

> 本文件定义**针对不同问题，如何组合调用子 Agent** 的规则，**含最终形态的 7 大宏观因子层**，
> 供 `ChiefAgent` 与使用者在拆解任务时参考。
> 与 `AGENT.md`（职责边界）配套使用：**先查 AGENT.md 定职责，再按本文件定组合。**

## 1. 问题类型 → Agent 组合

| 问题类型 | 典型信号 | 应唤醒的组合 |
|----------|----------|--------------|
| 利率 / 货币政策 | 降息、加息、美联储、利率、决议 | `MacroAgent` + `PolicyAgent` + `FinanceNewsAgent` + `GoldAgent` |
| 非农 / 实体经济 | 非农、PMI、就业、GDP、景气 | `IndustryAgent` + `MacroAgent` |
| 流动性 / 资金流向 | ETF申赎、央行购金、持仓、流动性 | `LiquidityAgent` + `StockFundAgent` |
| 波动率 / 恐慌 | VIX、恐慌、贪婪、波动 | `VolatilityAgent` + `GoldAgent` |
| 供需 / 大宗商品 | 供应、矿产、实物金、去美元化 | `SupplyDemandAgent` + `GoldAgent` |
| 突发事件 / 黑天鹅 | 灾害、气候、疫情、罢工、冲突 | `EventAgent` + `WarNewsAgent` |
| 政策发布 / 财政监管 | 财政部、监管、税制、财政支出 | `PolicyAgent` + `MacroAgent` |
| 汇率 | 美元、人民币、日元、欧元、贬值、升值 | `ForexAgent` + `PolicyAgent` |
| 地缘冲突 | 战争、俄乌、中东、制裁、地缘 | `WarNewsAgent` + `GoldAgent` |
| 黄金避险 | 黄金、金价、贵金属、避险 | `GoldAgent` + `ForexAgent` + `PolicyAgent` |
| 股票 / 基金行情 | 股票、股价、ETF、纳斯达克、港股 | `StockFundAgent` + `TechNewsAgent`（科技股） |
| 科技产业 | AI、算力、半导体、芯片、英伟达、突破 | `TechInnovationAgent` + `TechNewsAgent` + `StockFundAgent` |
| 全球综合推演 | "对黄金和A股/全球有什么影响" | `PolicyAgent` + `ForexAgent` + `GoldAgent` + `StockFundAgent` + `FinanceNewsAgent` + `TechInnovationAgent` |
| 概率推演 / 未来价格区间 | 未来、概率、推演、会跌到、价格区间、蒙特卡洛、模拟 | `PolicyAgent` + `GoldAgent` + `FinanceNewsAgent`（生成 `event_shock`；ChiefAgent `_monte_carlo_link` 取价+自身日波动率+shock → `quant_monte_carlo` 概率区间；命中 `MC_INTENT_KEYWORDS`） |
| 利率决议 / Price-in | FOMC、加息、降息、利率决议、CPI、非农 | `PolicyAgent`（CME FedWatch 加息概率 + 预期差 `quant_expectation_gap`）+ `GoldAgent` + `MacroAgent`（符合预期+单边趋势 → 利空出尽反转） |
| 周期共振 / 长线 | 周期、康波、基钦、朱格拉、共振、经济周期、长线、大级别、拐点、衰退 | `MacroCycleAgent` + `MacroAgent`（相位/共振由 `cycle_calc` typed code 算，LLM 只定性推演） |

> 组合映射与 `ROUTE_RULES`（`agent_tree.py`）一致；科技产业/全球推演组合含已实现的 `TechInnovationAgent`。
> 宏观因子组合（上表新增 6 类）含 `PolicyAgent` 复用扩充（财政监管）与新增 6 因子 Agent；概率推演/利率决议组合走预期差引擎（[expectation_gap_prompt.md](../expectation_gap_prompt.md)）。

> **门禁规则（2026-12-15 增，typed code 硬门禁，模拟盘开仓前）**：子 Agent 军报（`report`：covered/total/confidence/blocked/evidence_ids）
> 完整注入汇总与决策（禁止 `[:200]` 截断）；负责标的的 Agent 覆盖率 <0.5 → 该标的降级 `hold`（`low_coverage`）；
> 决策一致性 score<60 → 拦截（`inconsistent_with_signals`），60-79 warning 放行，≥80/None 放行；
> 同 symbol 反向持仓 → 一律拦截（`opposite_position`，无豁免）；
> reasoning 含「主因/核心/因为/归因」但归因三键（`beta_alpha`/`event_timing`/`technical_volume`）全缺 → 拦截（`attribution_incomplete`）。
> 详见 [AGENT.md](AGENT.md) §3.0 与 §3.0.1。
> **审查链（2026-12-15 增）**：草稿/拟执行决策出后 → `CorrectionAgent` 红队复核（`pass`/`revise`/`blocked`，
> 交易动作非 `pass` 一律 `hold`），MCP 工具 `correction_review`；详见 [AGENT.md](AGENT.md) §3.0.3。

## 2. 组合调用规则

- **单域问题**：唤醒主域 Agent；若其结论依赖宏观背景，叠加 `PolicyAgent` / `ForexAgent` 作背景。
- **多域联动问题**（含两个以上资产类别或跨市场）：按 §1 组合，**必须包含 `ForexAgent` + `PolicyAgent`**，
  以体现「汇率异动 + 多国政策 + 多国股市」的全球联动（`TRANSMISSION_MATRIX_RULE`）。
- **科技突破影响风险/避险资产**：必须**同时**覆盖科技侧（`TechInnovationAgent` + `TechNewsAgent`）
  与黄金侧（`GoldAgent`），才能推演跷跷板 / **吸血效应**（科技股↑ 黄金↓，`TECH_SIPHON_RULE`）。
- **无关键词命中**：`ChiefAgent` 默认唤醒 `FinanceNewsAgent` + `StockFundAgent`。
- **宏观因子按需并发**：`ChiefAgent` 根据问题内容按需并发调起对应因子 Agent（如「非农对大盘」→
  `IndustryAgent` + `MacroAgent`）；单因子问题只唤醒主因子 Agent，必要时叠加关联背景。
- **宽口径展望最低情报包（2026-12-21）**：后续/接下来/未来走势/市场情况/涨跌趋势类指令确定性补齐 FinanceNews、Policy、Gold、StockFund、GlobalLiquidity、Forex、CrossAsset、Volatility、Macro；逐条事件以 evidence_id + source + time + URL 注入汇总和模拟交易，不得只消费 Agent 短摘要。
- 军报覆盖按异构返回结构识别；慢源刷新 blocked/error 不覆盖最后有效缓存并显式标 stale。CorrectionAgent revise 最多 2 轮，补查结果回灌审查与重写上下文。

## 3. 唤醒与汇总流程

1. `ChiefAgent` 读取 `AGENT.md`，拿到可用 Agent 与职责边界（`_agent_context()`）。
2. LLM 规划：基于 §1 组合规则 + 用户问题，输出需唤醒的 Agent 列表（只输出 JSON 数组）。
3. 并行唤醒：各子 Agent 只经 `tools` 白名单取数 → 各自总结。
4. 汇总：`ChiefAgent._aggregate` 注入大宗商品 / 地缘背景（`macro_context`），要求全局联动 + Mermaid 图表
   （`MERMAID_OUTPUT_RULE`），输出**四板块**精炼结构化报告（`REPORT_SECTORS`）：
   宏观与政策 / 地缘与汇率 / 科技与产业 / 大类资产推演（黄金 · 股市）。

## 4. 边界

- 组合仅限 `ALL_AGENTS` 中已注册的 Agent（最终形态：**22 个**——12 个领域 + 6 个宏观因子 + `CrossAssetAgent` + `MacroCycleAgent`（第 20，周期/长线路由）+ `SimTradeAgent`（第 19，模拟盘交易，**不参与问题路由组合**）+ `ReflectionAgent`（第 21，经验微图复盘）+ `AgricultureAgent`（第 22，农业情报），全部已实现）。
- 每个 Agent 只在其 `tools` 白名单内取数；汇总不编造、不给投资建议。
- 问题含硬敏感词（战争 / 死亡等）时先脱敏再送 LLM。

## 5. 数据源与缓存状态（2026-12-10）

- `get_commodities`：9 商品（能源/金属/农产品/另类）行情，yfinance 首选 → 新浪 hf_ 回退；含日内高/低与近5/20日（新浪外盘全量日 K 等比缩放对齐实时价）；**COMEX 铜新浪单位为美分/磅，已 `sina_factor=0.01` 换算**；比特币无外盘历史。
- `get_global_liquidity`：DXY/美债/比特币/黄金期货；yfinance 被墙回退新浪（DXY/黄金/BTC）+ 东财美债（10Y/30Y）；3M 诚实不可用。
- 慢源缓存 stale-while-revalidate：`get_commodities`/`get_global_liquidity` TTL 180s、`deps.cached_slow` TTL 600s，过期立即返回旧值 + 后台刷新，页面永不阻塞网络。
- 商品/流动性/宏观·地缘启动预热（`comm-warmup`/`web-warmup`）；topbar 活动状态指示（`/api/activity` + 前端 2s 轮询）。
- 东财外汇限流重试（列表 4 轮、K 线 5 轮长退避）；legulegu PE 504 待上游恢复。
- **数据源健康看板 `/sources`**：读 `source_health` 表全部源（正常/异常/陈旧/未确认告警 + 失败原因/最后更新时间）；`source_health.record(源名, ok, reason)` 登记（宏观/外汇/新闻 `news:<源>`/港股日K `stock:hk-kline`）；**error→ok 翻转自动调 `alerts.resolve_source` 推绿色「已恢复」告警**（先确认该源故障告警，再插 level='ok'；不要求此前发过告警；10 分钟去重）。
- **服务端告警**：`alerts.add_alert(source, message, level)` 写 `tools.db.alerts`（WAL；同 source+message 10 分钟去重）；`pending_count()` 取总数（**勿用 `len(get_alerts(limit=1))`**）；`hint(e)` 取异常最后一行作摘要；四个守护主循环兜底异常已埋点（含 `YFRateLimitError`/LLM 超时）；腾讯 ifzq 失败告警带现场出口 IP（`api.ip.sb`，5s 超时）+「请尝试切换网络或者稍后自动重试」。
- **LLM 重试上限**：分析失败不 `mark_seen`（下轮重查），`llm_retry.attempts` ≥ 3 后 `mark_seen(news_id, 0)` 永久跳过，防坏新闻吃光每轮预算；成功时 `mark_seen` 内清计数。
- **config.yml（根目录）+ `body/external/webui/server_config.py`**：管「怎么跑」（间隔/重试/缓存 TTL/预算），`get('a.b.c', default)` 点路径取值（mtime 缓存热加载，**改文件即生效无需重启**）；`api.yml` 继续管「连哪里」（源地址/密钥/模型名）。`SCHEMA` 22 项是设置页来源 + 写回白名单（两段路径校验，`bogus.x`→未知参数、越界→范围报错）；`set_value` 行级替换**保留注释**。**已接入**：alerts 去重窗口、source_health 陈旧阈值、analyzer 预算/重试/间隔/保留期（从 api.yml 迁入）、news/stock/fund 轮询间隔、detail_fetcher 抓取间隔、tools_api 商品/流动性 TTL、relationship 矩阵/监控标/相关性 TTL、deps 慢源 TTL。
- **服务端设置页 `/settings`**：侧边栏入口（i-config 齿轮已新增 sprite）；`GET/POST /api/settings` 分组渲染 + 白名单范围校验保存；保存后热生效（实测 alert_poll_ms 4000→5000 config.yml 变更 + 前端注入即时更新）。**坑**：模板变量勿用 `groups`（Jinja 内置名冲突）、dict 用 `g['items']` 下标（`.items` 解析为方法对象）。
- **通知改版**：① toast 移**左上角**（sidebar 右侧/topbar 下方；窄屏靠左）；② **「全部确认」无响应已修**（`.alert-toast__ackall` 补 `pointer-events:auto`——容器是 `pointer-events:none` 且按钮为直接子元素，否则点击落空）；③ **10s 自动消失**（`alerts.toast_ttl_sec` 可配），只隐藏不确认、topbar 计数保留；ack 后立即重拉。前端参数经 base.html `window.__SERVER_CONFIG__` 注入（热生效）。
- **通知改静默 + 状态按钮弹窗（后续需求，**替代上面 toast**）**：不再自动弹 toast；topbar 状态改**按钮**（宽高固定 150×30，无告警隐藏，红「⚠ 服务端告警 N 条」/绿「✅ 部分数据源已恢复」）；点击弹**通知弹窗**（遮罩+panel，transition 开合动画），内容 = 每条 tag/消息/时间/单条 ✕ + 底部全部确认；轮询时弹窗打开自动同步；确认后立即重拉。
- **api.yml 配置弹窗（settings 页）**：「API 配置」按钮 + `#apiconfig-modal`（textarea 全文 + 保存）；`GET/POST /api/apiconfig`（空/非法 YAML 报错，校验后写回）；**`apiconfig.py` 改 mtime 热加载**（原缓存一次，现改文件即热生效）。
- **运维坑：uvicorn --reload 重启需杀 worker 子进程**——worker 是 `multiprocessing.spawn` 子进程，杀 reloader 主进程不会杀它（变孤儿 ppid=1 继续占端口服务旧代码，表现为改代码重启后仍 404/旧模板）。定位 `ps -eo pid,ppid,args | grep spawn_main`（`--multiprocessing-fork`）按 PID 杀。PRoot 里 `lsof/ss/fuser` 不可靠。
- `relationship_matrix`（body/core/crawler/relationship.py，确定性非 LLM）：规则 A/B/C 判定 + 流动性状态（宽松/紧缩/混沌）+ 传导链 graph + 黄金纳指 30 日相关性（yfinance 限流时诚实 fail-closed）；供 WebUI `/api/relationship_matrix`、MCP 工具、CrossAssetAgent 三方复用同一来源。**MCP 监控标的**（`body/core_engine.DEFAULT_QUERIES` 股票/基金/黄金ETF）读入传导链为展示节点（`_default_watched` 惰性加载默认组合 + `_watched_quotes` 经 `search_asset` 取实时方向；现货 XAU 不重复）；MCP 工具 `relationship_matrix(hours, watched)` 可传逗号分隔标的覆盖。**watchlist 动态监控（2026-12-09 增）**：`data/tools.db` 表 `watchlist`（`get_watchlist`/`add_watch`/`remove_watch`，kind/name 由 `search_asset` 解析，表外标的走 `_sina_quote` 新浪实时直查）；`_default_watched` = watchlist（优先，dynamic）+ DEFAULT_QUERIES（兜底）；WebUI `POST /api/watchlist` + Tab3「加入监控」输入框/「移除」按钮（app.js `watch-add`/`watch-remove` 调 reloadPoll 重载 partial）。**热启动 + 全站加监控（2026-12-09 增）**：`relationship_matrix` 默认路径 stale-while-revalidate（TTL 300s，`_compute_matrix`+`_refresh_matrix`，显式 `watched` 不缓存）+ lifespan `relationship-warmup` 预热；`add_watch`/`remove_watch` 后 `_invalidate_matrix()`；`_default_watched._add` 大小写去重；股票列表每行 + 详情标题旁「加入监控」按钮（`watch-add-symbol`，`stopPropagation` + 变「已监控」禁用，tr `go` 跳过）；Tab3 输入框/按钮复用 `.input`/`.btn--primary`。**热重载 + 传导链 CSS + 冷算提速（2026-12-09 增）**：`.rel-*` 传导链卡片改主题 CSS 变量（`--surface-2`/`--border`/`--up`/`--down`/`--down-soft`/`--radius-sm`）；`_watched_quotes` 并发 6 线程 + TTL 60s、`_gold_nasdaq_corr` TTL 300s、`_compute_matrix` 六路并发（冷算 21s→14s）；uvicorn `--reload --reload-dir monitor`（StatReload，start_all.sh/.bat 已内置，改 `.py` 自动重启）；README 已更新（热重载/MCP 8 工具/Agent 18/测试 82/watchlist）。**持久化缓存 + 股票覆盖（2026-12-09 增）**：`tools.db` 表 `matrix_cache`（单行 JSON，`_load_matrix_cache`/`_save_matrix_cache`/`_clear_matrix_cache`）——重启后首访读旧值快返回 + 后台刷新（实测重启后预热期 partial 0.044s，不再 19s 冷算）；`_invalidate_matrix` 清内存+DB；`_compute_matrix`/`_refresh_matrix` 成功写 DB。股票列表加日/欧/亚太/美洲代表性个股（美股 ADR 新浪 gb_：TM/SONY/NTDOY/MUFG/ASML/SAP/SIEGY/NSRGY/TSM/BABA/VALE/PBR/SHOP/AMX，stock_engine STOCKS 清单；日股 5/欧股 8/亚太 3/美洲 5）。**股票清单数据化 + 大幅扩充（2026-12-09 增）**：生成 `body/core/data_engine/stocks_defs.json`（161 只：美股 82/A股 22/港股 35/日股 4/欧股 7/亚太 7/美洲 4，含美股 ETF/科技/金融/能源/消费/医疗/工业/通讯 + 港股 35 + ADR 9；境内无美股/港股全量列表源不伪造全量）；stock_engine `STOCKS` 删内嵌硬编码改 `_load_stocks_defs()` JSON 加载；港股行情 `fetch_realtime` 修正（`startswith("hk")`）；港股日K `fetch_daily_hk`（腾讯 ifzq，行取前 6 列/501 空返回不阻塞行情）；港股统一 `hk00xxx`（tools_api `GLOBAL_INSTRUMENTS_DB` 0700.HK→hk00xxx + `_find_asset` 旧代码兼容 0700.HK→hk00700 + stock.db 删旧 0700.HK 去重）；实测 stock_latest 美股 82/港股 36（35 新+^HSI）/欧股 11/亚太 8/日股 5/美洲 5，WebUI 港股 36 条无重复，pytest 82 passed。**坑**：腾讯 ifzq 日K 被 WAF 拦（`waf.tencent.com/501page`）港股日K 临时缺（WAF 解封后补，行情新浪正常）；**切出口网络（关 Wi-Fi 用流量）后 501 立即恢复 200**（35 只港股日K 一次补齐）。**服务端异常告警通道（2026-12-09 增）**：`body/external/webui/alerts.py`（`add_alert`/`get_alerts`/`ack_alerts`）写 `tools.db` 表 `alerts`（WAL 并发安全；同 source+message 10 分钟去重）；`/api/alerts` + `POST /api/alerts/ack`；topbar `#alerts-status` + `#alert-toasts`，app.js 每 4s 轮询弹 toast（最多 3 条 + 全部确认）；已埋点 stock_engine（行情失败/本轮 N 只处理失败/港股日K 腾讯 WAF）、news_engine（源采集失败）、analyzer（LLM 失败）、tools_api（yfinance 限流回退）。**热重载为 StatReload**（未装 watchfiles）：mtime 轮询，**检测有秒级延迟**，`touch` 该 .py 可强制触发。
- **Monte Carlo 概率推演（monte_carlo_prompt.md，Agents propose / typed code computes）**：`body/_shared/quant/monte_carlo.py` `daily_volatility`（标的自身日线日收益 std，窗口 120）+ `monte_carlo_price_paths`（GBM numpy 向量化 + `event_shock` + 5/50/95 分位 + `probability_up` + PIL 区间图；稳态 5ms/10000 次；非法/样本不足/零方差 fail-closed `blocked`）。`tools_api` 桥接 `quant_monte_carlo` + `quant_asset_volatility`（yfinance 限流回退新浪外盘期货 `_sina_global_hist`；GC=F vol≈1.59%、n=2589）。`event_shock={"prob","drift_shift","vol_multiplier"}` 由 News/Policy 类 Agent（`emits_event_shock=True`：FinanceNews/TechNews/WarNews/Policy）在**推演指令**（`MC_INTENT_KEYWORDS`）时经 LLM 推理（非推演指令零 LLM 成本）；ChiefAgent `_monte_carlo_link` 取价（黄金现货）+ 自身日波动率 + shock → `quant_monte_carlo` → 报告「概率推演」段 + evidence 总线项；任一环失败确定性降级，不伪造数值。验收 pytest **88 passed**（新增 `tests/test_monte_carlo.py` 6 用例：4.1 性能/4.2 A-B 对比/fail-closed/波动率/渲染/可追溯）。
- **图表与数据覆盖增强（2026-12-09 增）**：中文字体（文泉驿微米黑 `data/fonts/wqy-microhei.ttc`，`_cjk_font()` 加载，缺失回退）；`_render_chart` RGBA 半透明带 + 150 条灰色样本路径 + 底部图例（模拟路径/5%~95%/50% 中位/当前价）+ 标题/副标题（当前价/上涨概率/模拟数×天数）+ 右侧 5/50/95 标注 + Y 轴自适应小数位（<10 两位/<100 一位/否则整数）。`_asset_hist_closes` 加 A股/指数/ETF（sh/sz 新浪 `CN_MarketDataService`）+ 美股（新浪 `US_MinKService`）日K 回退（yfinance 限流/空时境内可算）；实测 sh510300 vol≈1.24%、NVDA vol≈4.17%。
- **MCP 注册（2026-12-09 增）**：MCP 第 14 个工具 `monte_carlo(asset, days, simulations, current_price, prob, drift_shift, vol_multiplier, render_chart)`——`core_engine.fetch_monte_carlo` 惰性加载 body/monte_carlo + tools_api（sys.path 需插入 body/，因 tools_api plain import activity/monte_carlo）；取当前价 + 自身日波动率 → 5/50/95 分位 + 上涨概率 + 可选图；fail-closed。三字段 prob/drift_shift/vol_multiplier 直接构成 event_shock。**坑：MCP server 是 AiCode 管理的 stdio 进程，改 mcp_server.py/core_engine.py 需重启进程才生效（杀旧 PID 后 AiCode 不自动重启，需 App 重连 MCP/重开会话）；工具列表 13 → 14。
- **增强层（§六，2026-12-10）**：`monte_carlo_price_paths` 加 `returns`/`vol_model`/`jump` + `event_shock.decay_rate`；6.1 衰减（decay_rate>=0，作用于事件增量，默认 0 基线）；6.2 Bootstrap（`quant_asset_returns` 桥接 + returns 重采样，MIN=60 样本不足 blocked）；6.3 GARCH（`vol_model="garch"` 需 arch 库——**本容器不可装**（无 cc/gcc + 无 aarch64 轮子），恒回退 hist + 降级日志，用户确认不装）；6.4 跳跃（`jump` 泊松叠加默认关）；fail-closed 校验。验收 pytest **92 passed**（新增 test_6_1~6_4 四用例）。
- **预期差引擎（2026-12-10，任务文件 expectation_gap_prompt.md）**：宏观日历（华尔街见闻，`api-one-wscn.awtmt.com/apiv1/finance/macrodatas`，境内可达/结构化）= 绝对预期差（forecast vs actual typed 判定）；新闻文本 = 市场情绪偏向（鹰/鸽 + FedWatch 概率）。`tools_api.get_market_consensus` + `quant_expectation_gap`（映射表硬编码，meet+down→+0.01/×1.15 空头回补；pre_trend 由 `get_commodities_history` 7日/3%/80% 真值判定，非 LLM）。防幻觉：双源任一缺 → blocked，不 LLM 填补。PolicyAgent.role 三分法 + 反转铁律逐字；MacroAgent.role 三分法。三段式报告（因→变量→果）在 `_monte_carlo_link`；typed code 数值覆盖 LLM。验收 pytest **98 passed**（新增 test_expectation_gap.py 6 用例）。**
- **CME FedWatch 接入（2026-12-10，§九）**：`tools_api.get_cme_fedwatch_consensus()` —— CME QuikStrike（`cmegroup-tools.quikstrike.net`，境内可达，必须带 Referer/Origin）+ 3h SQLite 缓存（`_consensus_cache_get/set`）；`_cme_parse` 解析 hike_25bp_pct/hold_pct；成功 → `price_in_pct=hike_25bp_pct`；403/429/超时 → 降级华尔街见闻宏观日历（gap）+ ForexFactory；全失败 blocked。**Price-in**：hike>90% 且 gap=meet → 强制「利空出尽」反转（drift 小幅正 +0.01），独立于 news 环。PolicyAgent.role/tools/gather（et==fomc）挂载；`_monte_carlo_link` 报告始终显示 CME 概率。验收首次出站 3.1s / 二次缓存 0.05s + 真实联调三段式，**104 passed**（98+6，新增 test_fedwatch_consensus.py）。**
- **CME FedWatch 增强（2026-12-10，用户确认）**：① MC 概率普遍加权 —— `_monte_carlo_link` 非 Price-in 时也按“市场已部分计价”折减剩余冲击（drift × (1 − hike/100)）+ 事件概率下限=计价概率；Price-in（>90%+meet）保留强制反转（不折减）。② MC 工具注册 —— `core_engine.fetch_monte_carlo` 加 `use_fedwatch` 参数（自动取 CME 概率参与，结果含 fedwatch 字段）；MCP `monte_carlo` 工具加 `use_fedwatch` 参数；另 MCP 第 15 工具 `cme_fedwatch`（`core_engine.fetch_cme_fedwatch` + `mcp_server.cme_fedwatch`）。③ WebUI 单开页 `/fedwatch` —— 数据卡（下次会议/加息25bp/维持/目标区间/数据时间/来源）+ Price-in 徽章 + 降级 gap + 内嵌 MC 推演（fedwatch 概率作事件概率）；导航“宏观与工具”组新增“CME FedWatch”（i-fed 图标）；partial 每 60s 刷新。**105 passed**（+test_fedwatch_probability_weighting）。**
- **FedWatch 合并 Tab3「宏观传导」+ 两个修复（2026-12-10 追加）**：① 合并（用户确认）——撤销 /fedwatch 单开页，并入 factors 页 Tab3（新建 `partials/factors_macro.html`：FedWatch 区块 + 关系与传导 区块两独立 include 并列，FedWatch 不嵌进关系与传导 partial；Tab3 改名“宏观传导”；`_relationship_ctx` 加 fw/mc）。② 概率推演“暂不可用”bug——`quant_monte_carlo` 成功返回无 status 字段，模板 `mc.get('status')=='ok'` 恒 False；改判定 `mc.get('median_50pct') is not none`。③ 电脑端 topbar 缺失——theme.css `.topbar{display:none}`（>900px 隐藏）→ 宽屏默认 `.topbar{display:flex}` + `.topbar-activity`/`.topbar-alerts` 样式（电脑端显示空闲/通知/刷新）。**
- **就业拓展 + MCP employment 工具（2026-12-10 增，§九）**：就业面板 US/CN → **11 国/地区**（US/CN/DE/FR/EU/JP/GB/KR/AU/CA/HK）；`macro_data.EMPLOYMENT_IDS` 分组扩展。数据源：FRED 国际失业率（德/法/日/英/韩 `LRHUTTTT*M156S`）+ 日本就业 `LFACTTTTJPM647S` 进 `FRED_IDS`（轻量 `ingest_fred`）；**欧元区 Eurostat `une_rt_m`（EA21 季调 SA）**（FRED OECD 欧元区 `LRHUTTTTEZM156S` 停更 2023-01，弃用；`ingest_eurostat_unemployment` 解析稀疏 dict）；澳/加/港 akshare `macro_*_unemployment_rate` 并入 `ingest_employment`（现值列升/降序不定，按日期归一）。**MCP 第 16 工具 `employment(country, spark_points)`**——`core_engine.fetch_employment` 惰性加载 body/macro_data + `mcp_server.employment`，返回 11 国就业指标最新值/前值/走势，非法值回退 us，无数据 blocked。与 WebUI 面板同一来源。验收 pytest **112 passed**（新增 `tests/test_employment_extension.py` 6 用例）；WebUI 11 国渲染 + 工具层直调信封正常；美国 8 条就业此前 0 点已补跑入库。
- **多周期共振 + 宏观周期研究室（2026-12-10 增，§九）**：`body/core/crawler/cycle_calc.py` 新建（纯函数 numpy 滤波）——康波/基钦/朱格拉/库兹涅茨相位由真实 FRED 序列（美实际 GDP `GDPC1` / 欧元区 `CLVMNACSCAB1GQEA19` / 日本 `JPNRGDPEXP` + 美联邦基金 `DFF` + M2 `M2SL` + 工商业贷款 `BUSLOANS` + 总信贷 `TOTLL` + 欧元区 HICP `CP0000EZ19M086NEST`）H-P / FFT 带通推导（`FRED_IDS` 追加 8 条 + `FRED_YOY` 加 `EZ_HICP_IDX→CPI_YOY_EZ`；新增 `get_series_full`）；达利欧债务周期（债务/GDP × 利率）与普林格阶段（增长×通胀×利率）为 typed code 规则判定；历史节点 6 个（1929/1973/1979/2000/2008/2020）硬编码事实库，节点状态按真实序列算；康波 79 年窗口无 FFT 频点 → H-P 大 λ 近似 + 置信度「低」（诚实）。**MCP 第 17 工具 `macro_cycle(economies, with_curves, render_chart)`**——`core_engine.fetch_macro_cycle` + `mcp_server.macro_cycle`；**WebUI 独立页 `/macro-cycle`**（base.html 导航 i-cycle + 模板 pages/macro_cycle.html + 图片路由 `/data-img`）；`MacroCycleAgent` 第 20 个子 Agent。**经济体扩展（2026-12-10，3 → 18 个）**：9 个到当前 us/eu/jp/cn/de/uk/fr/kr/ca——中国经东方财富累计同比重建纳入（基钦/朱格拉/库兹涅茨可算，康波 20 年 fail-closed），德/英/法/韩/加/澳/印尼经 **OECD SDMX** 季度实际 GDP 到 2026Q3（`ingest_oecd_gdp`，限流严需退避+限抓），意/西/荷/瑞典/墨待补齐，印/巴非 OECD 且 FRED 404 暂无季度源，均诚实 fail-closed。**踩坑：PRoot + uvicorn + OpenBLAS 多线程 segfault**（worker 变僵尸、服务 000）→ 启动需 `OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1`；TestClient 触发 lifespan 后台线程 segfault，pytest 路由 200 用 curl。验收 pytest **120 passed**（新增 test_macro_cycle.py 8 用例）；页面三块渲染（canvas×2 + 大图 2400px）+ `/data-img` 大图 HTTP 200。
- **侧边栏收纳条 + 一键关机（2026-12-10 增）**：base.html 侧边栏改三段式（顶部 brand 固定 / 中部 `.nav-scroll` 仅分类滚动 / 底部 `.side-foot` 状态+开源+**关闭服务按钮**）；3 个 `.nav-group` 改可折叠收纳条（互斥手风琴，初始仅展开含 `.nav a.active` 的分类）；`#shutdown-modal` 确认弹窗（关机≠清空数据文案，取消/Escape/遮罩关闭）；`POST /api/shutdown` 延迟 0.6s 发 SIGTERM 优雅停机（只停 Web 服务进程不动数据，后台 daemon 独立不受影响）；start_all.sh 去 `--reload`（PRoot 下 StatReload worker segfault 源头）+ env 锁单线程。验收：浏览器实测互斥展开/初始仅激活项展开/弹窗开·取消·Escape·视觉/**真实关机端到端（POST 200→优雅停机 exit 143 无 segfault→curl 000）**→重启全页 200。
- **WebUI 体验修正（2026-12-10 增）：改名 / 文字换行 / 就业下拉**：① 页面更名「宏观周期研究室」→「宏观周期」（`base.html` 导航项 + `main.py` 路由 `title`）。② `theme.css` `.sec-note` 去 `white-space:nowrap` + 加 `min-width:0`，修长说明文字不折行撑宽页面（宏观周期页实测横向溢出 121px→0，全局生效，扫 4 个代表页页面级溢出均 0）。③ `partials/macro_strip.html` 就业国家从 11 个横向 `.chip` 改单个 `<select class="select">`（保留 htmx，`hx-trigger="change from:select"`），与全站下拉范式一致。验收：py_compile + jinja 解析通过；重启后相关页 200；浏览器选「中国」就业面板 htmx 更新成功、页面溢出 0、侧边栏与标题均显「宏观周期」。
- **周期页相位网格 + GDP 对比多选（2026-12-11 增）**：① 相位网格加 `stats--phase` 类，theme.css 用 `.stats.stats--phase`（提高特异性，否则被早定义 `.stats` 的 `display:grid` 压掉）固定 2 列 + `@media(max-width:560px)` 单列，修窄屏周期名/数值 ellipsis 截断（实测 412px 单列、截断 0）。② GDP 对比加「经济体多选」下拉（后端 `_macro_cycle_ctx` 改传 `list(CYCLE_ECON_SOURCES)` 返回 18 国曲线；前端勾选面板默认核心 9 国，勾选即时重绘 + 标签更新 + 点外部关闭）。实测 18 选项、勾选澳大利亚 series 9→10、溢出 0。300 DPI 大图仍美国为锚（多国需重写渲染器，未动）。验收 pytest 119 passed（1 failed=test_ingest_macro_calendar_mock 既有无关）。

## 6. 模拟盘交易决策与一次性唤醒任务（2026-12-11 增）

- **模拟盘决策（`ChiefAgent.run_sim_round(instruction, mode)`）**：唯一交易决策者——唤醒子 Agent 取情报 + 只读账户（`SimTradeAgent` 第 19 个，白名单只读 `get_account_summary`/`get_position_detail`，禁交易）→ LLM 输出**结构化**决策（JSON）→ `trade_engine` 确定性落地 → 记决策链（`events`：intel→decision→mcp_call→execution）→ 高压强平/达标。唤醒组合含 `SimTradeAgent` + 情报 Agent（GlobalLiquidity/EventRadar/SupplyDemand/Narrative/Industry/Liquidity/Gold/TechNews/Event/Policy/FinanceNews/Volatility/Forex/Macro/StockFund/TechInnovation/WarNews/CrossAsset）。
- **自动交易已移除（T22）**：无每 10 分钟守护线程自动开/平仓；交易全权由人工（WebUI `/sim-trade` 买卖/平仓）或 AI 决策触发（`/api/sim-trade/step` 手动推演一步、MCP `sim_trade(action="sim_round_step")`）。
- **一次性唤醒任务（AI 自唤醒）**：AI 用 MCP `sim_trade(action="wake_soon", instruction, in_seconds / trigger_at, condition, title)` 注册 → 得 `task_id` + `sleep_seconds` → 再用**内置 terminal 工具**起后台任务（`notify=true`、`command="sleep <N>"`、`title="wake-<task_id>"`）→ 到点 AiCode **自动通知 AI 会话（唤醒一次）** → 执行 `instruction` → `sim_trade(action="wake_fire", task_id=...)` 标记（一次性、幂等）。**关键约束：MCP 服务端不能主动唤醒 AI**（协议约束，服务端只能响应客户端调用）；**进程重启导致后台任务丢失时**，AI 调 `sim_trade(action="wake_due")` 补触发。
- **监控条件唤醒（`sim_trade(action="wake_condition")`）**：AI 用 MCP `sim_trade(action="wake_condition", condition=..., instruction=..., title=..., poll_interval=..., timeout_sec=...)` 注册监控条件任务（`trigger_type=condition`）→ 得 `task_id` + `poll_command` → 用**内置 terminal 工具**起后台任务（`notify=true`、`command="<poll_command>"`、`title="wake-<task_id>"`）→ 脚本每 `poll_interval` 秒调 `wake_engine.evaluate_condition` 判定 → **条件满足 exit 0 → AiCode 通知唤醒一次**；`timeout_sec>0` 超时 exit 1（不触发）。条件支持数值比较（`price`/`gold_spot`/`vix`/`fedwatch_hike`/`equity`）与等值判定（`liquidity_state`），取不到数据 fail-closed（不误触发）。
- **MCP 工具（并入 finance-macro server，共 25 工具）**：模拟盘 1 个统一入口 `sim_trade`（`action=open|close|summary|detail|sim_round_step|wake_soon|wake_fire|wake_list|wake_due|wake_cancel|wake_condition` + mode/symbol/side/qty/leverage/profit_target_ratio/position_id/close_all/instruction/in_seconds/trigger_at/condition/title/poll_interval/timeout_sec/status/task_id）；`core_engine.fetch_trade` op=`open/close/summary/detail/sim_round_step/wake_soon/wake_fire/wake_list/wake_due/wake_cancel/wake_condition`。
- **提前结束 / 强平修复（2026-12-17，高压轨无法结束根因修复）**：黄金期货「结算暂停」（`market_closed`）时段提前结束平仓被拒，但 `early_close` 仍强制 `end_round` → 「账户 ended 但持仓残留」，残留浮盈超目标 → `check_round` 高频判定 `target_reached`（每 0.5s `force_close_all` 失败 + 重复 `end_round`，events 写放大 → 网页变慢）。修复：
  - `early_close_round(force)`：**提前结束 = 强制结算**（2026-12-17 用户确认：提前结束 = 盘失败，强制平仓结算，不因闭市失败/等待）——WebUI `/api/sim-trade/early-close` 传 `force=True`（绕过闭市+脏entry，闭市用最后可得价，无价才拒）；`force=False`（内部调用）平仓失败（闭市/无价/脏价）→ **不 `end_round`**（`close_failed`，账户保持 open，防残留）。
  - `end_round`：**幂等**（sim_runs 已有结果 → `already_ended`，不重复写）。
  - `check_round`：**原子认领**（`_claim_end`：status open→ended 条件更新，唯一结束者执行 `force_close_all`+`end_round`；后续不再判定 → 高频循环停止）。
  - `close_position(force, skip_check)`：`force` 绕过闭市+脏entry（强制结算，用于异常恢复残留持仓）；`skip_check` 提前结束不触发自动 target_reached 判定。
  - 回归：`tests/test_trade_engine_recovery.py`（4 例：闭市提前结束不结束 / force 强制结算 / end_round 幂等 / check_round 原子认领）。

## 7. 数据源 / 工具扩展（2026-12-14 增）

- **MCP 工具 13 → 25**：新增 `commodities`（15 品种 + 金银比/金油比/豆玉比/油粕比）、`agriculture`（全球农业情报）、`ai_tech`（arXiv + GitHub + 芯片）、`macro_calendar`（ForexFactory + macro_events）、`credit_liquidity`（FRED HY OAS / SOFR / 利差）、`ai_models`（OpenRouter + HF UGI 双源，最强/最新）、`health`、`vibe_preview/render/status`（Kokoro 配音）、`mcp_save_experience_graph`/`mcp_get_relevant_graphs`（经验微图）。全部 fail-closed（数据不足 → `blocked`，不估算）。
- **对外 HTTP API v1**：`body/external/webui/api_server.py`（8080 独立服务，X-API-Key 鉴权），`api_v1.py` 25 端点全功能复用 MCP 工具；`api_key` 不入 git；无/错 key 401，未启用 503。
- **WebUI 全局字体 BicySans**：ZCOOL 青稞黄油 OFL-1.1 衍生，三档 TTF + OFL.txt/NOTICE.txt 声明于 `static/fonts/`；`--font`/`--font-num` 统一 + 控件 reset（根除 WebView UA 默认 Arial）+ ECharts `textStyle.fontFamily`；`code`/API 配置粘贴框保留等宽。
- **WebUI 编辑部视觉重构（2026-12-21）**：暖白/石墨灰双主题、金铜强调色，桌面侧栏可折成 72px 图标栏、移动端抽屉；首页与行情/情报/工具页面分族排版。主题跟随系统并可手动持久化，导航折叠状态跨页保留，图表换主题后重绘。模板保留所有既有 Jinja、htmx、表单和 data-action/poll/chart 等钩子。首页片段对缺失行情涨跌字段安全回退至 0，避免 `chg_pill` 抛错。
- **vibe 自动配音**：WASM sherpa-onnx + Kokoro TTS，子句合成 / T0 对齐 / 发音规范化 / BGM 桥；`vibe_render` voice/speaker/speed/voice_db/sfx_db/jobs；主题 gold_rate/daily_report/news_digest。
- **经验微图**：`ReflectionAgent`（第 21 个）+ trade.db `experience_graphs` 表；复盘存「触发事件 → 传导链 → 核心教训」，相似事件按关键词检索、注入决策。
- **农业情报（2026-12-14 增）**：MCP `agriculture`（第 25 个工具）聚合 **USDA 基本面报告日历（产量/库存/播种意向/种植面积，ESMIS 官方数字库）** + 美国 NASS 今日/近期发布 + 中国农业农村部政策与要闻 + 农业关键词新闻 + 农产品行情/比价/食品价格压力（行情与比价归大宗商品页展示）；`body/core/crawler/agriculture_data.py`（纯标准库抓取：`nass_releases`/`moa_agri_news`/`agriculture_news`/`usda_fundamentals`，fail-closed + 180s TTL 缓存）；`AgricultureAgent`（第 22 个子 Agent，农业与食品板块）；WebUI `/agriculture` 页（基本面为主，行情见 `/commodities`）。数据源：USDA ESMIS（4 类报告）+ USDA-NASS（todays-releases/newsroom）+ 农业农村部（`/xw/zwdt/` 要闻 + `/govpublic/` 部门 id 页）；USDA WASDE（Akamai 403）、FAOSTAT bulk（403）、QuickStats（404）、国内期货 `nf_` 不可达（不伪造）。另 `usda_crop_facts` 解析最新 Crop Production 报告 ZIP 内**结构化 CSV**（t195 面积/t196 单产产量，非 PDF）输出玉米/大豆/小麦/棉花 US 面积/单产/产量真值（`crop_facts`）；数据仅美国（USDA ESMIS 只含美国报告；stats.gov.cn 可达但无农业数据页、data.stats 403、FAOSTAT 403，无可稳定解析的中国/全球结构化源）。

## 8. CorrectionAgent 修正/审计 Agent（2026-12-15 增）

- **位置**：ChiefAgent 出草稿（报告/拟执行 decision）之后、最终输出与交易落地之前；独立审计官（红队，不是捧哏）。
- **职责**：只给 `pass/revise/blocked` + errors/missing_queries/consistency_gate/coverage_summary/final_instruction；不写报告、不替主 Agent 圆场。
- **权限**：只读调用子 Agent/查询工具（白名单 `_CORRECTION_TOOL_WHITELIST`，越权 → blocked）；**禁下单、禁改 trade_engine、禁覆盖主报告**；补查必须带 evidence_id/as_of。
- **硬项（typed code，LLM 放行无效）**：负责 Agent 覆盖 <0.5 → 强制 blocked；主因缺归因三键 → missing_data；数值非 typed code → revise/blocked。
- **流程**：revise → 主 Agent 按 errors 重写，最多两轮（首审+一次修订复审）；第二轮仍 revise/blocked → fail-closed hold；pass → 再进 3.0.2 一致性门禁 + trade_engine。
- **限流分层**：429 优先按 Retry-After 退避，同步等待最多 30 秒；超预算保持当前动作 hold。异步 MCP 审查可延迟补审一次（60 秒至 24 小时）；模拟交易路径安排一次 wake，醒来后重采情报并完整重跑，语义修订轮数仍独立最多两轮。首席决策调用直接失败时立即停止本轮并返回 `decision_chain_status=unavailable`、明确原因、correction chain 和 retry task；不把空决策交给 CorrectionAgent 装作已有草稿。
- **补查**：`missing_queries` 为 `{tool, ...参数}` 对象数组；白名单只读结果回灌证据索引和下一轮重写上下文。
- **唤醒（2026-12-18 增，与监控相同逻辑）**：审查开始时 `trade_engine.register_wake`（`wake_tasks` 表）注册任务，AI 查 `wake_due`/`wake_list` 了解状态，用 `sim_trade(action='wake_cancel')` 提前终止当前审查；审查结束 `wake_fire` 标记完成。
- **诚实审校标注（2026-12-18 增）**：typed 确认方向 ✓ + LLM 环节未跑通（不可用/revise/非法）→ 报告审校行标 `_correction_note`：“typed 确认方向（typed code，无硬项）✓ / LLM 环节未跑通（<原因>）”，**不冒充已过审**；typed 硬项命中 → “typed 硬项拦截，不确认方向”。
- **LLM 熔断（2026-12-18 增，sensenova 时好时坏）**：`agent_tree._chat` 与 `sub_agents._chat` 均加**熔断**——后端不可用类失败（429/tpm/超时/连接）耗尽重试后熔断冷却 60s，**冷却期内直接返回 None（不调、不重试、不反复提）**；成功调用解除熔断；非重试失败（400/401）不熔断。LLM 不可用时各调用方 fail-closed 降级，不伪造、不卡死。
- **事件监听已移除（2026-12-19，optimization E-1）**：`event_monitor`/`event_batch_ack`、`event_listener.py`、`wake_136.py`、`event_monitor.py` 已移除（增量去重曾漏报 12-07~12-17 重要新闻）；检查事件改用 **news（72h 全量 max_per_source=30）+ policy_events（72h 全量 analyze=true）逐条核对**，不说"无新增"。`wake_guard.py` 守护**保留**（价格条件/定时 wake，每 60s 巡检 pending condition 脚本，缺的自动重启；B-6：脚本退出 + 条件仍满足→不盲目重启 + 超时告警）。
- **滞后数据降级（2026-12-18 增，optimization A-4/B-3）**：FRED/宏观 T+1、USDA 按发布日等滞后源，红队不得以缺实时值判 revise/blocked，明确为「滞后参考（T+1），边际未知」，不无限 revise。
- **模型**：直接走 `api.yml` `llm.model`（默认 lite，**已移除强模型限制与 `model_role` 分层**，2026-12-12 用户确认）；服务端 `_chat` timeout=60s，累计同步重试预算 30s；429 解析 Retry-After 秒值/HTTP-date，超预算熔断并按 60s–24h 延迟恢复。**审查不可用 → `hold`**；可恢复限流/后端故障会异步延迟补审一次，模拟盘当前动作仍 hold；typed 硬项命中且 LLM 不可用 → `blocked`；输出非法 JSON → `blocked`（fail-closed）。
- **日志**：`log_event("correction", {round, verdict, severity, errors, missing_queries})`，可追溯。
- **测试**：`body/tests/test_correction_agent.py`（**27 例**，另 `test_agent_report.py` 含 ChiefAgent 服务不可用端到端门禁断言：看空开多 revise / 偏空持多 blocked / 缺归因 revise / blocked 写成中性 revise / 覆盖<0.5 强制 blocked / gate pass 原样 & blocked 强制 hold / **LLM 不可用降级 hold / typed 硬项+LLM 不可用 blocked / gate hold 不记 reject** / 输出非法 fail-closed / **MCP 工具 correction_review 异步**：提交 pending+task_id→轮询 done / **两轮上限 revise×2→hold / 429 暂停并安排一次延迟重跑 / 手动终止 wake_cancel→hold / _review_wake 注册任务 / _review_aborted 取消检测**）。
- **MCP 模拟交易决策（异步，2026-12-21）**：`sim_trade(action='sim_round_step')` 立即提交单 worker 后台任务并回 `pending+task_id`；用 `sim_trade(action='sim_round_status', task_id=...)` 轮询，done 返回完整 ChiefAgent/CorrectionAgent/执行结果。运行中重复 step 复用同一个 task_id，防止超时重试重复落单。任务目前为进程内存状态，MCP 宿主重启会丢失；工具签名更新需宿主重连。
- **模拟盘口径/时区/术语修复（2026-12-22）**：`account_summary.unrealized_pnl` 与 positions 未实现盈亏口径一致（原 `total_pnl-realized` 混入已平仓 margin/手续费）；`market_value` 为名义市值（原口径 `margin_pnl_value`）；持仓 `return_pct` 标注为保证金收益率并新增 `price_change_pct`（价格涨幅）；`market_session` detail 补 `local_now_bj`（北京）与 `tz`。
- **ChiefAgent 决策层归因修复（2026-12-22）**：`_decision_signals.mc_gold` 改黄金自身波动率；`cycle_phase` 注入 as_of/stale_note（滞后不得作主因）；决策 prompt 铁律 7 限归因表述（mc_gold 仅黄金作主因、表述与 typed 一致、禁无证据历史教训）。
- **MCP 工具（异步审查，2026-12-15 选项3）**：`correction_review`（第 26 个）+ `correction_review_status`（第 27 个）：
  `correction_review` **立即返回 `pending` + `task_id`**（后台线程跑 LLM，不阻塞客户端）；轮询 `correction_review_status(task_id)` → pending→done/error，done 含 `result`（verdict 结构）；只读，不落地交易。
  **原生集成**：审查完成时服务端**自动预建唤醒**（`_fire_review_wake` → `register_wake` 写 `wake_tasks`，幂等一次）；AI 查 `wake_due` 发现后按 instruction（含 task_id + verdict）处理；服务端无法跨进程 notify，触发靠 AI 侧查 `wake_due`；重启后注册表丢失→查 status 返回 unknown_task（instruction 提示需重提）。

## 9. 费用与惩罚机制（2026-12-15 增，仅高压生存轨）

- **统一扣款 `apply_cost(account_id, amount, flags)`**：`total = amount × min(3.0, 1+Σ FLAG_PENALTY[f])`；**允许扣成负**（不拒单）；明细写 `trade_costs`。触发点：
  - `open_position` 前置（开仓摩擦税 `OPEN_FEE_RATE×名义价值`，默认 0=关闭，可配）；
  - `close_position`/`_close_one` 前置（平仓摩擦税）+ 还款（`_apply_close_proceeds` 先息后本）；
  - `_correction_gate` 判定 `blocked/revise` 后、`_open_gates` 低一致性/无 evidence_id/逆势无 SL/TP 判定后，各追加 `apply_cost(..., flags=[...])`（agent_tree `_compute_penalty_flags`）。
  - `FLAG_PENALTY`：`correction_blocked`/`correction_revise`=0.5、`no_evidence_id`=0.3、`counter_trend_no_sl_tp`=0.4、`low_consistency`=0.2。
- **负资金计息 `_settle_interest`**：`interest=abs(cash)×debt_rate_daily×elapsed/86400`（默认 0.0005/日，冻结后 0.001/日）；结算触发=每次账户读写 + 后台每 ≤1h（`settle_all_active`）。
- **交易限制**：`cash<0`（未冻结）→ 禁止新开仓（`negative_balance_no_open`，只能 close/还债）；
  **冻结**：连续负资金 ≥24h 或 `debt_principal > 初始资金×20%`，任一先到 → `frozen=1`，交易动作 **blocked（只读，仅 `account_summary`/`position_detail` 可读）**；`force=True` 强制结算例外。
- **解冻 `unfreeze_account(account_id, review_json)`**：需复盘 JSON（含 `review_verdict`/`debt_plan`），typed code 校验；非法/无复盘 → blocked（不自动解冻）。
- **MCP**：`sim_trade(unfreeze|debt|apply_cost)`；`account_summary` 返回 `debt_principal`/`accrued_interest`/`frozen`/`freeze_reason`。
- **unlimited 轨**：不扣费、不计息、不冻结（`apply_cost` 返回 `skipped`）。
- **测试**：`body/tests/test_penalty_cost.py`（16 用例）。

## 10. 情报慢源落库 + 启动 DB 加载（2026-12-17 增）

- **问题**：ai_models/tech_frontier/tech_sector 慢源情报原用进程内内存缓存，**不落库**；服务重启后缓存清空 → 全量重抓网络（ai_models 约 71s）→ 预热窗口 fail-closed `blocked`（“情报 blocked/0 条”）。
- **修复**：情报快照**落库**（`tools.db` `cache` 表 `snap_` 前缀键）；抓取成功即写快照；内存缓存空（重启）时**先从 DB 快照加载立即可用**（stale-while-revalidate，后台增量刷新），不再 blocked。
- **技能规则**：
  - 调用 `fetch_ai_models`/`fetch_tech_frontier`（MCP）/`get_tech_sector_data`（WebUI）时，重启后应**毫秒级**从 DB 快照返回（不网络）；无快照且数据不可达 → `blocked`（fail-closed 保留，不伪造）。
  - 服务重启后**无需等待预热**即可读情报：AI 模型榜/科技前沿/科技行情立即可用（最近一次落库快照）。
  - 后台增量刷新由 `_bg_once`/`_ts_bg_once`（同名去重）完成，不阻塞请求；`_ts_force_refresh` 删快照后重抓（避开快照兜底分支）。
  - 快照 TTL：`ai_models`/`tech_frontier` 7 天、`tech_sector` 1 小时（`_SNAP_TTL`/`_TS_SNAP_TTL`）；过期/无快照走网络，仍失败 → blocked。
- **测试**：`body/tests/test_source_snapshot.py`（6 用例）。

## 11. 商品实时价合理性校验（2026-12-18 增，fail-closed）

- **问题**：新浪外盘 hf_ 接口偶发返回自相矛盾价（GC=F 3689.768 < 当日低 3707），此前 `_commodity_realtime_price` 无校验，异常价直接用于持仓 pnl → 高压模拟盘误显示亏损。
- **修复**：`_commodity_realtime_price` 读取端校验——最新价须落在当日 `[low,high]`（0.1% 容差）且相对昨结算跳变 < 5%；异常价返回 None（fail-closed）。
- **技能规则**：
  - 交易/持仓 pnl 只使用校验后的价；异常价 → `price_ok=False`（显示“价格不可用”，不据此强平），绝不显示错误价。
  - 正常价/无 high/low（盘前/数据缺）不误拦；异常价触发 `log.warning("商品 X 价异常...→ 拒用")` 可追溯。
- **测试**：`body/tests/test_commodity_price_guard.py`（8 用例）。
