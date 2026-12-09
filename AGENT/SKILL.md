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
