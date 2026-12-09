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

> 组合映射与 `ROUTE_RULES`（`agent_tree.py`）一致；科技产业/全球推演组合含已实现的 `TechInnovationAgent`。
> 宏观因子组合（上表新增 6 类）含 `PolicyAgent` 复用扩充（财政监管）与新增 6 因子 Agent。

## 2. 组合调用规则

- **单域问题**：唤醒主域 Agent；若其结论依赖宏观背景，叠加 `PolicyAgent` / `ForexAgent` 作背景。
- **多域联动问题**（含两个以上资产类别或跨市场）：按 §1 组合，**必须包含 `ForexAgent` + `PolicyAgent`**，
  以体现「汇率异动 + 多国政策 + 多国股市」的全球联动（`TRANSMISSION_MATRIX_RULE`）。
- **科技突破影响风险/避险资产**：必须**同时**覆盖科技侧（`TechInnovationAgent` + `TechNewsAgent`）
  与黄金侧（`GoldAgent`），才能推演跷跷板 / **吸血效应**（科技股↑ 黄金↓，`TECH_SIPHON_RULE`）。
- **无关键词命中**：`ChiefAgent` 默认唤醒 `FinanceNewsAgent` + `StockFundAgent`。
- **宏观因子按需并发**：`ChiefAgent` 根据问题内容按需并发调起对应因子 Agent（如「非农对大盘」→
  `IndustryAgent` + `MacroAgent`）；单因子问题只唤醒主因子 Agent，必要时叠加关联背景。

## 3. 唤醒与汇总流程

1. `ChiefAgent` 读取 `AGENT.md`，拿到可用 Agent 与职责边界（`_agent_context()`）。
2. LLM 规划：基于 §1 组合规则 + 用户问题，输出需唤醒的 Agent 列表（只输出 JSON 数组）。
3. 并行唤醒：各子 Agent 只经 `tools` 白名单取数 → 各自总结。
4. 汇总：`ChiefAgent._aggregate` 注入大宗商品 / 地缘背景（`macro_context`），要求全局联动 + Mermaid 图表
   （`MERMAID_OUTPUT_RULE`），输出**四板块**精炼结构化报告（`REPORT_SECTORS`）：
   宏观与政策 / 地缘与汇率 / 科技与产业 / 大类资产推演（黄金 · 股市）。

## 4. 边界

- 组合仅限 `ALL_AGENTS` 中已注册的 Agent（最终形态：11 个领域 Agent + 6 个宏观因子 Agent，
  `PolicyAgent` 复用扩充，净增 6 个，共 17 个，全部已实现）。
- 每个 Agent 只在其 `tools` 白名单内取数；汇总不编造、不给投资建议。
- 问题含硬敏感词（战争 / 死亡等）时先脱敏再送 LLM。

## 5. 数据源与缓存状态（2026-12-09）

- `get_commodities`：9 商品（能源/金属/农产品/另类）行情，yfinance 首选 → 新浪 hf_ 回退；含日内高/低与近5/20日（新浪外盘全量日 K 等比缩放对齐实时价）；**COMEX 铜新浪单位为美分/磅，已 `sina_factor=0.01` 换算**；比特币无外盘历史。
- `get_global_liquidity`：DXY/美债/比特币/黄金期货；yfinance 被墙回退新浪（DXY/黄金/BTC）+ 东财美债（10Y/30Y）；3M 诚实不可用。
- 慢源缓存 stale-while-revalidate：`get_commodities`/`get_global_liquidity` TTL 180s、`deps.cached_slow` TTL 600s，过期立即返回旧值 + 后台刷新，页面永不阻塞网络。
- 商品/流动性/宏观·地缘启动预热（`comm-warmup`/`web-warmup`）；topbar 活动状态指示（`/api/activity` + 前端 2s 轮询）。
- 东财外汇限流重试（列表 4 轮、K 线 5 轮长退避）；legulegu PE 504 待上游恢复。
- **数据源健康看板 `/sources`**：读 `source_health` 表全部源（正常/异常/陈旧/未确认告警 + 失败原因/最后更新时间）；`source_health.record(源名, ok, reason)` 登记（宏观/外汇/新闻 `news:<源>`/港股日K `stock:hk-kline`）；**error→ok 翻转自动调 `alerts.resolve_source` 推绿色「已恢复」告警**（先确认该源故障告警，再插 level='ok'；不要求此前发过告警；10 分钟去重）。
- **服务端告警**：`alerts.add_alert(source, message, level)` 写 `tools.db.alerts`（WAL；同 source+message 10 分钟去重）；`pending_count()` 取总数（**勿用 `len(get_alerts(limit=1))`**）；`hint(e)` 取异常最后一行作摘要；四个守护主循环兜底异常已埋点（含 `YFRateLimitError`/LLM 超时）；腾讯 ifzq 失败告警带现场出口 IP（`api.ip.sb`，5s 超时）+「请尝试切换网络或者稍后自动重试」。
- **LLM 重试上限**：分析失败不 `mark_seen`（下轮重查），`llm_retry.attempts` ≥ 3 后 `mark_seen(news_id, 0)` 永久跳过，防坏新闻吃光每轮预算；成功时 `mark_seen` 内清计数。
- **config.yml（根目录）+ `monitor/server_config.py`**：管「怎么跑」（间隔/重试/缓存 TTL/预算），`get('a.b.c', default)` 点路径取值（mtime 缓存热加载，**改文件即生效无需重启**）；`api.yml` 继续管「连哪里」（源地址/密钥/模型名）。`SCHEMA` 22 项是设置页来源 + 写回白名单（两段路径校验，`bogus.x`→未知参数、越界→范围报错）；`set_value` 行级替换**保留注释**。**已接入**：alerts 去重窗口、source_health 陈旧阈值、analyzer 预算/重试/间隔/保留期（从 api.yml 迁入）、news/stock/fund 轮询间隔、detail_fetcher 抓取间隔、tools_api 商品/流动性 TTL、relationship 矩阵/监控标/相关性 TTL、deps 慢源 TTL。
- **服务端设置页 `/settings`**：侧边栏入口（i-config 齿轮已新增 sprite）；`GET/POST /api/settings` 分组渲染 + 白名单范围校验保存；保存后热生效（实测 alert_poll_ms 4000→5000 config.yml 变更 + 前端注入即时更新）。**坑**：模板变量勿用 `groups`（Jinja 内置名冲突）、dict 用 `g['items']` 下标（`.items` 解析为方法对象）。
- **通知改版**：① toast 移**左上角**（sidebar 右侧/topbar 下方；窄屏靠左）；② **「全部确认」无响应已修**（`.alert-toast__ackall` 补 `pointer-events:auto`——容器是 `pointer-events:none` 且按钮为直接子元素，否则点击落空）；③ **10s 自动消失**（`alerts.toast_ttl_sec` 可配），只隐藏不确认、topbar 计数保留；ack 后立即重拉。前端参数经 base.html `window.__SERVER_CONFIG__` 注入（热生效）。
- **通知改静默 + 状态按钮弹窗（后续需求，**替代上面 toast**）**：不再自动弹 toast；topbar 状态改**按钮**（宽高固定 150×30，无告警隐藏，红「⚠ 服务端告警 N 条」/绿「✅ 部分数据源已恢复」）；点击弹**通知弹窗**（遮罩+panel，transition 开合动画），内容 = 每条 tag/消息/时间/单条 ✕ + 底部全部确认；轮询时弹窗打开自动同步；确认后立即重拉。
- **api.yml 配置弹窗（settings 页）**：「API 配置」按钮 + `#apiconfig-modal`（textarea 全文 + 保存）；`GET/POST /api/apiconfig`（空/非法 YAML 报错，校验后写回）；**`apiconfig.py` 改 mtime 热加载**（原缓存一次，现改文件即热生效）。
- **运维坑：uvicorn --reload 重启需杀 worker 子进程**——worker 是 `multiprocessing.spawn` 子进程，杀 reloader 主进程不会杀它（变孤儿 ppid=1 继续占端口服务旧代码，表现为改代码重启后仍 404/旧模板）。定位 `ps -eo pid,ppid,args | grep spawn_main`（`--multiprocessing-fork`）按 PID 杀。PRoot 里 `lsof/ss/fuser` 不可靠。
- `relationship_matrix`（monitor/relationship.py，确定性非 LLM）：规则 A/B/C 判定 + 流动性状态（宽松/紧缩/混沌）+ 传导链 graph + 黄金纳指 30 日相关性（yfinance 限流时诚实 fail-closed）；供 WebUI `/api/relationship_matrix`、MCP 工具、CrossAssetAgent 三方复用同一来源。**MCP 监控标的**（`finance_macro/core_engine.DEFAULT_QUERIES` 股票/基金/黄金ETF）读入传导链为展示节点（`_default_watched` 惰性加载默认组合 + `_watched_quotes` 经 `search_asset` 取实时方向；现货 XAU 不重复）；MCP 工具 `relationship_matrix(hours, watched)` 可传逗号分隔标的覆盖。**watchlist 动态监控（2026-12-09 增）**：`data/tools.db` 表 `watchlist`（`get_watchlist`/`add_watch`/`remove_watch`，kind/name 由 `search_asset` 解析，表外标的走 `_sina_quote` 新浪实时直查）；`_default_watched` = watchlist（优先，dynamic）+ DEFAULT_QUERIES（兜底）；WebUI `POST /api/watchlist` + Tab3「加入监控」输入框/「移除」按钮（app.js `watch-add`/`watch-remove` 调 reloadPoll 重载 partial）。**热启动 + 全站加监控（2026-12-09 增）**：`relationship_matrix` 默认路径 stale-while-revalidate（TTL 300s，`_compute_matrix`+`_refresh_matrix`，显式 `watched` 不缓存）+ lifespan `relationship-warmup` 预热；`add_watch`/`remove_watch` 后 `_invalidate_matrix()`；`_default_watched._add` 大小写去重；股票列表每行 + 详情标题旁「加入监控」按钮（`watch-add-symbol`，`stopPropagation` + 变「已监控」禁用，tr `go` 跳过）；Tab3 输入框/按钮复用 `.input`/`.btn--primary`。**热重载 + 传导链 CSS + 冷算提速（2026-12-09 增）**：`.rel-*` 传导链卡片改主题 CSS 变量（`--surface-2`/`--border`/`--up`/`--down`/`--down-soft`/`--radius-sm`）；`_watched_quotes` 并发 6 线程 + TTL 60s、`_gold_nasdaq_corr` TTL 300s、`_compute_matrix` 六路并发（冷算 21s→14s）；uvicorn `--reload --reload-dir monitor`（StatReload，start_all.sh/.bat 已内置，改 `.py` 自动重启）；README 已更新（热重载/MCP 8 工具/Agent 18/测试 82/watchlist）。**持久化缓存 + 股票覆盖（2026-12-09 增）**：`tools.db` 表 `matrix_cache`（单行 JSON，`_load_matrix_cache`/`_save_matrix_cache`/`_clear_matrix_cache`）——重启后首访读旧值快返回 + 后台刷新（实测重启后预热期 partial 0.044s，不再 19s 冷算）；`_invalidate_matrix` 清内存+DB；`_compute_matrix`/`_refresh_matrix` 成功写 DB。股票列表加日/欧/亚太/美洲代表性个股（美股 ADR 新浪 gb_：TM/SONY/NTDOY/MUFG/ASML/SAP/SIEGY/NSRGY/TSM/BABA/VALE/PBR/SHOP/AMX，stock_engine STOCKS 清单；日股 5/欧股 8/亚太 3/美洲 5）。**股票清单数据化 + 大幅扩充（2026-12-09 增）**：生成 `monitor/stocks_defs.json`（161 只：美股 82/A股 22/港股 35/日股 4/欧股 7/亚太 7/美洲 4，含美股 ETF/科技/金融/能源/消费/医疗/工业/通讯 + 港股 35 + ADR 9；境内无美股/港股全量列表源不伪造全量）；stock_engine `STOCKS` 删内嵌硬编码改 `_load_stocks_defs()` JSON 加载；港股行情 `fetch_realtime` 修正（`startswith("hk")`）；港股日K `fetch_daily_hk`（腾讯 ifzq，行取前 6 列/501 空返回不阻塞行情）；港股统一 `hk00xxx`（tools_api `GLOBAL_INSTRUMENTS_DB` 0700.HK→hk00xxx + `_find_asset` 旧代码兼容 0700.HK→hk00700 + stock.db 删旧 0700.HK 去重）；实测 stock_latest 美股 82/港股 36（35 新+^HSI）/欧股 11/亚太 8/日股 5/美洲 5，WebUI 港股 36 条无重复，pytest 82 passed。**坑**：腾讯 ifzq 日K 被 WAF 拦（`waf.tencent.com/501page`）港股日K 临时缺（WAF 解封后补，行情新浪正常）；**切出口网络（关 Wi-Fi 用流量）后 501 立即恢复 200**（35 只港股日K 一次补齐）。**服务端异常告警通道（2026-12-09 增）**：`monitor/alerts.py`（`add_alert`/`get_alerts`/`ack_alerts`）写 `tools.db` 表 `alerts`（WAL 并发安全；同 source+message 10 分钟去重）；`/api/alerts` + `POST /api/alerts/ack`；topbar `#alerts-status` + `#alert-toasts`，app.js 每 4s 轮询弹 toast（最多 3 条 + 全部确认）；已埋点 stock_engine（行情失败/本轮 N 只处理失败/港股日K 腾讯 WAF）、news_engine（源采集失败）、analyzer（LLM 失败）、tools_api（yfinance 限流回退）。**热重载为 StatReload**（未装 watchfiles）：mtime 轮询，**检测有秒级延迟**，`touch` 该 .py 可强制触发。
