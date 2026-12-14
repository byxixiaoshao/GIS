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
| fastapi (uvicorn :8000, `--reload`) | WebUI | logs/fastapi.log |

### 3. 访问 WebUI

浏览器打开 **http://127.0.0.1:8000/**（容器内 8000；远程按映射端口访问）。

> 应用/容器重启会杀掉全部守护进程（PRoot 子进程随会话回收）。重启后**必须重跑 `start_all.sh`**。

### 4. 热加载 / 热重载（开发）

- **热重载**：uvicorn 以 `--reload --reload-dir monitor` 启动（`start_all.sh` / `start_all.bat` 已内置）。改 `monitor/` 下任意 `.py`（如 `relationship.py`、`webapp/main.py`）→ StatReload 自动重启 WebUI（日志出现 `StatReload detected changes ... Reloading...`），无需手动 kill。
- **热加载**：模板（`templates/`）/ 静态文件（`static/`）改动**刷新浏览器即生效**（页面 `no-store`、htmx 局部刷新，无需重启服务；CSS 改动改 `STATIC_VER` 后强制刷新）。
- 注意：热重载触发时会重跑 lifespan 预热（宇宙入库 + 关系矩阵/宏观预热，约 10–20s），期间短暂不可用；改完后等 `Application startup complete` 即可。

---

## 二、页面功能（侧边栏）

| 页面 | 路由 | 内容 |
|---|---|---|
| 首页概览 | `/` | 市场总览、关键指数、新闻情绪 |
| 股票 / ETF | `/stocks` | 自选清单 **161 只**（`monitor/stocks_defs.json` 数据文件，非硬编码；境内无美股/港股全量列表源，不伪造全量）：美股 82（ETF/科技/金融/能源/消费/医疗/工业/通讯）+ A股 22 + 港股 35（腾讯/阿里/美团/小米/京东/网易/百度/比亚迪/中芯/港交所/友邦/汇丰/建行/工行/中行/中移动/中海油/快手/药明/恒生银行/长和/新地/领展/金沙/银河/吉利/安踏/李宁/海底捞/联想/舜宇/华润置地/泡泡玛特/理想/小鹏）+ 日股 4 + 欧股 7 + 亚太 7 + 美洲 4（美股 ADR 代表）+ A股全量 5588（新浪快照），市场下拉可筛选，行内技术指标 |
| 汇率 | `/fx` | 38 个币种任意互换（基础/报价币种下拉 + ⇄ 反向按钮）；日频历史 1 天–3000 天（实测最早 2015-06，约 11 年），8 个区间按钮（1m/3m/6m/1y/3y/5y/10y/全部） |
| 基金 | `/funds` | 场内 ETF + 场外基金 |
| 金价走势 | `/trends` | 黄金现货 + 技术指标图表 |
| 大宗商品 | `/commodities` | 9 商品联动（能源/金属/农产品/另类）+ 地缘风险/DXY + 商品与黄金对照图 |
| 模拟盘 | `/sim-trade` | 双轨制模拟交易（无限资金/高压生存）+ 一次性唤醒任务 |
| AI 交易日记 | `/trade-journal` | 交易决策链复盘（全屏图谱/总结弹窗/标签防重叠） |
| 高影响事件 | `/events` | 政策事件 + 影响区间 / 相关性 / 可信度 |
| 新闻 | `/news` | 新闻列表（关键词搜索 / 时间窗口 / 分页） |
| 政策 | `/policies` | 全球官方宏观政策（按国家/地区细分筛选） |
| 宏观地缘 | `/macro-geo` | 全球流动性 / 事件雷达 / 地缘风险 + 就业指标快照（11 国/地区**下拉切换**，htmx 局部刷新） |
| 多因子雷达 | `/factors` | 6 因子（宏观/行业/流动性/波动/供需/事件）+ Tab3「关系与传导」：传导链图 / 规则 A/B/C / 流动性状态 / 监控标的（动态加入/移除）/ 黄金-纳指相关性 |
| 标的详情 | `/detail` | 个股 / 基金走势图 + 相关新闻（前 10 条 + 手动翻页） |
| 宏观周期 | `/macro-cycle` | 多周期相位快照（康波/基钦/朱格拉/库兹涅茨 + 达利欧债务周期/普林格阶段，共 16 国有数据）+ GDP 对比（**18 经济体多选**，默认核心 9 国）+ 相位雷达 + 300 DPI 大图 + 历史关键节点 |
| AI 模型榜 | `/ai-models` | 最新模型评测（OpenRouter + HF UGI 双源 Tab，最强/最新排序，全量不截断） |
| 科技前沿 | `/ai-tech` | arXiv 论文（AI + 芯片）、GitHub 热门仓库、芯片动态 |
| 宏观日历 | `/macro-calendar` | ForexFactory 本周 + macro_events 落库（高影响过滤，未来 1–31 天） |
| 性能监控 | `/perf` | 抓取速度 / DB 写入速度 / 系统资源 / 守护进程（5s 刷新） |
| 数据源健康 | `/sources` | 全部信息源的成功 / 失败 / 失败原因 / 最后更新时间 + 顶部统计（正常/异常/陈旧/未确认告警），失败行标红（5s 刷新） |
| 服务端设置 | `/settings` | 服务端运行时参数在线编辑（告警/守护间隔/LLM 预算/缓存 TTL），保存即热生效；写 `config.yml`，白名单 + 范围校验 |

各页面用 htmx 局部刷新，数据自动更新。

侧边栏导航按 **行情 / 资讯 / 宏观与工具** 三个**可折叠收纳条**分组，互斥展开（点开一个自动收起其它，默认只展开当前页所在分类）；顶部标题与底部状态/开源地址固定，仅中部导航滚动。底部「**关闭服务**」按钮需弹框二次确认（关机只优雅停止 Web 服务进程，**数据与后台采集不受影响**），确认后停机。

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

MCP server 提供 **24 个**工具（行情/新闻/政策/宏观/推演/模拟盘/视频/健康），让 AI 助手直接查询。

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
| `stock` | symbols（美股，如 nvda,aapl）, codes（A股，如 sh600519）, hk（港股/指数，如 00700,HSI） | 股票 / ETF 实时行情 |
| `gold` | — | 黄金现货价 + 国内黄金ETF 实时行情 |
| `fund` | codes | 基金行情（默认 ETF+场外组合） |
| `policy_events` | keywords, hours, max_per_source, analyze | 宏观政策事件；analyze=1 附 PolicyAgent 结构化解读（鹰鸽倾向/影响资产/传导逻辑） |
| `fx` | base, quote, days | 任意货币对汇率与日频历史（rate = 1 base = ? quote，美元中介三角换算）；days 上限 3000 天（实测最早 2015-06，约 11 年） |
| `fx_currencies` | — | 可换算币种清单（usable / all / pairs 中文表 / names 中文名） |
| `relationship_matrix` | hours, watched | 跨资产关系矩阵（流动性状态 + 规则 A/B/C 触发 + 传导链图 + 监控标的 + 黄金/纳指相关性；watched 逗号分隔标的覆盖默认监控组合） |

### 2.3 数据源与推演工具（新增模块）

| 工具 | 参数 | 说明 |
|---|---|---|
| `commodities` | symbols, days | 大宗商品（原油/天然气/黄金/白银/铜/玉米/小麦/比特币 + 金银比/金油比；days>0 附近 N 日新浪外盘日K） |
| `ai_tech` | papers, chip_papers, chip_news, repos | 科技前沿（arXiv 论文 + GitHub 仓库 + 芯片动态） |
| `macro_calendar` | days, impact, limit | 宏观数据日历（ForexFactory 本周 + macro_events 落库，高影响过滤） |
| `credit_liquidity` | — | 信用/流动性深度（HY OAS / SOFR / 美债曲线利差，FRED CSV） |
| `ai_models` | refresh, sort | AI 模型评测榜（OpenRouter + HF UGI 双源，最强/最新排序，全量不截断） |
| `monte_carlo` | asset, days, ... | 概率推演（GBM/OU、FedWatch 参与、目标价首触、跳跃/GARCH 可选） |
| `cme_fedwatch` | — | CME FedWatch 加息概率真值 |
| `employment` | country, spark_points | 就业指标快照（11 国/地区） |
| `macro_cycle` | economies, with_curves, render_chart | 多周期相位（康波/基钦/朱格拉/库兹涅茨/达利欧/普林格） |

### 2.4 视频 / 经验图谱 / 健康

| 工具 | 参数 | 说明 |
|---|---|---|
| `vibe_preview` | topic, moments, out_dir | 数据短视频抽帧预览（秒级，不渲染全片） |
| `vibe_render` | topic, duration, fps, voice, speaker, speed, voice_db, sfx, sfx_db, bgm, bgm_db, jobs, out | 后台渲染任务（配音版 Kokoro WASM） |
| `vibe_status` | task_id | 查询渲染进度/结果 |
| `mcp_save_experience_graph` | event_title, graph_json | 保存经验微图（模拟盘复盘因果链，写入 trade.db） |
| `mcp_get_relevant_graphs` | keyword, limit | 按关键词检索经验微图 |
| `health` | — | 数据源健康快照（与 WebUI `/sources` 同源） |

### 2.5 模拟盘交易与唤醒（sim_trade 统一入口，action 分发）

AI 可用 MCP 工具设定一个**一次性**唤醒任务（到指定时间或条件满足时唤醒 AI Agent 一次）：

| 工具 | 参数 | 说明 |
|---|---|---|
| `sim_trade` | action（open/close/summary/detail/sim_round_step/wake_soon/wake_fire/wake_list/wake_due/wake_cancel/wake_condition/wake_relaunch）+ mode/symbol/side/qty/leverage/profit_target_ratio/sl_price/tp_price/position_id/close_all/instruction/in_seconds/trigger_at/condition/title/poll_interval/timeout_sec/timeout_action/status/task_id | 模拟盘**统一入口**（双轨制）：交易（open/close/summary/detail/sim_round_step）+ 一次性唤醒（wake_soon/wake_fire/wake_list/wake_due/wake_cancel/wake_condition/wake_relaunch），按 action 分发，单一 MCP 工具 |

**唤醒机制（重要）**：MCP 服务端**不能**主动唤醒 AI（协议约束，服务端只能响应客户端调用）。因此调用 `sim_trade(action="wake_soon", ...)` 后，AI 需再用**内置 terminal 工具**起一个后台任务：`terminal action=start、notify=true、command="sleep <sleep_seconds>"、title="wake-<task_id>"`。任务结束时 AiCode 自动通知 AI 会话（即**唤醒一次**）→ AI 执行 `instruction` → 调 `sim_trade(action="wake_fire", task_id=...)` 标记。**一次性**：到点触发一次即完成；多个任务各自独立。若后台任务因进程重启丢失，AI 启动 / 轮询时调 `sim_trade(action="wake_due")` 补触发。

**条件唤醒（`sim_trade(action="wake_condition", condition=..., instruction=...)`）**：监控条件满足时唤醒 AI 一次。`condition` 支持数值比较（`{"metric":"price","symbol":"NVDA","op":">","value":150}`、`{"metric":"gold_spot","op":">","value":3800}`、`{"metric":"vix","op":">","value":25}`、`{"metric":"fedwatch_hike","op":">","value":90}`、`{"metric":"equity","account_mode":"high_pressure","op":"<","value":90000}`）与等值判定（`{"metric":"liquidity_state","equals":"紧缩"}`）。调用后 AI 用内置 `terminal` 起后台任务：`command="<返回的 poll_command>"、notify=true、title="wake-<task_id>"`——脚本每 `poll_interval` 秒判定，条件满足 → exit 0 → AiCode 通知唤醒一次；`timeout_sec>0` 超时则 exit 1（不触发）。取不到监控数据 fail-closed（不误触发）。

### 3. 启用 / 验证

- 改 `mcp.json` 后**新开会话**生效（MCP 配置下一次会话加载）。
- 可在 AI 会话里问「查一下英伟达行情」「最近有什么政策事件」验证工具可用。
- 项目级 MCP 已配置在 `.aicode/mcp.json`；新增/移除 server 用 `manageMcp`（scope=project）或直接编辑该文件，改后新开会话生效。

---

## 对外 API（HTTP，供外界程序化调用）

独立服务，仅暴露 `/api/v1/*`（鉴权）；内部 WebUI（8000）不受影响。端点实现在 `monitor/webapp/api_v1.py`（`router = APIRouter(prefix="/api/v1")`），启动文件 `monitor/webapp/api_server.py`。

### 启动

```bash
cd ~/workspace && /root/monitor-venv/bin/python -m uvicorn api_server:app \
  --host 0.0.0.0 --port 8080 --app-dir monitor/webapp
```

监听/开关/Key 见 api.yml `[api]`（enabled/bind/port/api_key）。

### 鉴权

Header `X-API-Key: <key>` 或 `?key=<key>`，匹配 `[api].api_key`（空则回退环境变量 `API_V1_KEY`；两者皆空 → 503 未启用，fail-closed）；无/错 key → 401。

### 端点（全功能，复用 MCP 工具，确定性）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/health` | 数据源健康 |
| GET | `/api/v1/stock?symbols=&codes=&hk=` | 股票/ETF 行情 |
| GET | `/api/v1/gold` | 黄金现货+ETF |
| GET | `/api/v1/fund?codes=` | 基金 |
| GET | `/api/v1/fx?base=&quote=&days=` | 汇率（含历史） |
| GET | `/api/v1/fx-currencies` | 全量货币 |
| GET | `/api/v1/relationship-matrix?hours=&watched=` | 传导矩阵 |
| GET | `/api/v1/monte-carlo?asset=&days=...` | 概率推演 |
| GET | `/api/v1/cme-fedwatch` | 美联储加息概率 |
| GET | `/api/v1/employment?country=` | 就业指标 |
| GET | `/api/v1/macro-cycle?economies=` | 多周期相位 |
| GET | `/api/v1/macro-calendar?days=&impact=` | 宏观日历 |
| GET | `/api/v1/credit-liquidity` | 信用/流动性深度 |
| GET | `/api/v1/commodities?symbols=&days=` | 大宗商品（含金银比/金油比） |
| GET | `/api/v1/ai-tech?papers=&chip_papers=&chip_news=&repos=` | 科技前沿（arXiv + GitHub + 芯片） |
| GET | `/api/v1/ai-models?refresh=&sort=` | AI 模型评测榜（OpenRouter + HF UGI） |
| GET | `/api/v1/policy-events?keywords=&hours=&analyze=` | 政策事件 |
| GET | `/api/v1/news?keywords=&summarize=` | 财经新闻 |
| GET | `/api/v1/vibe-preview` / `/api/v1/vibe-status` | vibe 预览/状态 |
| GET | `/api/v1/experience-graphs/search?keyword=` | 经验图谱检索 |
| POST | `/api/v1/sim-trade` | 模拟盘（body 同 MCP 参数） |
| POST | `/api/v1/vibe-render` | vibe 渲染 |
| POST | `/api/v1/experience-graphs` | 保存经验图谱 |

交互文档：`http://<host>:8080/api/v1/docs`（Swagger UI）。数据不足/休市 → `blocked`（fail-closed，不估算）。

## 四、配置（api.yml + config.yml）

两份配置分工：

- **`~/workspace/api.yml` —— 管「连哪里」**：数据源 / LLM 统一管理。每个源可写 `enabled`（false 整体跳过）、`url`（基础地址）、`key`（认证密钥，留空=免 key 能力或本地缓存）。**含密钥属敏感配置，勿提交公共仓库（已被 git 跟踪，见下）。**
- **`~/workspace/config.yml` —— 管「怎么跑」**：服务端运行时参数（告警去重窗口 / 数据源陈旧阈值 / 各守护轮询间隔 / LLM 分析预算与重试 / 缓存 TTL / 前端轮询与通知时长）。**改文件保存即热生效，无需重启任何进程**（各进程按 mtime 检查重新解析）。WebUI 侧边栏【服务端设置】是它的在线编辑器（保存即写回 config.yml，白名单 + 范围校验）。

api.yml 段落：

| 段 | 内容 | 说明 |
|---|---|---|
| `llm` | base_url / api_key / model | 新闻多空标注 + 报告汇总；留空=不可用（analyzer 自动禁用 / 报告规则降级） |
| `gold` | base_url / spot_url / spot_base / sina_quote_url / sina_daily_url / em_secid / em_minute_hosts / em_minute_path | 伦敦金现货（新浪 hf_XAU 主源 + gold-api 回退）+ 全量日K + 东财分钟K（分时；被墙时回退本地自建采集，见「七、1」） |
| `sp500` | base_url / series_id | FRED 日线（免 key） |
| `sina` | realtime_url / referer / cn_detail_url / us_daily_url / futures_daily_url / roll_url | A股/美股行情 + 日K + A股详情 + 期货日K + 新闻滚动（免 key） |
| `eastmoney` | nav_url / kline_url / nav_referer / fund_gz_url / fund_home_url / datacenter_url / quote_referer / fx_kline_url / fx_list_url | 基金净值/估值 / ETF 日K / 数据中心 / 外汇日K（免 key；fx_kline 勿改 HTTPS，被 reset） |
| `tencent` | hk_kline_url | 港股日K（免 key；`param=%s,day,,,%d,qfq` 模板） |
| `cme` | fedwatch_url / fedwatch_home_url / cme_home_url | CME FedWatch 加息概率（数据接口 + Referer/Origin） |
| `net` | ip_url | 出口 IP 自检（告警） |
| `macro` | fred_csv / vix_csv / ff_calendar / wscn_lives / eurostat_url / oecd_url / legulegu_url / legulegu_sz50_url / legulegu_index_url / wscn_macrodatas_url | 宏观数据源（FRED/VIX/日历/华尔街见闻/Eurostat/OECD/乐咕） |
| `news` | base_url / referer / keyword / gdelt_keyword / google_rss_url / algolia_url / jin10_url / gdelt_url / feeds / mcp_feeds / policy_feeds / global_feeds | 新闻源（新浪 7x24 + 华尔街见闻 + RSS + Google/GDELT/金十）；feeds 非空则覆盖内置 RSS |
| `policy` | pbc_url / mof_url / gov_url / treasury_url / gov_search_url / fed_news_url / fed_speeches_url / ecb_news_url / boj_news_url / boe_news_url / whitehouse_url | 政策源（央行/政府/海外官方 RSS） |
| `yahoo` | enabled / chart_url | Yahoo Finance（本容器被墙 403，enabled=false 仅记录） |

> ⚠️ 安全提醒：`api.yml` 含明文 API 密钥且**已被 git 跟踪**（`git ls-files` 可见）。若已 push 到远端，密钥视为已泄露，建议更换密钥并 `git rm --cached api.yml`（保留本地文件）后仅提交配置模板。config.yml 不含密钥，可正常入库。

---

## 五、AI 查询（Agent 层）

### 1. 多因子 Agent（agent_tree.py）

20 个子 Agent（12 领域 + 6 因子 + 宏观周期 + 模拟盘情报，含 CrossAssetAgent 跨资产传导）由 ChiefAgent 并行调度，经证据总线汇总为四板块报告（宏观 / 地缘 / 大类资产 / 事件）。**Agents propose, typed code computes**：Agent/LLM 绝不心算或造数，数据不足 fail-closed。跨资产规则（A 流动性收紧 / B 避险升温 / C 背离警告）为确定性 `monitor/relationship.py` 单一来源，Agent 只判定不重算。

```bash
cd ~/workspace/monitor
/root/monitor-venv/bin/python -m agent_tree   # 内置示例问题（英伟达），打印唤醒 Agent 列表 + 汇总报告
```

> 须 `cd monitor` 运行（`import tools_api` 为目录导入）。

### 2. 双轨制模拟交易（trade_engine.py，经 finance-macro MCP 暴露）

闭环：子 Agent 取情报 + 只读账户 → `ChiefAgent.run_sim_round()` 让 LLM 输出**结构化**交易决策（JSON）→ Python `trade_engine` **确定性**落地（合约乘数/保证金/杠杆/净值/盈亏）→ 记决策链（`events`）→ 高压强平/达标判断。**权限隔离**：`SimTradeAgent`（第 20 个）白名单只读 `get_account_summary`/`get_position_detail`，调 `open/close/sim_trade` 抛 `PermissionError`；交易写接口唯一归 `ChiefAgent` / finance-macro MCP 的 trade 工具。价格取不到时 fail-closed 拒单（`no_quote`，绝不用估算价）。

- **双轨制**：`high_pressure`（净值 ≤0.8×初始资金强平 `stop_loss` / ≥盈利目标止盈 `target_reached` / **到截止日期自动平仓结束 `deadline`** / 账户级杠杆锁定）；`unlimited`（忽略资金约束、不设强平）。
- **合约乘数**：`USDCNY=X`=100000·杠杆20；`GC=F`/`CL=F`=100·1000·杠杆10；`AAPL`/`BTC-USD`=1·杠杆默认5。杠杆 clamp[1,30]。
- **存储**：SQLite `data/trade.db`（`accounts`/`positions`/`closed_trades`/`sim_runs`/`events`）。
- **MCP**：并入 `finance-macro` server（**13 工具**，其中模拟盘 1 个统一入口 `sim_trade`：`action=open|close|summary|detail|sim_round_step|wake_soon|wake_fire|wake_list|wake_due|wake_cancel|wake_condition` + mode/symbol/side/qty/leverage/profit_target_ratio/position_id/close_all/instruction/in_seconds/trigger_at/condition/title/poll_interval/timeout_sec/status/task_id；`core_engine.fetch_trade` 惰性加载 `monitor/trade_engine.py`，单一 MCP 入口，无独立 server）。
- **WebUI**：`/sim-trade` 页（免责声明 + **双 tab 切换**：`unlimited` 无限资金轨直接买入/平仓、`high_pressure` 高压轨手动创建一局含初始资金/目标盈利%/截止日期后跑决策 + 5s 轮询账户与决策链）。
- **测试**：`tests/test_trade_engine.py`（权限铁律 + 保证金 + 杠杆 + fail-closed + 强平/达标 + 胜率）。

> ⚠️ 模拟盘，无真实资金/经纪，仅供验证预测胜率，**不构成投资建议**。

### 3. CLI（finance_macro）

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
| data/tools.db | news/stocks/funds/policies/macro_series/macro_events/source_health/watchlist | 工具库（AI/MCP 底座）+ 宏观时序/事件 + 用户动态监控标的 |

---

## 七、使用须知

### 1. 数据源限制（本容器实测）

- **日/欧/亚太/美洲个股**：境内无日欧本地源（东财/新浪不覆盖日欧个股），用**美股 ADR**（新浪 `gb_` 前缀）代表（丰田 TM / 索尼 SONY / 阿斯麦 ASML / 台积电 TSM / 淡水河谷 VALE 等），行情/日K稳定可达。
- **yfinance 被限流**（YFRateLimitError 频繁），新浪回退是实际主力（汇率/商品/全球指数均走新浪）。
- **akshare 部分接口不可用**：`*_sina` 日线/指数接口报 `libmini_racer.so` 重定位错误（PRoot/musl），A股/港股日线走东财 push2 限流；可用 `stock_zh_a_spot_sina`（爬 70 页全市场快照，13.7s）。
- **被墙/受限**：Yahoo Finance（403）、Google News/Reuters/BBC（超时）、雪球（WAF）、东财 7x24（567）、财联社（404）。
- **可达**：新浪财经 7x24（zhibo.sina.com.cn）、FXStreet、CNBC、MarketWatch、FRED、gold-api、CBOE VIX。
- **黄金分钟级（分时）无可用外部源**：东财 `push2his.eastmoney.com` K线接口整体被墙（HTTPS curl 56 / HTTP curl 52，连早前可用的 `119.USDEUR` 也挂）、新浪 `GlobalFuturesMinKLine` 返回空、Yahoo 403、yfinance 限流、Stooq / gold-api 无历史分钟。→ **自建分时采集**：`monitor/market_data.py` 用可达的新浪 `hf_XAU` 实时现货逐分钟落库 `data/gold_minute.db`，`gold_intraday` 东财失败时回退本地序列（`/trends` 分时视图可见，图表带「本地自建分时」标注）。**只有从开始采集起逐分钟积累的数据，无历史分钟**；东财恢复后自动优先用真实历史分钟，无需改代码。后台采集线程间隔 `GOLD_MINUTE_SEC=60`（`GOLD_MINUTE_BG=0` 关闭）；接口 URL 集中在 `api.yml [gold]`。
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
/root/monitor-venv/bin/python -m pytest tests/ -q   # 期望 154 passed（含 test_trade_engine.py 交易子系统 16 用例）
```

### 6. 服务端异常告警（WebUI 弹通知）

守护进程遇到**数据源限流 / IP 封禁 / 抓取失败**时，WebUI 会**弹 toast 通知**，不用翻日志。

- **机制**：`monitor/alerts.py` 的 `alerts.add_alert(source, message, level)` 写入 `data/tools.db` 表 `alerts`（SQLite WAL，多进程并发安全）；WebUI 调 `/api/alerts`（未确认列表）与 `/api/alerts/ack`（确认，body `{ids:[...]}` 或空=全部）；前端 app.js 轮询 `/api/alerts`，**左上角**弹 toast（最多 3 条，`left: sidebar+12px; top: topbar+10px`，窄屏靠左），topbar 显示「⚠ 服务端告警 N 条」。
- **通知行为（2026-12-09 改版）**：toast 弹出 **10 秒后自动消失**（`alerts.toast_ttl_sec` 可配），只隐藏不确认——**topbar 计数保留**，用户仍知道有告警；点 toast 右上 ✕ 或「全部确认（N 条）」才真正 ack。**「全部确认」点击无响应 bug 已修**：`.alert-toast__ackall` 是 `.alert-toasts` 容器的直接子元素，容器 `pointer-events:none` 使其不可点，已补 `pointer-events:auto`。ack 后立即重拉（不等下一轮轮询）。
- **确认方式**：点 toast 右上 ✕ 确认该条，或点「全部确认（N 条）」清空；确认后的告警不再弹，可在 `data/tools.db` 表 `alerts` 查询历史（`ack=1`）。
- **去重**：同 `source + message` 在 **10 分钟**内只报一次，守护进程按轮次重复抓取不会刷屏。
- **已埋点位置**（出现即弹通知）：
  - **四个守护进程主循环兜底异常**（news_engine / stock_engine / analyzer / fund_engine 的「本轮异常（继续）」）——捕获 yfinance 限流（`YFRateLimitError`）、LLM 超时、连接重置等未预期异常；
  - `stock_engine`：实时行情获取失败（error）、本轮 N 只标的处理失败（数据源限流/封禁）、港股日K 腾讯 ifzq 被 WAF 拦截；
  - `news_engine`：某个新闻源采集失败（限流/封禁/超时，如「MarketWatch Top Stories 采集失败：rss 解析失败」）；
  - `analyzer`：LLM 事件分析失败（API 异常/限流/超时）；
  - `tools_api`：全球股市 yfinance 被限流（已自动回退新浪）。
- 新增埋点只需在异常处理处加一行 `alerts.add_alert("模块名", "人类可读描述", "warn"|"error")`。
- **「已恢复」通知**（不只看故障，也看好了没）：`alerts.resolve_source(source, detail)` 在数据源由失败转为正常时被 `source_health.record()` 自动调用——先确认该源全部未确认故障告警，再推一条 **ok 级**「已恢复：抓取恢复正常」。前端 toast 为**绿色边框 + 绿色来源标签**（`alert-toast--ok`），topbar 在无故障告警时显示绿色「✅ 部分数据源已恢复」；去重窗口同样适用（10 分钟内同一源不重复推）。实测：MarketWatch RSS 解析失败 → 下轮恢复后自动弹绿色恢复通知，无需翻日志确认。
- **LLM 分析重试上限**：新闻 LLM 分析失败时**不标已分析**（`analysis_log` 不含该条），下轮 `fetch_pending` 会重查（天然重试）；`llm_retry` 表记录每条失败次数，**连续失败 3 次**（`LLM_MAX_RETRY`）后标已分析并跳过，避免坏新闻永久占用每轮 LLM 预算（`MAX_ITEMS_PER_CYCLE=10`）；成功分析清除计数。

### 7. 数据源限流 / IP 封禁应对（本环境实测）

- **腾讯 WAF 封禁（返回 501 + `waf.tencent.com/501page`）**：`web.ifzq.gtimg.cn` 的 `501` **不是代码问题**，是**出口 IP 被腾讯风控封禁**。
  - **恢复办法**：**切换出口网络**（关 Wi-Fi 改用流量，或换网段）→ 出口 IP 变化后立即恢复，**无需改代码**；下轮 stock_engine 自动补抓日K，行情（新浪）本就不受影响。
  - 实测记录：出口 IP 从 `175.19.55.241`（联通 IPv4，被 WAF 封 501）换成 `2409:8918:...`（移动 IPv6）后，腾讯 ifzq 由 501 恢复 200，35 只港股日K（每只 500 根）一次补齐。
  - **告警文案带出口 IP + 处置提示**：腾讯 ifzq 失败时，`stock_engine` 现场查一次出口 IP（`https://api.ip.sb/ip`，5s 超时，失败则不带）并推告警「港股日K 获取失败（腾讯 ifzq 限流/IP 封禁），行情仍正常。**请尝试切换网络或者稍后自动重试**（当前出口 IP: x.x.x.x）」——出口 IP 直接写在告警里，可直接判断是否被封、换网后是否变化；同时登记 `source_health`，恢复时自动弹绿色「已恢复」。
  - **规避**：抓日K 已降速（0.4s/只）；封禁期间**不要反复刷**同一接口，以免封更久。
- **yfinance 限流**：`YFRateLimitError` 频繁，已自动回退新浪（`gb_` 个股 / `hf_` 商品 / 指数）；会弹 warn 告警，**回退后数据可用，无需处理**。
- **GDELT 429**：公共 API 对本 IP 持续 429，新闻 tone 长期为空属正常；重试间隔 ≥5s。
- **东财 push2his**：K线接口整体不可达（HTTPS curl 56 / HTTP curl 52，2026-12-11 复测连早前可用的 `119.USDEUR` 也挂——「协议必须用 HTTP」的结论已失效）；商品历史改新浪源、**黄金分钟线改自建采集**（见「七、1」）。基金日K 走 `api.fund.eastmoney.com`（不同域名，仍可用）。
- **akshare mini_racer**：musl/PRoot 下报 `OSError: Error relocating libmini_racer.so`，akshare 基本不可用；只有 `stock_zh_a_spot_sina` 能跑（爬 70 页全市场，过重，不做常规源）。
- **热重载是 StatReload**：本环境未装 watchfiles，uvicorn 用 `--reload --reload-dir` 时退化为 StatReload（轮询 mtime），**检测有秒级延迟**；改了代码没生效可 `touch` 该 .py 强制触发。

---

### 8. 数据源健康看板（`/sources`）

独立页面，展示**全部信息源**的成功 / 失败 / 失败原因 / 最后更新时间（不只是失败源）。

- **数据来自 `source_health` 表**（每源只保留最近一次结果，成功清空 reason，失败写原因）；由各抓取函数经 `source_health.record(源名, ok, reason)` 登记——宏观（FRED / CBOE / ForexFactory 等）、外汇、**新闻源（`news:` 前缀）**、港股日K（`stock:hk-kline`）。实测已覆盖 59 个源。
- **顶部统计**：正常 / 异常 / 陈旧 / 未确认告警；失败行红色描边，陈旧记录（超 24h 未更新）淡化显示。
- **页面顶部黄条**（base.html 内置）仍显示失败源列表，与看板互补：黄条是「当前有源不可达」，看板是「全部源的状态」。
- 与告警联动：源失败时弹红色告警，恢复时弹绿色「已恢复」（见「七、6」）。
- 5 秒自动刷新（`/partials/sources-refresh`），纯本地 SQLite 查询，不额外打数据源。

## 八、常见问题

| 问题 | 处理 |
|---|---|
| 端口拒绝但代码无错 | 容器重启杀了守护 → 重跑 `bash start_all.sh` |
| 新闻无多空标注 | api.yml `[llm]` 未配置或留空；配置后重启 analyzer |
| 标的详情「暂无历史走势」 | detail_fetcher 还在抓/该标的无日K源；访问 `/perf` 看队列 |
| 汇率/商品显示 — | yfinance 限流回退新浪失败；等刷新或检查网络 |
| 修改 api.yml 后不生效 | 各引擎进程内缓存，重启对应守护 |
| 弹「IP 封禁 / WAF」告警 | 出口 IP 被腾讯风控封（501page）。关 Wi-Fi 改用流量（或换网段）后，下轮自动恢复；行情不受影响 |
| 弹「数据源限流」告警 | 源方限流（yfinance/GDELT 等），已自动回退新浪；告警只是提示，不影响数据展示 |
| 弹绿色「已恢复」通知 | 该源由失败转为正常（`source_health` 状态翻转自动触发），**无需处理**；去 `/sources` 可看全部源当前状态 |
| 某源长期不更新 | 去 `/sources` 看「陈旧」计数与最后更新时间；陈旧记录超 24h 未更新会淡化显示 |
| 分时图无数据 / 只有几个点 | 外部分钟源全被墙，已改本地自建采集（新浪现货逐分钟），从开始采集起积累；服务关闭的时段会空档。东财恢复后自动切回真实历史分钟（见「七、1」） |
| 港股日K 暂无数据 | 腾讯 ifzq 被 WAF 封 → 换出口网络后下轮 stock_engine 自动补抓（见「七、7」） |

## 九、Vibe Video（知识动画短视频）

用真实金融数据生成 60 秒知识动画短视频（原计划浏览器逐帧截图，本容器 Chromium 缺系统库，实际走 PIL 逐帧渲染 + ffmpeg 合成）。

| 项 | 位置 |
|---|---|
| 依赖声明与渲染命令 | `vibe/README.md` |
| 集成方案与 9 条产品线映射 | `AGENT/VibeVideo集成方案.md` |
| 沙盒工程（分镜 / 分镜表 / 音频） | `.sandbox/films/gold2026/` |
| 首片成品 | `vibe/outputs/gold2026_final.mp4` |

**自动配音管线**（`vibe-voice-pipeline`）：本地 WASM（sherpa-onnx + Kokoro TTS），子句合成 / T0 对齐 / 发音规范化 / BGM 桥；`vibe_render` 参数 voice / speaker / speed / voice_db / sfx_db / jobs；主题 gold_rate / daily_report / news_digest。

**MCP 工具**：`vibe_preview`（抽帧预览）/ `vibe_render`（后台渲染）/ `vibe_status`（进度/结果）。

**铁律**：画面数字只读真值（LLM 只写文案不写数字）；`data/` 只读，试验代码只写 `.sandbox/`。

## 十、WebUI 全局字体（BicySans）

WebUI 全局使用程序化字体 **BicySans**（三档 Regular 400 / Medium 500 / Bold 700，`font-display: swap`），`--font` 与 `--font-num` 统一指向 BicySans；控件 `button/input/select/textarea{font-family:inherit}` 根除 WebView UA 默认 Arial；ECharts 全部 `setOption` 顶层 `textStyle.fontFamily='BicySans'`（坐标轴/图例/tooltip 统一）。

| 项 | 说明 |
|---|---|
| 字体文件 | `monitor/webapp/static/fonts/BicySans-{Regular,Medium,Bold}.ttf`（`--font` 首位；数字经 `--font-num` 一并指向 BicySans，数字非等宽） |
| 源文件 | `.font/output/BicySans-{Regular,Medium,Bold}.ttf`（构建脚本见 `.font/`） |
| 声明 | `OFL.txt`（上游许可全文）+ `NOTICE.txt`（衍生声明）随字体分发于 `static/fonts/`；TTF `name` 表含 OFL-1.1 版权/许可描述与许可 URL |
| 来源 | BicySans 是 **ZCOOL 青稞黄油（ZCOOL QingKe HuangYou）** 的 OFL-1.1 衍生作品 |
| 例外 | `<code>` 与 `.apiconfig-textarea`（API 配置粘贴框）保留等宽，便于阅读命令/YAML |

> 上传：`.font/output/` 与 `static/fonts/` 均入 git（`.font` 整体被 `.gitignore` 的 `.*` 忽略，上传需 `git add -f`）。
