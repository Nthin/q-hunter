# 历史评估支路 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在不改实时主链、不改 runtime 表、不改现有 DB schema 的前提下，为 `astock_qua.daily_kline` 增加独立 historical-eval 后端支路，输出稳定 `event_key`、固定规则的日线事件识别、真实 OHLC 固定持有回放，以及 `/api/historical-eval/*` 查询接口。

**Architecture:** 新增一条完全独立的历史评估读路径：`historical_market_data_service` 负责惰性历史库连接、symbol 规范化和 bar 加载，`historical_event_detector` 负责三类日线事件检测、`parameter_hash/source_fingerprint/event_key` 生成，`historical_strategy_adapter` 与 `historical_replay_service` 负责固定策略元数据和回放结果，`historical_eval_view_service` 负责 list/detail/decision/summary DTO 组装，`app/api/historical_eval.py` 仅做 HTTP 映射。现有 `data_ingest.py / feature_pipeline.py / paper_trading_service.py / app/db/models.py` 保持不动。

**Tech Stack:** FastAPI, Pydantic v2, SQLAlchemy engine/table reflection（只读历史库访问）, Python stdlib `datetime` / `zoneinfo` / `hashlib` / `json` / `decimal` / `re`, existing response naming conventions from `app/schemas/events.py` and `app/schemas/paper_trading.py`.

---

## 0. 实施约束

- 以 `docs/superpowers/specs/2026-03-26-historical-eval-design.md` 为唯一业务规则来源；若实现细节与旧代码习惯冲突，以该 spec 为准。
- 用户明确要求：**不生成测试文件、不运行测试、不额外写文档、不提交 git commit**。因此本计划不安排测试文件与测试命令，实施阶段仅使用 `lsp_diagnostics` 做静态校验。
- 不修改以下实时链文件：
  - `app/services/data_ingest.py`
  - `app/services/feature_pipeline.py`
  - `app/services/pipeline_runner.py`
  - `app/services/signal_service.py`
  - `app/services/strategy_service.py`
  - `app/services/paper_trading_service.py`
  - `app/db/models.py`
- 不修改 `app/db/base.py` 的全局 `engine / SessionLocal` 语义。历史库连接必须在新服务里**独立且惰性初始化**。
- 首期只交付**后端历史评估 API**；静态前端接线不在本计划内，后续若需要再单独拆计划。
- `historical_eval_cache_ttl_seconds` 本轮只加配置入口，不强制实现跨请求缓存；若实现过程中发现缓存会扩大改动面，则保持为保留配置，不引入缓存逻辑。

## 1. 范围说明

本计划只覆盖一个后端子系统：

```text
historical daily_kline source
  -> normalized historical bars
  -> daily event detection
  -> fixed-holding replay
  -> historical-only DTOs
  -> /api/historical-eval/*
```

不包含：

- 前端页面改造
- runtime 表持久化
- 复用现有 `EventInstance / PaperTrade* / DashboardSummary` ORM 数据源
- 复杂调度、离线预计算、跨请求缓存优化

## 2. 目标文件与职责

### 2.1 需要修改的现有文件

- `app/core/config.py:10-25`
  - 新增历史评估配置项，不影响现有 `database_url` 与策略平台 flags。
- `app/api/router.py:1-22`
  - 挂载新的 `historical_eval` 路由，保持现有实时路由顺序不被破坏。

### 2.2 需要新增的文件

- `app/schemas/historical_eval.py`
  - 定义 historical-eval 专用 query schema、list/detail/decision/summary DTO、strategy/replay/paper trade/portfolio snapshot DTO。
- `app/services/historical_market_data_service.py`
  - 历史库惰性连接、`daily_kline` 反射读取、symbol 规范化、查询参数校验、bar 加载与日期边界辅助。
- `app/services/historical_event_detector.py`
  - 三类日线事件检测、`parameter_hash`、`source_fingerprint`、`event_key`、`top_features`、`severity`、`signal_context`。
- `app/services/historical_strategy_adapter.py`
  - `HistoricalEventCandidate -> HistoricalStrategyPlan` 固定映射与 `rationale` 文案格式化。
- `app/services/historical_replay_service.py`
  - 固定持有 5 个交易日回放、状态判定、`replay_path`、`HistoricalPaperTradeSnapshot`、`HistoricalPortfolioSnapshotResponse`。
- `app/services/historical_eval_view_service.py`
  - list/detail/decision/summary 主编排、异常映射、排序分页、时间格式化、DTO 组装。
- `app/api/historical_eval.py`
  - `/events`、`/events/{event_key}`、`/events/{event_key}/decision`、`/dashboard/summary` 四个接口。

### 2.3 只读参考文件

- `docs/superpowers/specs/2026-03-26-historical-eval-design.md`
- `app/schemas/events.py:1-95`
- `app/schemas/paper_trading.py:1-83`
- `app/schemas/strategy.py:1-18`
- `app/api/events.py:1-33`
- `app/api/dashboard.py:1-12`
- `app/api/paper_trading.py:1-18`
- `app/services/event_service.py:1-252`
- `app/services/dashboard_service.py:1-227`
- `/Users/xxf/Documents/PythonWorkSpace/astock_qua/download_data.py:62-130`

## 3. 目标数据流

```text
GET /api/historical-eval/*
  -> HistoricalEvalViewService
      -> HistoricalMarketDataService
      -> HistoricalEventDetector
      -> HistoricalStrategyAdapter
      -> HistoricalReplayService
  -> historical-only DTOs
```

关键边界：

- 历史库访问只读，只触达 `daily_kline`。
- list/detail/decision/summary 共用同一套 symbol canonical、date scope、parameter hash、source fingerprint 规则。
- detail/decision 不依赖持久化事件表，必须按 `event_key` 同口径重算。

## 4. 实施顺序

```text
Task 1 配置与 historical-eval schema
  -> Task 2 历史数据访问与查询边界
  -> Task 3 事件检测与 strategy adapter
  -> Task 4 回放引擎与结果对象
  -> Task 5 视图编排与 API 接入
```

---

### Task 1: 配置入口与 historical-eval 专用 schema

**Files:**
- Modify: `app/core/config.py:10-25`
- Create: `app/schemas/historical_eval.py`
- Reference: `app/schemas/events.py:1-95`
- Reference: `app/schemas/paper_trading.py:1-83`
- Reference: `app/schemas/strategy.py:1-18`

- [ ] **Step 1: 在 `app/core/config.py` 中新增历史评估配置项**
  - 增加 `historical_eval_enabled: bool = False`
  - 增加 `historical_eval_database_url: str | None = None`
  - 增加 `historical_eval_max_limit: int = 200`
  - 增加 `historical_eval_max_date_span_days: int = 120`
  - 增加 `historical_eval_max_symbols_per_request: int = 20`
  - 增加 `historical_eval_cache_ttl_seconds: int = 300`
  - 保持现有 `database_url` 和策略平台 flags 原样可用

- [ ] **Step 2: 在 `app/schemas/historical_eval.py` 中先定义 query schema**
  - 新建 `HistoricalEventQueryParams`
  - 新建 `HistoricalSummaryQueryParams`
  - 两者都使用**原始字符串日期**字段：`start_date`、`end_date`、`as_of_date`
  - `symbols` 采用**单个逗号分隔字符串**输入，后续由 service 统一 split / trim / normalize / dedupe
  - `event_type` 只允许三类：`daily_breakout | daily_reversal | daily_volume_surge`
  - `HistoricalEventQueryParams` 必须显式包含 `limit`、`offset`
  - `HistoricalSummaryQueryParams` 不包含 `limit`、`offset`
  - `board` 在 query schema 中固定为 `int | None`，且只允许 `0 | 1 | 2`；其语义固定为按 `daily_kline.board` 原始事实值做等值过滤：`1 = 沪深主板`、`2 = 创业板`、`0 = 其他`

- [ ] **Step 3: 在 `app/schemas/historical_eval.py` 中定义 list/detail DTO**
  - 新建 `HistoricalEventListItem`
  - 新建 `HistoricalEventListResponse`
  - 新建 `HistoricalEventDetail`
  - 复用 `app.schemas.events.TopFeature` 作为 `top_features` 元素类型，避免重复定义
  - `HistoricalEventListItem` 必须显式包含：`event_key`、`symbol`、`event_type`、`start_ts`、`end_ts`、`severity`、`top_features`、`data_quality_status`、`data_source`、`evaluation_mode`、`as_of_date`、`detector_version`、`parameter_hash`
  - `HistoricalEventListItem` 还必须显式包含兼容字段：`sector`、`baseline_score`、`lob_score`、`baseline_status`、`lob_status`、`weak_label_hit`，这些字段首期固定存在且返回 `None`
  - `HistoricalEventDetail` 必须显式包含：列表项全部必填字段，以及 `trade_date`、`replay_version`、`source_fingerprint`、`strategy_name`、`strategy_action`、`paper_trade_status`
  - `HistoricalEventDetail` 也必须继续保留上述兼容字段：`sector`、`baseline_score`、`lob_score`、`baseline_status`、`lob_status`、`weak_label_hit`，首期固定存在且返回 `None`
  - `HistoricalEventDetail` 还必须预留回放摘要字段：`entry_date`、`exit_date`、`entry_price`、`exit_price`、`quantity`、`holding_days`、`gross_pnl`、`net_pnl`、`gross_return_bps`、`net_return_bps`、`max_drawdown_bps`
  - 当 `paper_trade_status != completed` 时，上述回放摘要字段必须在 schema 与组装逻辑中显式返回 `None`，不能省略、不能填默认值

- [ ] **Step 4: 在 `app/schemas/historical_eval.py` 中定义 decision/strategy/replay DTO**
  - 新建 `HistoricalStrategyPlan`
  - 新建 `HistoricalReplayPointSnapshot`
  - 新建 `HistoricalPaperTradeSnapshot`
  - 新建 `HistoricalPortfolioSnapshotResponse`
  - 新建 `HistoricalEventDecisionResponse`
  - `HistoricalStrategyPlan` 必须显式包含：`event_key`、`symbol`、`operation_profile`、`strategy_family`、`strategy_template`、`strategy_name`、`action`、`policy_hint`、`target_position_pct`、`entry_delay_minutes`、`planned_holding_minutes`、`planned_holding_trading_days`、`expected_edge_bps`、`confidence`、`rationale`
  - `HistoricalReplayPointSnapshot` 只保留：`seq_no`、`phase`、`ts`、`reference_price`、`low_price`、`high_price`、`note`；不要新增 `liquidity_score`
  - `HistoricalPaperTradeSnapshot` 必须显式包含：`event_key`、`symbol`、`paper_trade_status`、`entry_date`、`exit_date`、`entry_price`、`exit_price`、`quantity`、`holding_days`、`gross_pnl`、`net_pnl`、`gross_return_bps`、`net_return_bps`、`max_drawdown_bps`
  - `HistoricalPortfolioSnapshotResponse` 必须显式包含：`event_key`、`paper_trade_status`、`initial_cash`、`allocated_cash`、`remaining_cash`、`position_market_value`、`ending_equity`、`net_pnl`、`net_return_bps`
  - `HistoricalEventDecisionResponse` 必须显式包含：`event_key`、`symbol`、`data_source`、`evaluation_mode`、`as_of_date`、`detector_version`、`replay_version`、`source_fingerprint`、`paper_trade_status`、`strategy_plan`、`replay_path`、`paper_trade`、`portfolio_snapshot`
  - `HistoricalEventDecisionResponse.paper_trade_status` 必须始终存在；`paper_trade`、`portfolio_snapshot` 在非完成态显式为 `None`

- [ ] **Step 5: 在 `app/schemas/historical_eval.py` 中定义 summary DTO**
  - 新建 `HistoricalDashboardSummaryResponse`
  - 新建 `HistoricalSummaryScope`
  - `HistoricalSummaryScope` 必须显式包含：`start_date`、`end_date`、`as_of_date`、`symbols`、`event_type`、`board`
  - `HistoricalDashboardSummaryResponse` 必须显式包含：`data_source`、`evaluation_mode`、`query_start_date`、`query_end_date`、`summary_scope`、`total_events`、`covered_symbols`、`paper_trade_count`、`winning_trade_count`、`win_rate`、`total_net_pnl`、`avg_net_return_bps`、`max_drawdown_bps`
  - 不要引入 `ending_total_equity`、`cash_balance`、`open_position_count` 等 runtime 账户字段

- [ ] **Step 6: 用 `lsp_diagnostics` 校验 `app/core/config.py` 与 `app/schemas/historical_eval.py`**

### Task 2: 历史数据访问层与查询边界

**Files:**
- Create: `app/services/historical_market_data_service.py`
- Reference: `app/core/config.py:10-25`
- Reference: `/Users/xxf/Documents/PythonWorkSpace/astock_qua/download_data.py:62-130`

- [ ] **Step 1: 在 `historical_market_data_service.py` 中定义内部对象与异常类型**
  - 定义内部 `HistoricalBar` 数据对象，字段显式固定为：`symbol`、`name`、`trade_date`、`open`、`high`、`low`、`close`、`volume`、`amount`、`amplitude`、`change_pct`、`change_amt`、`turnover_rate`、`market_cap`、`board`
  - 定义内部 `HistoricalQueryScope` 数据对象，字段显式固定为：`start_date`、`end_date`、`as_of_date`、`symbols`、`event_type`、`board`、`limit`、`offset`
  - 定义内部异常：`HistoricalEvalConfigError`、`HistoricalEvalValidationError`
  - 不把这些内部对象塞回 runtime schema 文件

- [ ] **Step 2: 实现历史库惰性初始化**
  - 在该文件内实现 `_get_historical_engine()`
  - 在该文件内实现 `_get_daily_kline_table()`
  - 使用 `settings.historical_eval_database_url`
  - 未开启 `historical_eval_enabled` 或 URL 缺失时抛 `HistoricalEvalConfigError`
  - 不修改 `app/db/base.py`

- [ ] **Step 3: 实现 symbol 规范化与 `symbols` 输入解析**
  - 新建 `normalize_symbol(raw: str) -> str`
  - 规则固定为：去空白、转大写、去 `.SH/.SZ/.BJ/.HK/.US` 后缀、去 `SH/SZ/BJ/HK/US` 前缀、仅保留数字、若长度 >= 6 则取最后 6 位
  - 非法输入直接抛 `HistoricalEvalValidationError`
  - 新建 `parse_symbols_csv(raw: str | None) -> list[str] | None`
  - 输出必须去重并按升序排序，保证 query scope 稳定

- [ ] **Step 4: 实现 query scope 校验与日期边界处理**
  - 新建 `build_query_scope(...)`
  - 校验 `start_date <= end_date <= as_of_date`
  - 校验 `limit <= historical_eval_max_limit`
  - 校验日期跨度不超过 `historical_eval_max_date_span_days`
  - 校验 symbol 数量不超过 `historical_eval_max_symbols_per_request`
  - 校验 `board` 若传入则只能是 `0/1/2`，并按 `daily_kline.board` 原始事实值做等值过滤
  - `as_of_date` 为空时默认等于 `end_date`

- [ ] **Step 5: 实现 `daily_kline` 读取与 bar 映射**
  - 先在 SQL 层应用 `symbols` / `board` / `trade_date <= as_of_date` 过滤，**不要**使用“90 个自然日”之类近似 envelope
  - list / summary 路径采用**两阶段精确交易日边界算法**：
    1. 先只查询候选 universe 的 `code/trade_date` 交易日历，按 canonical `symbol` 分组并升序排序
    2. 对每个 symbol，找到其在 `[start_date, end_date]` 内的首个可见交易日；再向前精确回退最多 `20` 个该 symbol 自身的交易日，得到该 symbol 的 `load_start_date`
    3. 若某 symbol 在 `[start_date, end_date]` 内完全没有可见交易日，则该 symbol 不进入后续 full-bar 读取
    4. 第二阶段按每个 symbol 的精确 `load_start_date .. as_of_date` 读取 full bars；若实现上需要分批查询，可以按 symbol 批次执行，但最终输入 detector 的 bar slice 必须与该精确交易日边界完全一致
  - detail / decision 路径必须采用**单 symbol 精确重算算法**：
    1. 先根据 `event_key` 锚定 canonical `symbol/trade_date/as_of_date`
    2. 查询该 symbol 在 `trade_date <= d <= as_of_date` 范围内的交易日历并升序排序
    3. 精确推导 `lookback_start_date`、`observed_last_date`、`entry_date`、`planned_exit_date`、`fingerprint_end_date`
    4. 只读取该 symbol 在 `[lookback_start_date, fingerprint_end_date]` 闭区间内的 full bars
  - `HistoricalBar.symbol` 一律写 canonical 6 位数字字符串，不保留原始 `code_full`

- [ ] **Step 6: 实现 date-boundary 辅助函数，供 detector/replay 共用**
  - 提供“某 symbol 在某 date 之前最近 N 个交易日”辅助函数
  - 提供 `observed_last_date`、`entry_date`、`planned_exit_date`、`fingerprint_end_date` 推导辅助函数
  - `fingerprint_end_date` 必须严格遵守 spec：`planned_exit_date` 存在时取之，否则固定取 `observed_last_date`
  - 保证 list/detail/decision/summary 走同一套边界逻辑

- [ ] **Step 7: 用 `lsp_diagnostics` 校验 `app/services/historical_market_data_service.py`**

### Task 3: 事件检测、event_key/source_fingerprint 与 strategy adapter

**Files:**
- Create: `app/services/historical_event_detector.py`
- Create: `app/services/historical_strategy_adapter.py`
- Reference: `docs/superpowers/specs/2026-03-26-historical-eval-design.md`
- Reference: `app/schemas/historical_eval.py`

- [ ] **Step 1: 在 `historical_event_detector.py` 中冻结 detector 常量与 event_key 规则**
  - 定义 `DETECTOR_VERSION = "v1_daily_bar_core"`
  - 定义 detector 参数常量与 canonical `parameter_hash` 输入对象
  - 定义唯一 `EVENT_KEY_REGEX`
  - 定义强类型 `HistoricalEventCandidate` 内部对象，字段显式固定为：`event_key`、`symbol`、`event_type`、`trade_date`、`start_ts`、`end_ts`、`as_of_date`、`detector_version`、`parameter_hash`、`replay_version`、`source_fingerprint`、`severity`、`top_features`、`data_quality_status`、`signal_context`
  - 新建 `parse_event_key(event_key: str)`，非法直接抛 `HistoricalEvalValidationError`

- [ ] **Step 2: 实现 canonical JSON / hash helper**
  - 新建 `build_parameter_hash()`
  - 新建 `build_source_fingerprint(...)`
  - 严格按 spec 使用 UTF-8、`ensure_ascii = false`、无额外空白、小写 sha1 截断
  - `source_fingerprint` 必须使用闭区间 `[lookback_start_date, fingerprint_end_date]`
  - 当 future bars 不足时，`fingerprint_end_date` 固定使用 `observed_last_date`，不能虚构 exit 日期

- [ ] **Step 3: 实现三类事件检测主循环**
  - 新建 `detect_events(scope, bars_by_symbol) -> list[HistoricalEventCandidate]`
  - 只在 `trade_date ∈ [start_date, end_date]` 且 `trade_date <= as_of_date` 时发出候选
  - 严格按 spec 公式实现 `daily_breakout`、`daily_reversal`、`daily_volume_surge`
  - detector 失败态只做跳过，不生成 `HistoricalEventCandidate`
  - 对外返回的 candidate 必须统一 `data_quality_status = "ok"`

- [ ] **Step 4: 把 event metadata 一次性放进 candidate，避免后续重复分叉**
  - 在 `HistoricalEventCandidate.signal_context` 中保留：`lookback_start_date`、`observed_last_date`、`entry_date`、`planned_exit_date`、`fingerprint_end_date`
  - 同时放入本事件的 `top_features` 原始数值上下文，供 strategy/replay 复用
  - `signal_context` 还要显式包含后续 replay_path 需要的固定时点上下文：`failed_hold_index`（仅 replay 失败时计算）、`start_ts`、`end_ts` 的原始日期来源说明，避免 view 层自行二次推导
  - 这样 detail/decision 不需要再次自由推导边界

- [ ] **Step 5: 在 `historical_strategy_adapter.py` 中实现固定 strategy plan 映射**
  - 新建 `build_strategy_plan(event) -> HistoricalStrategyPlan`
  - 固定填充 `operation_profile`、`strategy_family`、`strategy_template`、`strategy_name`、`action`、`policy_hint`、`target_position_pct`、`entry_delay_minutes`、`planned_holding_minutes`、`planned_holding_trading_days`、`expected_edge_bps`、`confidence`
  - 单独实现 `_format_rationale_value(value: float) -> str`，严格遵守“最多 6 位小数、ROUND_HALF_UP、去尾零、禁止科学计数法、`-0 -> 0`”
  - 按 spec 固定模板生成 `rationale`

- [ ] **Step 6: 用 `lsp_diagnostics` 校验 `historical_event_detector.py` 与 `historical_strategy_adapter.py`**

### Task 4: 固定持有回放引擎与 completed/失败态结果对象

**Files:**
- Create: `app/services/historical_replay_service.py`
- Reference: `app/schemas/historical_eval.py`
- Reference: `app/schemas/paper_trading.py:1-83`

- [ ] **Step 1: 在 `historical_replay_service.py` 中定义回放主入口与内部上下文**
  - 新建 `replay_event(event, symbol_bars, strategy_plan) -> HistoricalReplayResult`
  - 定义强类型 `HistoricalReplayResult` 内部对象，字段显式固定为：`event_key`、`symbol`、`strategy_plan`、`replay_version`、`entry_date`、`exit_date`、`entry_price`、`exit_price`、`quantity`、`holding_days`、`trade_status`、`gross_pnl`、`net_pnl`、`gross_return_bps`、`net_return_bps`、`max_drawdown_bps`、`replay_path`、`portfolio_snapshot`
  - 不从数据库查 runtime 表
  - 只消费 event candidate、strategy plan 与同 symbol 的 bar 序列

- [ ] **Step 2: 固定 replay 状态判定顺序**
  - 顺序固定为：
    1. `insufficient_future_bars`
    2. `invalid_entry_bar`
    3. `skipped_insufficient_cash`
    4. `invalid_hold_bar`
    5. `invalid_exit_bar`
    6. `completed`
  - 一旦命中前序状态，不再继续向后补算其他状态
  - 保证同一事件不会因实现者顺序不同返回不同 `paper_trade_status`

- [ ] **Step 3: 实现 completed 态的资金与收益口径**
  - `quantity` 必须满足买入总成本约束且为最大整手数
  - `holding_days` 固定写 `5`
  - `HistoricalPaperTradeSnapshot` 输出完成态全字段
  - `HistoricalPortfolioSnapshotResponse` 固定使用 spec 的终态单事件资金桶公式：
    - `allocated_cash = 买入成本`
    - `remaining_cash = initial_cash - allocated_cash + 卖出净额`
    - `position_market_value = 0`
    - `ending_equity = remaining_cash`

- [ ] **Step 4: 实现 replay_path 生成器**
  - 新建 `_build_replay_path(...)`
  - completed 固定 7 点
  - `insufficient_future_bars` / `skipped_insufficient_cash` / `invalid_entry_bar` 固定 2 点
  - `invalid_exit_bar` / `invalid_hold_bar` 固定 7 点
  - 所有时间字符串统一格式化为 `yyyy-MM-dd HH:mm:ss`（Asia/Shanghai）
  - `replay_path.ts` 的 phase 映射必须写死：`observe -> trade_date 15:00:00`、`entry -> entry_date 09:30:00`、`hold -> holding_trade_date 15:00:00`、`exit -> exit_date 15:00:00`
  - `insufficient_future_bars` 必须使用 `observed_last_date 15:00:00` 作为失败态 `exit` 点 `ts`
  - `reference_price/low_price/high_price` 必须按 spec 的 phase 规则赋值；若 phase 核心字段无效则三者统一 `None`
  - `invalid_hold_bar` 必须在首个失败 `hold` 点开始直到最后 `exit` 点，把三类价格字段全部清空为 `None`
  - 失败态 `note` 只能使用 spec 固定模板，其余点 `note = ""`

- [ ] **Step 5: 实现非完成态 nullability 规则**
  - 非完成态只返回 `paper_trade_status`、`strategy_plan`、`replay_path`
  - `paper_trade = None`
  - `portfolio_snapshot = None`
  - detail/decision 需要的数值字段全部显式为 `None`

- [ ] **Step 6: 用 `lsp_diagnostics` 校验 `app/services/historical_replay_service.py`**

### Task 5: 视图编排、HTTP 接口与路由接入

**Files:**
- Create: `app/services/historical_eval_view_service.py`
- Create: `app/api/historical_eval.py`
- Modify: `app/api/router.py:1-22`
- Reference: `app/api/events.py:1-33`
- Reference: `app/api/dashboard.py:1-12`
- Reference: `app/api/paper_trading.py:1-18`
- Reference: `app/services/event_service.py:1-252`
- Reference: `app/services/dashboard_service.py:1-227`

- [ ] **Step 1: 在 `historical_eval_view_service.py` 中定义主服务与异常映射**
  - 新建 `HistoricalEvalViewService`
  - 提供 `list_events()`、`get_event_detail()`、`get_event_decision()`、`get_summary()` 四个入口
  - 定义 `HistoricalEvalNotFoundError`、`HistoricalEvalSourceDriftError`
  - 把 HTTP 映射写成硬规则：
    - `422`：非法 `event_key`、非法 symbol、`start_date > end_date`、`end_date > as_of_date`、日期跨度超限、`limit` 超限、symbol 数量超限、非法 `event_type`、非法 `board` 过滤值
    - `503`：`historical_eval_enabled = false`、`historical_eval_database_url` 缺失、历史库 engine 初始化失败、历史库连接/首个查询失败
    - `404`：`event_key` 合法且 `source_fingerprint` 一致，但重算后找不到对应 candidate
    - `409`：`source_fingerprint` 漂移

- [ ] **Step 2: 实现列表流**
  - 校验 query params
  - 加载 bars
  - 调 detector
  - 按 `trade_date desc, symbol asc, event_type asc, event_key asc` 排序
  - 基于固定排序做 `offset/limit`
  - 组装 list DTO 时必须把 `start_ts` 固定写成 `trade_date 09:30:00`、`end_ts` 固定写成 `trade_date 15:00:00`，且统一使用 `yyyy-MM-dd HH:mm:ss`（Asia/Shanghai）
  - 组装 `HistoricalEventListResponse`

- [ ] **Step 3: 实现 detail / decision 重算流**
  - 先解析 `event_key`
  - 再只加载该 symbol 在 `event_key` 锚定范围内所需 bars
  - 重跑 detector，找到完全匹配的 candidate
  - 若当前 `source_fingerprint` 与 key 不一致，抛 `HistoricalEvalSourceDriftError`
  - 若 `source_fingerprint` 一致但找不到候选，抛 `HistoricalEvalNotFoundError`
  - detail / decision 输出中的所有时间字符串统一使用 `yyyy-MM-dd HH:mm:ss`（Asia/Shanghai）
  - decision 的 `replay_path.ts` 必须严格复用 Task 4 固定映射，不允许 view 层自行重新推断 phase 时间
  - detail 组装 `HistoricalEventDetail`
  - decision 组装 `HistoricalEventDecisionResponse`

- [ ] **Step 4: 实现 summary 流**
  - 与 list 共享同一 query scope 和 detector
  - 汇总 `total_events`、`covered_symbols`
  - 只基于 `paper_trade_status = completed` 的 replay 结果统计 `paper_trade_count`、`winning_trade_count`、`win_rate`、`total_net_pnl`、`avg_net_return_bps`、`max_drawdown_bps`
  - `summary_scope.symbols` 存放 canonical、去重、升序后的 symbol 列表

- [ ] **Step 5: 在 `app/api/historical_eval.py` 中新增四个接口**
  - `GET /historical-eval/events`
  - `GET /historical-eval/events/{event_key}`
  - `GET /historical-eval/events/{event_key}/decision`
  - `GET /historical-eval/dashboard/summary`
  - 风格贴近 `events.py` / `paper_trading.py` / `dashboard.py`：模块级 service 单例 + `HTTPException` 映射
  - 建议将“历史评估未启用 / 未配置数据源”统一映射为 `503 Service Unavailable`

- [ ] **Step 6: 在 `app/api/router.py` 中挂载 `historical_eval` 路由**
  - 新增 import
  - 新增 `api_router.include_router(historical_eval_router)`
  - 不调整已有实时路由 prefix 与 tags

- [ ] **Step 7: 用 `lsp_diagnostics` 校验所有新增/修改文件**
  - `app/core/config.py`
  - `app/api/router.py`
  - `app/api/historical_eval.py`
  - `app/schemas/historical_eval.py`
  - `app/services/historical_market_data_service.py`
  - `app/services/historical_event_detector.py`
  - `app/services/historical_strategy_adapter.py`
  - `app/services/historical_replay_service.py`
  - `app/services/historical_eval_view_service.py`

## 5. 实施完成判断

满足以下条件即可认为本计划完成：

- `app/core/config.py` 已具备 historical-eval 配置项
- 新的 historical-eval schema / services / API 文件全部存在并通过 `lsp_diagnostics`
- `/api/historical-eval/events` 能按 spec 固定排序与分页返回事件
- `/api/historical-eval/events/{event_key}` 与 `/decision` 基于 `event_key` 重算，且能区分 `404` 与 `409 historical_source_drifted`
- `/api/historical-eval/dashboard/summary` 只统计 `completed` 样本的收益口径
- 现有实时路由、runtime DB、paper trading 主链文件未被改动

## 6. 实施后记录要求

实现结束后，向用户汇总这次自主决策的关键选择，至少包括：

- `symbols` 输入采用逗号分隔字符串并在 service 中规范化
- 历史库连接放在新 service 内惰性初始化，不改 `app/db/base.py`
- `source_fingerprint` 右边界在 future bars 不足时固定为 `observed_last_date`
- `replay` 状态判定顺序
- completed 态 `portfolio_snapshot` 的终态资金桶口径
