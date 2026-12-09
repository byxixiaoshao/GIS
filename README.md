# 信息栈（简易信息收集系统）

金融实时监控与信息收集系统：多源抓取（股票 / 基金 / 汇率 / 宏观 / 新闻 / 政策）→ 本地 SQLite → WebUI（FastAPI + htmx）展示，并可选接入大模型做新闻多空标注与多因子分析。数据全部本地落库，供页面浏览与 AI/CLI 查询。

> 仅作研究参考，不构成投资建议。

---

## 一、快速开始

### 1. 环境

- Python 3.12，虚拟环境 `/root/monitor-venv`
- 工作区根：`~/workspace`（黄金工作间）
- 非 git 仓库；数据/日志在 `data/`、`logs/`

### 2. 一键启动

```bash
bash ~/workspace/start_all.sh
```

启动 5 个守护进程：

| 进程 | 作用 | 日志 |
|---|---|---|
| news_engine | 多源新闻抓取（每 300s） | logs/news_engine.log |
| analyzer | 新闻多空标注（LLM，需 api.yml [llm]） | logs/analyzer.log |
| stock_engine | 自选股行情 / 技术指标 | logs/stock_engine.log |
| fund_engine | 基金 / ETF 行情 | logs/fund_engine.log |
| fastapi (uvicorn :8000) | WebUI | logs/fastapi.log |

### 3. 访问 WebUI

浏览器打开 **http://127.0.0.1:8000/**（容器内 8000；远程按映射端口访问）。

> 应用/容器重启会杀掉全部守护进程（PRoot 子进程随会话回收）。重启后**必须重跑 `start_all.sh`**。

---

## 二、页面功能（侧边栏）

| 页面 | 路由 | 内容 |
|---|---|---|
| 首页概览 | `/` | 市场总览、关键指数、新闻情绪 |
| 股票 / ETF | `/stocks` | 全市场 A股 / 美股 / 港股等行情 + 技术指标 |
| 汇率 | `/fx` | 38 个币种任意互换（基础/报价币种下拉 + ⇄ 反向按钮）；日频历史 1 天–3000 天（可追溯到 2014-08，约 12 年），8 个区间按钮（1m/3m/6m/1y/3y/5y/10y/全部） |
| 基金 | `/funds` | 场内 ETF + 场外基金 |
| 金价走势 | `/trends` | 黄金现货 + 技术指标图表 |
| 高影响事件 | `/events` | 政策事件 + 影响区间 / 相关性 / 可信度 |
| 新闻 | `/news` | 新闻列表（关键词搜索 / 时间窗口 / 分页） |
| 政策 | `/policies` | 全球官方宏观政策（按国家/地区细分筛选） |
| 宏观地缘 | `/macro-geo` | 全球流动性 / 事件雷达 / 地缘风险 |
| 多因子雷达 | `/factors` | 6 因子（宏观/行业/流动性/波动/供需/事件） |
| 标的详情 | `/detail` | 个股 / 基金走势图 + 相关新闻（前 10 条 + 手动翻页） |
| 性能监控 | `/perf` | 抓取速度 / DB 写入速度 / 系统资源 / 守护进程（5s 刷新） |

各页面用 htmx 局部刷新，数据自动更新。

---

## 政策源（只接官方平台，区分国家/地区）

政策页数据**只来自官方平台**，不含新浪/金十/CNBC 等新闻聚合源（新闻源会误导政策判断）。源清单：

| 地区 | 官方源 | 抓取方式 |
| --- | --- | --- |
| 中国 | 央行-新闻发布 / 央行-公开市场操作 / 财政部-政策发布 | 官网 HTML 列表（服务端渲染） |
| 美国 | 美联储-货币政策新闻 / 美联储-全部新闻 / 美国财政部-公告 | RSS + 财政部新闻分片 JSON |
| 欧盟 | 欧洲央行-新闻发布 / 欧委会-Presscorner | RSS |
| 日本 | 日本央行-动态 | RSS |

- **地区打标**：`detect_region` 按标题关键词自动打 `CN/US/EU/UK/JP/KR/HK/ME` 码，未命中时用源站 `home` 兜底；页面 pill 与下拉均按地区码细分（中国/美国/欧盟/英国/日本/韩国/香港/中东），不做「国内/海外」二分。
- **官方源全收**：官方公告默认不按新闻关键词过滤（避免漏掉「会见」「金融稳定报告」这类官方动态）；仅当显式传 `keywords` 时才过滤。
- **入库窗口**：`ingest_policies(hours=168)`，近 7 天。官方源多为按周发布（FOMC 纪要、部委公告），24h 窗口内产出极少，故放宽到 7 天。
- **已知限制**：中国政府网政策库 / 央行 pbc.gov.cn 主站政策页在本容器 JS 渲染或 403 不可直连；韩国央行列表页 404，未接入（下拉保留「韩国」档待补）；`/zhengceku/` 返回 404。

---

## 三、MCP 配置（AI 工具接入）

MCP server 提供 5 个金融工具，让 AI 助手直接查询行情/新闻/政策。

### 1. 配置文件

项目级：`~/workspace/.aicode/mcp.json`

```json
{
    "mcpServers": {
        "finance-macro": {
            "command": "/root/monitor-venv/bin/python",
            "args": ["/root/workspace/finance_macro/mcp_server.py"],
            "enabled": true
        }
    }
}
```

### 2. 可用工具（mcp__finance-macro__*）

| 工具 | 参数 | 说明 |
|---|---|---|
| `news` | keywords, max_per_source, summarize | 财经新闻标题（客观抓取；summarize=1 附客观总结） |
| `stock` | symbols（美股，如 nvda,aapl）, codes（A股，如 sh600519） | 股票 / ETF 实时行情 |
| `gold` | — | 黄金现货价 + 国内黄金ETF 实时行情 |
| `fund` | codes | 基金行情（默认 ETF+场外组合） |
| `policy_events` | keywords, hours, max_per_source, analyze | 宏观政策事件；analyze=1 附 PolicyAgent 结构化解读（鹰鸽倾向/影响资产/传导逻辑） |
| `fx` | base, quote, days | 任意货币对汇率与日频历史（rate = 1 base = ? quote，美元中介三角换算）；days 上限 3000 天（约 12 年） |
| `fx_currencies` | — | 可换算币种清单（usable / all / pairs 中文表 / names 中文名） |

### 3. 启用 / 验证

- 改 `mcp.json` 后**新开会话**生效（MCP 配置下一次会话加载）。
- 可在 AI 会话里问「查一下英伟达行情」「最近有什么政策事件」验证工具可用。
- 项目级 MCP 已配置在 `.aicode/mcp.json`；新增/移除 server 用 `manageMcp`（scope=project）或直接编辑该文件，改后新开会话生效。

---

## 四、配置（api.yml，所有源统一管理）

数据源 / LLM 统一在 `~/workspace/api.yml`。每个源可写 `enabled`（false 整体跳过）、`url`（基础地址）、`key`（认证密钥，留空=免 key 能力或本地缓存）。**含密钥属敏感配置，勿提交公共仓库。**

| 段 | 内容 | 说明 |
|---|---|---|
| `llm` | base_url / api_key / model | 新闻多空标注 + 报告汇总；留空=不可用（analyzer 自动禁用 / 报告规则降级） |
| `gold` | base_url / api_key | 现货免 key；OHLC 日线历史需 key |
| `sp500` | base_url / series_id | FRED 日线（免 key） |
| `sina` | realtime_url / referer | A股/美股行情 + 日K（免 key） |
| `eastmoney` | nav_url / kline_url / nav_referer | 基金净值 / ETF 日K（免 key） |
| `macro` | fred_csv / vix_csv / ff_calendar / wscn_lives | 宏观数据源（FRED/VIX/日历/华尔街见闻） |
| `news` | base_url / referer / keyword / gdelt_keyword / feeds / policy_feeds / global_feeds | 新闻源（新浪 7x24 + 华尔街见闻 + RSS）；feeds 非空则覆盖内置 RSS |
| `analyzer` | news_retention_days | 已处理新闻与关联保留期（天） |

---

## 五、AI 查询（Agent 层）

### 1. 多因子 Agent（agent_tree.py）

17 个子 Agent（11 领域 + 6 因子）由 ChiefAgent 并行调度，经证据总线汇总为四板块报告（宏观 / 地缘 / 大类资产 / 事件）。**Agents propose, typed code computes**：Agent/LLM 绝不心算或造数，数据不足 fail-closed。

```bash
cd ~/workspace/monitor
/root/monitor-venv/bin/python -m agent_tree   # 内置示例问题（英伟达），打印唤醒 Agent 列表 + 汇总报告
```

> 须 `cd monitor` 运行（`import tools_api` 为目录导入）。

### 2. CLI（finance_macro）

```bash
cd ~/workspace/finance_macro
/root/monitor-venv/bin/python main.py --mode news --keywords "nvidia" --json
/root/monitor-venv/bin/python main.py --mode stock --symbols nvda,aapl --json
/root/monitor-venv/bin/python main.py --mode gold
/root/monitor-venv/bin/python main.py --mode policy --hours 48 --ai-summary 1
```

`--mode`：news / stock / gold / fund / policy；`--ai-summary 1` 附 AI 解读（需 [llm]）；`--json` 输出机器可读 JSON。

---

## 六、数据库

| 库 | 表 | 内容 |
|---|---|---|
| data/stock.db | stock_latest / stock_daily | 全市场行情 + 日K（标的详情全量抓取，按需优先） |
| data/fund.db | fund_data | ETF / 场外基金 |
| data/news.db | news / tone_snapshots / analysis | 新闻 + 情绪快照 + LLM 分析 |
| data/tools.db | news/stocks/funds/policies/macro_series/macro_events/source_health | 工具库（AI/MCP 底座）+ 宏观时序/事件 |

---

## 七、使用须知

### 1. 数据源限制（本容器实测）

- **yfinance 被限流**（YFRateLimitError 频繁），新浪回退是实际主力（汇率/商品/全球指数均走新浪）。
- **akshare 部分接口不可用**：`*_sina` 日线/指数接口报 `libmini_racer.so` 重定位错误（PRoot/musl），A股/港股日线走东财 push2 限流；可用 `stock_zh_a_spot_sina`（爬 70 页全市场快照，13.7s）。
- **被墙/受限**：Yahoo Finance（403）、Google News/Reuters/BBC（超时）、雪球（WAF）、东财 7x24（567）、财联社（404）。
- **可达**：新浪财经 7x24（zhibo.sina.com.cn）、FXStreet、CNBC、MarketWatch、FRED、gold-api、CBOE VIX。
- 单源失败只记 `source_health`，不拖垮整轮。

### 2. 容器限制

- **/proc 部分不可读**（Permission denied）：psutil `cpu_percent`/`boot_time` 不可用，性能页 CPU 用 loadavg 归一化；进程 uptime 为空。
- **禁止宽泛 `pkill -f`**：PRoot 包装进程（libproot.so）cmdline 含同样文本会误杀上层。用 `ps -eo pid,comm,args` 匹配 comm/脚本名后按 PID kill。
- **SQLite 写锁**：多个守护并发写同库，必须用带 `busy_timeout` 的连接（各引擎 `get_conn`），否则报 `database is locked`。
- **浏览器截图受限**（后台 daemon 持 GIL），验收用 curl + 终端 print。

### 3. 性能

- **标的详情全量抓取**（detail_fetcher）：启动后台全量抓日K，**按需优先**（用户访问某标的 → 提到队首），增量（已达标 ≥60 根跳过）。
- **抓取速度 ~3.5 只/秒**（0.29s/只），受新浪限流硬约束——降 CALL_GAP 会触发限流（0.05s → 33% 失败），**不要调低**。
- **周期报价刷新**（每 600s）：新浪批量接口（500 只/请求）约 5s，替代 akshare 全量爬取（13.7s），真正增量（只刷报价列）。
- **首次全量**约 27 分钟（一次性）；之后启动只补新增标的（秒级）。
- 性能页 `/perf` 实时看抓取速度 / DB 写入速度 / 系统资源。

### 4. LLM（可选）

- 配置 api.yml `[llm]` 真实 base_url/api_key/model 才启用；留空=不可用。
- 推理模型注意 `max_tokens` 下限（如 sensenova-6.8-flash 需 ≥4096）；TPM 限流约 20s 退避。
- 未配置时 analyzer 自动禁用，新闻仍正常抓取展示，只是无多空标注。

### 5. 测试

```bash
cd ~/workspace/monitor
/root/monitor-venv/bin/python -m pytest tests/ -q   # 期望 45 passed
```

---

## 八、常见问题

| 问题 | 处理 |
|---|---|
| 端口拒绝但代码无错 | 容器重启杀了守护 → 重跑 `bash start_all.sh` |
| 新闻无多空标注 | api.yml `[llm]` 未配置或留空；配置后重启 analyzer |
| 标的详情「暂无历史走势」 | detail_fetcher 还在抓/该标的无日K源；访问 `/perf` 看队列 |
| 汇率/商品显示 — | yfinance 限流回退新浪失败；等刷新或检查网络 |
| 修改 api.yml 后不生效 | 各引擎进程内缓存，重启对应守护 |
