# 情报领域补强 · Task 清单

> 创建：2026-12-13 ｜ 背景：用户要求评估「还缺哪些领域的情报」，已确认大宗/数据日历/信用深度/AI 叙事四项缺口
> 原则：只记录**代码间任务**（新增情报能力），不写策略层原则；按优先级落地，落地后更新本清单状态

---

## 一、现状核实（MCP 已确认，2026-12-13）

| 领域 | 现状 | 核实方式 |
|---|---|---|
| 大宗商品 | **仅黄金**（现货 XAU + 黄金ETF 518880）；**无**原油/铜/白银/天然气 | `gold` 工具只有黄金；`stock`/`fund`/`fx` 均非商品期货 |
| 宏观数据日历 | **无**（`policy_events` 是政策事件，非经济数据发布） | MCP 工具清单无经济日历 |
| 信用/流动性深度 | **部分**：美债 10Y/30Y/3M + DXY + VIX + BTC 有；**无** HY 信用利差 / SOFR / 回购 | `relationship_matrix.liquidity` |
| AI/科技叙事 | **部分**：✅ MCP `ai_tech`（科技行情 NVDA/MSFT/AAPL + 半导体/AI ETF SOXX/BOTZ + 科技新闻）+ WebUI `/ai-tech`（科技，资讯组）；✅ **AI 前沿模型榜** MCP `ai_models`（OpenCompass CompassBench 能力评分）+ WebUI `/ai-models`；**无** AI 资本开支 / 半导体营收景气 | MCP 工具 + 资讯组页面 |

---

## 二、待补领域（按框架贡献排序）

### 1. 宏观数据日历 🔴 高（已确认补）
- **缺**：CPI / PPI / PMI / 非农 / GDP / 零售 / 初请 等**数据发布**事件
- **为什么**：数据公布→市场波动，是黄金交易与模拟盘事件驱动的直接输入；当前只有"政策事件"没有"经济数据事件"，事件型缺口最大
- **落地建议**：新增 `macro_calendar` MCP 工具（金十/东财经济数据日历；字段：指标/前值/预期/公布值/重要性/时间），fail-closed
- **状态**：✅ 已落地（2026-12-13，T70）：
  - **数据源**：`monitor/macro_data.py` 已有 `ingest_macro_calendar`（ForexFactory 本周公开 JSON → `macro_events` 落库）+ `get_macro_calendar`；本次新增 `core_engine.fetch_macro_calendar` + MCP `macro_calendar(days, impact, limit)` + WebUI `/macro-calendar`（资讯组）。
  - **字段**：时间（本地）/ 国家（币种码）/ 指标 / 前值 / 预期（FF 惯例：公布后预期列更新为实际值）；fail-closed（空 → blocked）。
  - **验证**：未来7天高影响 21 条（CAD CPI、USD Core PPI/零售、GBP CPI/失业率、NZD GDP 等真实数据）；页面 200 + 浏览器截图确认。
  - **源调研结论（重要）**：金十 rili 未登录仅登录墙（creq 抓到 4KB 登录页壳）、金十开放平台需 `secret-key`（商业）；investing 403 / cn.investing 000 / forexfactory 403；东财无全球日历报表（`RPT_ECONOMICVALUE` 等 9501）；FRED release 日历页 000；**ForexFactory `nfs.faireconomy.media/ff_calendar_thisweek.json` 免登录可用**（本周 132 条）——本容器环境唯一可及的全球日历源。

### 2. 大宗商品 🔴 高（用户确认：查不到则记录，本清单即记录）
- **缺**：原油 WTI（CL=F）/ Brent（BZ=F）、铜（HG=F）、白银（SI=F）、天然气（NG=F）
- **为什么**：原油=通胀核心、铜=工业周期/再通胀、白银=金银比/避险联动，直接喂 `gold` 交易与 `macro_cycle` 输入
- **现状**：MCP 查不到（`gold` 仅黄金；`stock`/`fund`/`fx` 不覆盖商品期货）
- **落地建议**：新增 `commodities` MCP 工具（新浪/东财期货行情，如 CL=F/HG=F/SI=F/NG=F；与 `gold` 同源 `tools_api` 风格）
- **状态**：✅ 已落地（2026-12-13，T68：MCP `commodities` 工具（10 品种实时 + 历史 + 金银比/金油比/铜油比）＋ 因子层 3 接入点（relationship_matrix `commodities` 键 / agent_tree 决策信号 / quant_cycle_phase 旁路））

### 3. 信用/流动性深度 🟡 中（已确认补）
- **缺**：HY 信用利差（如 ICE BofA HY OAS）、SOFR、回购利率
- **为什么**：HY 利差是"信贷恶化"典型信号（对应冈拉克近期警告）；SOFR/回购反映美元流动性收紧——补强 `liquidity` 层
- **落地建议**：新增 `credit_liquidity` MCP 工具（FRED 源：BAMLH0A0HYM2 / SOFR；与 `macro_cycle` 同 FRED 风格），fail-closed
- **状态**：✅ 已落地（2026-12-13，T71）：
  - **数据**：FRED 免 key CSV（`fredgraph.csv`，无 key；限流 600ms 间隔 + 重试；**读全量取尾部**——早期 bug 曾取到 1980s 旧值，已修）。
  - **实现**：`core_engine.fetch_credit_liquidity`（HY OAS BAMLH0A0HYM2 最新 + 20 日变化 + 5 年分位 + state tight|neutral|wide；SOFR；美债曲线 2Y/3M/10Y/30Y + 利差 10Y-3M/10Y-2Y/30Y-10Y；5min TTL）+ MCP `credit_liquidity` + WebUI `/factors` 第 4 Tab「信用与流动性」（`deps.credit_liquidity` SWR 10min + 后台预热，`partials/factors_credit.html`）+ 因子层 `relationship_matrix` `credit` 键（第八路并发，`_compute_matrix`；**旧 `matrix_cache` 持久缓存无 credit 键，需删除旧行强制重建**）。
  - **验证**：HY OAS 3.76（20 日 +0.56、5 年分位 97.6%、state wide=信贷恶化预警）、SOFR 4.15、曲线 2Y 4.78/3M 4.36/10Y 4.93/30Y 5.30、利差 10Y-3M +0.57/10Y-2Y +0.15/30Y-10Y +0.37；`relationship_matrix` 含 credit 键 + liquidity_state/rules/commodities 未破坏；页面 200 + 浏览器截图确认（第 4 Tab 高亮）。
  - **agent_tree 决策信号不加 credit**（信用利差为慢变量，`relationship_matrix.credit` 已覆盖；避免 26s 冷算拖慢决策链）。

### 4. AI/科技叙事 🟢 可选（用户选为叙事层）
- **缺**：AI 资本开支、半导体景气（大模型能力评分已补：OpenCompass 榜单，T72）
- **为什么**：属**叙事层**（agent_tree 叙事 Agent 用），对黄金/宏观定价**间接**（科技股→流动性）；**不进量化因子层**
- **落地建议**：作为叙事情报补充（半导体营收景气），或先以文档记录
- **状态**：✅ 部分落地（2026-12-13，T69）：
  - **数据层已有**：`tools_api.get_tech_sector_data`（科技巨头 NVDA/MSFT/AAPL + 半导体/AI ETF SOXX/BOTZ，yfinance 限流时回退新浪美股 `gb_` 接口）、`get_tech_news`（Hacker News 关键词入库 + 库内科技分类）。
  - **MCP**：`ai_tech(limit)` 工具（工具数 20→21，`_envelope` 部分成功口径，全缺 → blocked）。
  - **WebUI**：`/ai-tech`「AI 与科技」页面，挂**资讯组**导航（复用 `cards`/`table-wrap`/`dt`/`up`/`down`，深色主题，无新增 CSS）。
  - **仍缺**：AI 资本开支、半导体营收景气——无可靠公开数据源，暂不实现（不伪造）。
  - **T72 补**（2026-12-13，`ai_models` 落地）：
    - **数据源**：OpenCompass 司南 CompassBench（`rank.opencompass.org.cn` 评测榜单），CDN JSON `cdn.opencompass.org.cn/assets/llm-rank/llm-data-{ver}.json`（免登录，gzip 自动解压；**版本常量** `v2.26-07.20260824` 为当前线上最新，更新时需同步常量）。
    - **MCP**：`ai_models(refresh)`（15 模型 + 均分/知识/推理/数学/代码 + 发布日期/参数量/官网；6h 缓存；抓取失败/榜空 → blocked）。
    - **WebUI**：`/ai-models`「AI 前沿模型榜」（资讯组），榜首卡 + 榜单表（模型/机构/均分/知识/推理/数学/代码/发布日期，模型名可开官方页）。
    - **验证**：Claude Opus 5 (high) 均 83.3 居首（Anthropic）、GPT-5.6-Sol 80.8、Qwen3.8-Max 80.6、GPT-5.5 80.6、Gemini-3.7-Flash 80.5；页面 200 + 浏览器截图确认；`/ai-tech` 改名为「科技」（去 AI 混淆）。

---

## 三、落地优先级建议

1. **宏观数据日历**（事件驱动，最直接）
2. **大宗商品**（金银比/通胀/工业，补全"单腿黄金"）
3. **信用/流动性深度**（HY 利差/SOFR，补强 liquidity）
4. **AI/科技叙事**（叙事层，可最后）

> 每项落地后在 `MCP工具优化建议.md` 记录（沿用 T 序号），本清单状态更新为 ✅。

---

## 四、备注

- 用户对大宗商品的原话："我们不是有吗？mcp 如果查不到那就单独创建 task 文档并写进去"——经核实 MCP **只查到黄金**，完整大宗查不到，故本清单记录缺口。
- 用户选择：宏观数据日历 ✅、信用/流动性深度 ✅、AI/科技叙事 ✅、大宗商品（确认缺口→记录）。
