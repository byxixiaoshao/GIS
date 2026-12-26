# StockModule 骨架实现 · 完成报告

> 依据：`.notes/06-代码部/架构重构设计-给代码部.md`（2.1 通用设计 + 2.2 对照表 stock 列 + 2.3 特殊适配）
> + `.notes/01-架构学习/architecture-intelligence-module.md`（7.1 通用设计）。
> 样板：`body/intel/news/module.py`（NewsModule 5 类骨架 + `_adapt` 委托 engine，不复制实现；惰性导出）。

## 一、任务

给拷贝项目 `/root/workspace_backup_20261224` 的 stock 情报模块实现 5 类方法骨架
（`StockModule` 类：`fetch_data`/`clean_data`/`store_data`/`output_data`/`request`/`_adapt`），
收拢 stock 域现有逻辑（实时行情 + 历史）。硬规则：只改拷贝项目；主项目零改动；
向后兼容（不改语义/签名/DB schema/API 契约）；fail-closed；收拢不改行为（stock 行情输出不变）。

## 二、改动文件（仅 2 个）

| 文件 | 改动 |
|---|---|
| `body/intel/stock/module.py` | **新增**：`StockModule` 类（5 类骨架 + `_adapt`，全部委托现有实现，不复制逻辑） |
| `body/intel/stock/__init__.py` | 加 PEP 562 `__getattr__` 惰性导出 `StockModule`（保持 `fetch_stock`/`get_global_markets` 顶层导出不变） |

未改动：`collect.py`/`tools.py`/`stock_engine.py`（时间戳保持原样）；主项目 `/root/workspace` 零改动（无 `module.py`）。

## 三、StockModule 5 类映射（照 news 样板，收拢不改行为）

| 方法 | 委托（现有实现） | 说明 |
|---|---|---|
| ① `fetch_data` | `collect.fetch_stock`（实时，MCP 语义）／`stock_engine.fetch_realtime`（引擎实时 dict）／`fetch_daily_cn/us/hk`（历史 OHLCV） | `history=False` 默认实时；`history=True` 按 `kind` 分派历史日K |
| ② `clean_data` | 逐条 `_adapt`（从 fetch 抽出时段适配） | 无效条目丢弃，无有效 → `[]`（fail-closed） |
| ③ `store_data` | `stock_engine.run_cycle`（完整一轮采集落库，行为零改动） | 落库所需字段（prev_close/OHLCV/指标）由引擎自取，`fetch_stock` 条目不直接落 `stock_latest`（缺指标字段） |
| ④ `output_data` | `tools.get_global_markets`（默认，全球市场 JSON）／`get_snapshot`（WebUI 快照）／`get_history`（历史序列） | `snapshot=True`/`history=True` 分派 |
| ⑤ `request` | `stock_engine._get`（新浪/腾讯带 Referer 防 403） | 非 200 抛 RuntimeError；调用方 fail-closed |
| `_adapt` | `core_engine._session_marker`（时段）+ as_of 补全 | 美A港时段适配（stock 特有）；幂等（缺字段才补）；as_of 不可推 → `None` 不伪造 |

## 四、验证结果

1. **语法**：`py_compile module.py __init__.py` ✅
2. **行为对比（收拢不改语义）**：
   - `StockModule().fetch_data(us=..,cn=..,hk=..) == collect.fetch_stock(...)` → `a == b` **True**（委托同一实现）。
   - `fetch_data(history=True, symbol='sh600519')` → 5 行标准 OHLCV（`date/open/high/low/close/volume`，close=1531.49）。
   - `output_data(snapshot=True)` → 5748 行快照（读库，无网络）。
   - `_adapt({'symbol':'sh600519'})` → 补 `session=weekend`/`is_stale=True`/`market=cn_equity`（周末诚实标记）。
   - `clean_data` → 3 条有效（`None`/空 `symbol` 丢弃）。
3. **pytest（相关）**：`test_quant_calc.py` → **13 passed**（涉及 stock 域 `get_global_markets` 工具链）。
4. **惰性导出 + 向后兼容**：`import domains.stock` 后 `module` 未加载（惰性，PEP 562）；访问 `StockModule` 才加载；`fetch_stock`/`get_global_markets` 顶层导出不变。
5. **主项目零改动**：`/root/workspace/body/intel/stock/` 无 `module.py`。

## 五、硬规则合规

- **只改拷贝项目** ✅（仅 `module.py` 新增 + `__init__.py` 惰性导出）。
- **主项目零改动** ✅。
- **向后兼容** ✅（不改现有 `fetch_stock`/`get_global_markets`/`stock_engine.*` 语义/签名/DB schema/API 契约）。
- **fail-closed** ✅（`clean_data` 无有效 → `[]`；`request` 非 200 抛；`_adapt` as_of 不可推 → `None`，不伪造）。
- **收拢不改行为** ✅（所有方法委托现有实现，不复制逻辑；`fetch_data`/`output_data` 与现有输出一致）。
