# 全球信息栈（Global Info Stack）

全球金融实时监控与信息收集系统：多源抓取（股票 / 基金 / 汇率 / 宏观 / 新闻 / 政策 / 农业 / 商品 / 就业 / 高考 / AI / 地缘）→ 本地 SQLite（data/）→ main server（webui + api_v1 + mcp——一个 server 8000）展示，并可选接入大模型做新闻多空标注与多因子分析。数据全部本地落库，供页面浏览与 AI/CLI 查询。

> 仅作研究参考，不构成投资建议。

---

## 〇、项目架构（body 分层包化）

核心代码分层迁移至 `body/`（12 块，**PYTHONPATH=body**，body 完全独立——monitor/finance_macro 已清，无门面）：

| 块 | 文件数 | 内容 | 关键模块 |
|---|---|---|---|
| `body/intel/` | 148 | 13 情报域 | news/ai/geo/gold/stock/policy/fx/macro/agriculture/commodities/employment/gaokao/fund |
| `body/core/` | 21 | 确定性数据抓取与计算 | crawler/（collectors + engines）、data_engine/（data + core_engine.py） |
| `body/external/` | 20 | 对外接口 | webui（main server——webui + api_v1 + mcp——一个 server 8000）、mcp（mcp_server——29 工具）、api_v1 |
| `body/strategy/` | 7 | 交易与审查 | sim_trade（trade_engine/decision/agent/mcp/routes/trade_config）、review_agent（review_framework） |
| `body/scheduler/` | 2 | 多智能体树 | agent_tree.py（22 子 Agent + 传导矩阵 + 汇总报告） |
| `body/_shared/` | 7 | 共享工具 | 通用（quant/monte_carlo 等） |
| `body/analysis/` | 2 | 分析引擎 | analyzer（新闻多空标注） |
| `body/independent/` | 5 | 独立模块 | 独立功能 |
| `body/subagents/` | 2 | 子 Agent | 子 Agent 框架 |
| `body/tests/` | 32 | 测试 | pytest（PYTHONPATH=body） |
| `body/utils/` | 6 | 工具 | apiconfig/monitor 工具 |
| `body/data/` | 12 | 数据层 | 数据相关（db 已清——外部 data/ 运行数据） |

---

## 一、快速开始

### 1. 环境

- Python 3.12，虚拟环境 `/root/monitor-venv`
- 工作区根：`~/workspace`
- 数据/日志在 `data/`、`logs/`（外部 data——运行数据——全部 db 指向外部 data）

### 2. 一键启动

```bash
bash ~/workspace/start_all.sh
```

启动守护进程（body 化）：

| 进程 | 作用 | 日志 |
|---|---|---|
| news_engine | 多源新闻抓取（body/intel/news/engine.py） | logs/news_engine.log |
| analyzer | 新闻多空标注（LLM，body/analysis/analyzer.py） | logs/analyzer.log |
| stock_engine | 自选股行情 / 技术指标（body/core/data_engine/stock_engine.py） | logs/stock_engine.log |
| fund_engine | 基金 / ETF 行情（body/core/data_engine/fund_engine.py） | logs/fund_engine.log |
| main_server | main server 统一（uvicorn body.external.webui.main:app :8000——webui + api_v1 + mcp） | logs/main_server.log |

### 3. 访问

- **WebUI**：http://localhost:8000/（main server——webui）
- **API v1**：http://localhost:8000/api/v1/（鉴权 401）
- **MCP**：http://localhost:8000/mcp/（29 工具——全局配置）

---

## 二、对外服务（main server 统一）

main server（body/external/webui/main.py）统一对外服务（一个 server 8000）：

| 服务 | 端点 | 说明 |
|---|---|---|
| webui | / | FastAPI + htmx 前端（含 **/domestic 国内宏观**、**/livelihood 民生**、/macro_cycle、/sim_trade 等页） |
| api_v1 | /api/v1/ | 43 routes——鉴权 401（含 /macro/domestic） |
| mcp | /mcp/ | 29+ 工具（含 **domestic** 国内宏观、**livelihood** 民生、correction_review、monte_carlo） |

---

## 三、情报域（body/intel/）

14 情报域：news / ai / geo / gold / stock / policy / fx / macro / agriculture / commodities / employment / gaokao / fund / **livelihood（民生）**。

每个域：多源抓取 → 本地 SQLite（data/）→ 页面浏览与 AI/CLI 查询。

**livelihood（民生域）**：CPI / 食品批发价 / 农产品 / 居民收入 / 失业率 / 人口（出生·死亡·老龄化）/ 婚恋（结婚·离婚·性别比）/ 长春城市（GDP·房价·租金·OSM 商圈）——民生与人口婚恋一手数据。

**macro 域·domestic（国内宏观）**：**433 序列**——GDP（含分行业·分季度）/ 货币 / 财政（含土地出让·专项债）/ 投资 / 外贸 / 地产（70 城房价）/ 消费 / 能源 / 物流 / 税收 / 储蓄 / 工业分行业 / 失业率分年龄 / **31 省区域省级**（GDP·财政·人口·社零）/ **民意**（消费者信心·社会情绪）——确定性抓取，fail-closed，无硬编码。

**就业双轨（互补，不冲突）**：
- `employment`（宏观域）：11 国/地区官方就业指标（失业率/非农/时薪/初请等）→ macro.db，用于经济周期与就业强弱分析。
- `employment_data`（就业域）：国内就业情报（政策/行业趋势/职业技能/专业就业/岗位招聘/区域产业/就业质量）→ jobs.db，用于就业与高考/专业选择指导。

---

## 四、交易（body/strategy/）

- **sim_trade**：模拟盘（trade_engine/decision/agent/mcp/routes/trade_config——白名单 sh510300/sh510500）。
- **review_agent**：审查 Agent（review_framework）。

---

## 五、测试（body/tests/）

- pytest（PYTHONPATH=body——body 完全独立）——核心 20+ passed。
- 服务功能测试（/ 200 + /api/v1/health 401 + /mcp initialize）。

---

## 六、文档

- **AGENT/**（AGENT.md + SKILL.md + system_prompt.md）——Agent 文档。
- **数据源配置**：api.yml（llm / trade.whitelist / 数据源）。
- **分析文档**（信息栈一手，fail-closed）：
  - `国内局势总成.md`——经济/就业/婚姻/人口 8 章总成（GDP·工业20行业·失业率·收入·民意·31省·长春）。
  - `长春摆摊选址分析.md`——长春商圈（OSM POI）·产品·成本·风险。
  - `行业全国分析_By_GIS.md`——行业景气榜·婚恋市场·好干不好干。
  - `银企直联AI黑客攻击_影响分析.md`——银企直联 AI 攻击四维度影响。

---

## 七、许可证与免责

> 仅作研究参考，不构成投资建议。
