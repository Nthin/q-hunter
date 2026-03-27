# 实时自动闭环与实时数据切换 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在不改现有 detector/strategy 业务规则、不改 DB schema、且不自动 simulator submit 的前提下，为仓库补齐 bridge_quote -> `NormalizedTick/NormalizedWindow` -> 事件入库 -> orchestration -> paper-only execution 的最小可用 realtime 闭环，并提供 `/api/realtime/*` 控制面。

**Architecture:** 沿用现有 `NormalizedTick / NormalizedWindow` 与 `pipeline_runner` 后半段作为统一事件识别主链，在其前面新增 `realtime_market_data_service` 做 bridge quote 拉取与规范化，在其外层新增 `realtime_loop_service` 管理进程内 tick buffer、闭合窗口、processed window 幂等与自动推进。为避免破坏现有手工 simulator 链路，本次只允许 realtime auto path 推进到 orchestration 与 paper-only execution；如需触发现有 execution 自动入口，必须通过 `force_route_target=paper` 一类最小补口把 simulator/future_live 从 realtime path 中排除。

**Tech Stack:** FastAPI、Pydantic v2、SQLAlchemy ORM（沿用现有 runtime DB 访问）、Python stdlib `threading` / `time` / `datetime` / `zoneinfo` / `dataclasses` / `typing`、现有 `data_ingest.py` / `pipeline_runner.py` / `orchestration_service.py` / `execution_orchestrator_service.py` / `gmtrade_bridge/main.py`。

---

## 0. 实施约束

- 以 `docs/superpowers/specs/2026-03-26-realtime-loop-and-source-switch-design.md` 为唯一业务规则来源；若旧代码习惯与该 spec 冲突，以 spec 为准。
- 用户明确要求：**不生成测试文件、不运行测试、不额外写文档、不提交 git commit**。因此本计划不安排测试文件与测试命令，实施阶段仅使用 `lsp_diagnostics` 做静态校验。
- 当前需求**直接在 `master` 主工作区开发**，不要创建 worktree，不要切分支。
- 不修改以下文件：
  - `app/services/feature_pipeline.py`
  - `app/services/signal_service.py`
  - `app/services/strategy_service.py`
  - `app/services/simulator_integration_service.py`
  - `app/db/models.py`
- 不新增数据库表，不改现有 ORM schema，不把 realtime loop 状态持久化到 DB。
- realtime auto path **禁止**自动 simulator submit，禁止创建 `route_target=simulator/future_live` 的自动 `ExecutionIntent`。
- 首期不做前端接线；控制面仅通过 `/api/realtime/*` 暴露。

## 1. 范围说明

本计划只覆盖一个后端子系统：

```text
bridge /quotes/snapshot
  -> realtime_market_data_service
  -> data_ingest shared window helper
  -> pipeline_runner realtime entry
  -> EventInstance
  -> OrchestrationService.run_from_event(...)
  -> paper-only execution trigger
  -> /api/realtime/state|start|stop|run-once
```

不包含：

- websocket / streaming consumer
- 自动 simulator submit
- 多进程 / 多实例协调
- 前端菜单、页面、静态控制台接线
- 新事件规则或 detector 阈值调整
- bridge 侧除 `/quotes/snapshot` 最小 quote 契约之外的扩展重构

## 2. 目标文件与职责

### 2.1 需要修改的现有文件

- `app/core/config.py`
  - 新增 realtime 配置项，不影响现有 historical-eval 与 strategy platform 配置。
- `app/services/data_ingest.py`
  - 抽出共享的 tick -> tumbling window helper；保留现有 CSV 入口契约。
- `app/services/pipeline_runner.py`
  - 保留离线 `run_pipeline()`；新增 realtime 入口或共享后半段入口，返回 `inserted_event_ids`。
- `app/services/orchestration_service.py`
  - 仅做最小补口，使 realtime auto path 能走明确的自动推进入口而不产生双触发。
- `app/services/execution_orchestrator_service.py`
  - 仅做最小补口，为 realtime auto path 强制 `route_target=paper`。
- `app/api/router.py`
  - 追加挂载 realtime 路由。
- `gmtrade_bridge/main.py`
  - 仅补 `/quotes/snapshot` 响应契约，满足 spec 要求的 11 个顶层字段。

### 2.2 需要新增的文件

- `app/schemas/realtime.py`
  - 定义 `/api/realtime/*` 的 state 与 cycle result 响应 schema。
  - 这是对 spec 的**最小结构化 API schema 扩展**，只承载 state / cycle result / run-once response，不引入新的业务语义或持久化模型。
- `app/services/realtime_market_data_service.py`
  - bridge quote 拉取、token/header 组装、top-level contract 校验、record 级 `NormalizedTick` 转换。
- `app/services/realtime_loop_service.py`
  - 进程内 loop 状态、tick buffer、closed window 生成、processed window 幂等、run-once/start/stop 与自动推进主编排。
- `app/api/realtime.py`
  - `/api/realtime/state`、`/start`、`/stop`、`/run-once` 四个接口。

### 2.3 只读参考文件

- `docs/superpowers/specs/2026-03-26-realtime-loop-and-source-switch-design.md`
- `docs/windows-gm-api-terminal-setup.md`
- `app/services/data_ingest.py`
- `app/services/pipeline_runner.py`
- `app/services/orchestration_service.py`
- `app/services/execution_orchestrator_service.py`
- `app/api/events.py`
- `app/api/dashboard.py`
- `app/api/paper_trading.py`
- `gmtrade_bridge/main.py`

## 3. 目标数据流

```text
POST /api/realtime/run-once
  -> RealtimeLoopService.run_once()
      -> RealtimeMarketDataService.fetch_quote_snapshot(symbol)
      -> RealtimeMarketDataService.to_normalized_tick(snapshot)
      -> data_ingest shared tumbling-window helper
      -> pipeline_runner.run_realtime_pipeline(windows)
      -> inserted_event_ids
      -> OrchestrationService realtime auto entry
      -> ExecutionOrchestratorService realtime paper-only auto entry
  -> { state: RealtimeLoopState, cycle_result: RealtimeCycleResult }
```

关键边界：

- provider 只接受 `/quotes/snapshot` 的 11 个顶层字段，不从 `quote_context` 猜测。
- symbol 级坏数据只 skip symbol；payload/envelope 级错误直接 fail cycle。
- realtime 幂等仅限单进程生命周期内；真正幂等键是 `processed_window_keys[(symbol,start_ts,end_ts)]`。
- 事件入库提交后才标记 processed window；下游失败不撤销 processed。
- execution 自动推进只允许 paper-only。

## 4. 实施顺序

```text
Task 1 配置与 realtime schema
  -> Task 2 bridge quote provider 与 gmtrade_bridge 契约补口
  -> Task 3 data_ingest / pipeline_runner 共享 realtime 后半段
  -> Task 4 realtime auto path 的 orchestration / execution paper-only 补口
  -> Task 5 RealtimeLoopService 内部状态机与幂等主流程
  -> Task 6 realtime API 与路由接入
```

---

### Task 1: 配置入口与 realtime API schema

**Files:**
- Modify: `app/core/config.py:10-31`
- Create: `app/schemas/realtime.py`
- Reference: `docs/superpowers/specs/2026-03-26-realtime-loop-and-source-switch-design.md:401-617`

- [ ] **Step 1: 在 `app/core/config.py` 中新增 realtime 配置项**
  - 增加 `realtime_loop_enabled: bool = False`
  - 增加 `realtime_source_type: str = "bridge_quote"`
  - 增加 `realtime_symbols: str | None = None`
  - 增加 `realtime_bridge_base_url: str | None = None`
  - 增加 `realtime_bridge_bearer_token: str | None = None`
  - 增加 `realtime_poll_interval_seconds: int = 5`
  - 增加 `realtime_quote_staleness_seconds: int = 8`
  - 增加 `realtime_auto_orchestration_enabled: bool = True`
  - 增加 `realtime_autostart_on_boot: bool = False`
  - 不改现有 `database_url`、`historical_eval_*`、`strategy_platform_*`
  - 只新增 realtime 专用配置；不要 fallback 到现有 simulator/legacy bridge 配置

- [ ] **Step 2: 在 `app/schemas/realtime.py` 中定义 `RealtimeLoopState`**
  - 字段固定为：`enabled`、`source_type`、`symbols`、`is_running`、`is_cycle_running`、`last_cycle_started_at`、`last_cycle_finished_at`、`last_success_at`、`last_error`、`last_processed_window_end_ts`、`last_cycle_stats`
  - 时间字段统一为 `str | None`
  - `symbols` 固定为 `list[str]`
  - 明确字段语义：
    - `enabled` = 只反映 `realtime_loop_enabled`
    - `is_running` = 后台轮询任务是否已启动
    - `is_cycle_running` = 当前是否有 cycle 正在执行
    - `last_processed_window_end_ts` = 仅用于观测的最近成功窗口最大 `end_ts`，不是幂等依据

- [ ] **Step 3: 在 `app/schemas/realtime.py` 中定义 `RealtimeCycleResult`**
  - 字段固定为：`source_type`、`polled_symbols`、`accepted_symbols`、`skipped_symbols`、`ticks`、`windows`、`candidates`、`inserted_events`、`orchestration_runs`、`execution_runs`、`downstream_failed_events`、`cycle_status`、`error`
  - `cycle_status` 只允许：`success | partial_success | no_closed_window | failed`
  - `skipped_symbols` 元素结构固定为最小对象：`symbol`、`reason`
  - 明确 all-skipped 规则：当 `polled_symbols > 0` 且全部 symbol 都因 record 级坏数据 / stale / 无法转 tick 被 skip 时，`cycle_status` 固定为 `partial_success`

- [ ] **Step 4: 在 `app/schemas/realtime.py` 中定义 `RunOnceResponse`**
  - 顶层固定为：`state: RealtimeLoopState`、`cycle_result: RealtimeCycleResult`
  - 不在 API 层临时拼 dict

- [ ] **Step 5: 用 `lsp_diagnostics` 校验 `app/core/config.py` 与 `app/schemas/realtime.py`**

### Task 2: bridge quote provider 与 `/quotes/snapshot` 契约补口

**Files:**
- Modify: `gmtrade_bridge/main.py:1067-1117`
- Create: `app/services/realtime_market_data_service.py`
- Reference: `docs/windows-gm-api-terminal-setup.md`
- Reference: `app/services/data_ingest.py:9-52`

- [ ] **Step 1: 在 `gmtrade_bridge/main.py` 中把 `/quotes/snapshot` 补成 spec 要求的 11 个顶层字段**
  - 顶层必须直接返回：`quote_validation_status`、`quote_warning`、`quote_source`、`symbol`、`ts`、`bid_px_1`、`bid_vol_1`、`ask_px_1`、`ask_vol_1`、`last_px`、`last_vol`
  - 保持请求形式仍为：`GET /quotes/snapshot?symbol=<normalized_symbol>`
  - 不扩展成 batch request
  - 不改 `/orders`、`/session`、账户同步或其它 bridge 语义

- [ ] **Step 2: 在 `app/services/realtime_market_data_service.py` 中定义 provider 异常与内部对象**
  - 定义 `RealtimeProviderConfigError`
  - 定义 `RealtimeProviderPayloadError`
  - 定义 `RealtimeProviderRecordError`
  - 如需要内部对象，定义最小 `RealtimeQuoteSnapshot`，字段与 11 个顶层字段一一对应

- [ ] **Step 3: 实现 realtime 配置校验 helper**
  - 校验 `realtime_source_type == "bridge_quote"`
  - 校验 `realtime_bridge_base_url` / `realtime_bridge_bearer_token` 非空、非空白字符串
  - 校验 `realtime_symbols` 为逗号分隔字符串，split / trim / 去重 / 保序后非空
  - 校验 `realtime_poll_interval_seconds > 0`
  - 校验 `realtime_quote_staleness_seconds > 0`
  - 这些校验失败必须走配置错误，而不是 symbol skip
  - 明确禁止 fallback 到现有 simulator 配置或其它 bridge/token 配置

- [ ] **Step 4: 实现 `fetch_quote_snapshot(symbol)`**
  - 按唯一 contract 请求：`GET /quotes/snapshot?symbol=<normalized_symbol>`
  - Bearer token 从 `realtime_bridge_bearer_token` 取
  - 若 HTTP 非 2xx、响应不是 JSON object、或缺少任一顶层字段，抛 `RealtimeProviderPayloadError`
  - 不从 `quote_context` 反推字段，不做 best-effort 映射
  - `ts` 的唯一来源必须先锁死为：**bridge 侧 quote observation timestamp 的毫秒值**，由 bridge 顶层 `ts` 直接提供；provider 不允许在客户端重新用接收时间、缓存时间或本地当前时间重建 `ts`

- [ ] **Step 5: 实现 `to_normalized_tick(snapshot)`**
  - 只在字段已存在前提下，校验值是否合法
  - `ts`、`bid_px_1`、`bid_vol_1`、`ask_px_1`、`ask_vol_1`、`last_px`、`last_vol` 任一值为空、非正数、无法解析时，抛 `RealtimeProviderRecordError`
  - 输出 `NormalizedTick`
  - 不伪造任何 volume 或 price 字段
  - 字段缺失不在这里降级为 symbol skip；缺字段应在 `fetch_quote_snapshot(symbol)` 阶段按 payload/envelope 错误处理

- [ ] **Step 6: 实现 freshness 校验**
  - quote 时间戳与当前时间相比超过 `realtime_quote_staleness_seconds` 时，抛 `RealtimeProviderRecordError`
  - 该错误属于 symbol 级 skip，不属于 cycle 级 fail

- [ ] **Step 7: 用 `lsp_diagnostics` 校验 `gmtrade_bridge/main.py` 与 `app/services/realtime_market_data_service.py`**

### Task 3: `data_ingest` / `pipeline_runner` 的 realtime 共享后半段

**Files:**
- Modify: `app/services/data_ingest.py:181-253`
- Modify: `app/services/pipeline_runner.py:1-119`
- Reference: `docs/superpowers/specs/2026-03-26-realtime-loop-and-source-switch-design.md:261-351`

- [ ] **Step 1: 在 `data_ingest.py` 中抽出共享 tumbling-window helper**
  - 保留 `ingest_csv_inputs()` 语义不变
  - 抽出可直接消费 `list[NormalizedTick]` 的共享 helper，例如 `build_tumbling_windows_from_ticks(...)`
  - 共享 helper 必须继续复用现有窗口对齐规则：`window_start = floor(ts / 120000) * 120000`
  - 继续沿用现有坏 tick / sparse window 判定，不改变 `NormalizedTick.is_bad_tick()`

- [ ] **Step 2: 在 `data_ingest.py` 中保留“尾部未闭合窗口丢弃”语义，但让 helper 可被 realtime loop 安全复用**
  - 共享 helper 仍按当前 `end_ts > max_ts => continue` 的逻辑只产出闭合窗口
  - 不修改 CSV 入口的 required columns / file parsing / `window_size == 120`

- [ ] **Step 3: 在 `pipeline_runner.py` 中抽出共享入库后半段**
  - 保留 `run_pipeline(inputs, ...)` 现有返回与离线语义
  - 新增一个专门消费 `list[NormalizedWindow]` 的 realtime 入口，例如 `run_realtime_pipeline(...)`
  - 该入口必须复用：`generate_event_candidates()`、`_upsert_event_types()`、`_insert_event_instances()`

- [ ] **Step 4: 让 realtime 入口返回唯一契约**
  - 返回至少：`windows`、`candidates`、`inserted_events`、`inserted_event_ids`
  - 需要修改 `_insert_event_instances()` 使其返回插入的 event ids，而不只是 count
  - 离线 `run_pipeline()` 可以继续保持旧返回 shape，必要时通过共享内部 helper 同时支持 count 与 id

- [ ] **Step 5: 锁定分段事务与 processed window 打点前提**
  - realtime 入口中事件入库必须先提交事务
  - 只有入库事务成功后，调用方才可把窗口标记为 processed
  - 即使某个闭合窗口最终 `candidates = 0` 且 `inserted_event_ids = []`，只要该窗口已完成 detector 与入库阶段，也必须允许调用方把该窗口标记为 processed
  - 只有窗口已成功标记为 processed 后，调用方才可清理该窗口结束时间之前的 tick buffer
  - 若事件入库事务失败，则调用方不得标记 processed，也不得清理该窗口对应的 tick buffer
  - 后续 orchestration / execution 自动推进失败不得回滚已入库事件

- [ ] **Step 6: 用 `lsp_diagnostics` 校验 `app/services/data_ingest.py` 与 `app/services/pipeline_runner.py`**

### Task 4: realtime auto path 的 orchestration / execution paper-only 补口

**Files:**
- Modify: `app/services/orchestration_service.py:261-289`
- Modify: `app/services/execution_orchestrator_service.py:33-138,196-206,608-616`
- Reference: `docs/superpowers/specs/2026-03-26-realtime-loop-and-source-switch-design.md:358-383`

- [ ] **Step 1: 在 execution 层定义 realtime auto path 的唯一 paper-only 入口**
  - 新增一个明确入口，名称要体现 `auto` 或 `paper_only`
  - 该入口必须强制 `route_target = paper`
  - 不允许创建 `route_target = simulator` 或 `route_target = future_live` 的 `ExecutionIntent`

- [ ] **Step 2: 在 execution 层实现最小补口，不改现有普通入口语义**
  - 保留现有 `_route_selector(final_decision)` 与 `run_for_orchestration()` 的旧行为，避免破坏手工/现有链路
  - realtime path 只能走新的 paper-only 自动入口，不得复用会自动选 simulator/future_live 的旧入口

- [ ] **Step 3: 在 orchestration 层实现 realtime-safe 自动推进方式**
  - 保留现有 `run_from_event()` 旧语义，避免破坏既有手工/API 路径
  - 新增一个仅供 realtime 使用的自动推进入口，或给现有方法增加唯一且明确的 `force_route_target = paper` 参数分支
  - 目标是：realtime loop 调用 orchestration 后，不再单独再调 execution service，避免双重触发

- [ ] **Step 4: 锁定 realtime auto path 的计数与幂等行为**
  - 新入口需要让调用方能明确判断：本次是否真正创建了 orchestration run / execution intent
  - 若 run 已存在或 execution 已存在，返回结构必须足够让 `RealtimeLoopService` 正确统计 `orchestration_runs` / `execution_runs` 而不重复累加

- [ ] **Step 5: 用 `lsp_diagnostics` 校验 `app/services/orchestration_service.py` 与 `app/services/execution_orchestrator_service.py`**

### Task 5: `RealtimeLoopService` 内部状态机与幂等主流程

**Files:**
- Create: `app/services/realtime_loop_service.py`
- Reference: `app/schemas/realtime.py`
- Reference: `app/services/realtime_market_data_service.py`
- Reference: `app/services/pipeline_runner.py`

- [ ] **Step 1: 在 `realtime_loop_service.py` 中定义进程内状态对象与线程同步原语**
  - 实现 `RealtimeLoopService`
  - 维护进程内：`tick buffers by symbol`、`processed_window_keys`、`RealtimeLoopState`
  - 保证同一进程最多一个后台 loop、同一时刻最多一个 cycle

- [ ] **Step 2: 实现窗口级 tick buffer 与闭合窗口逻辑**
  - 每轮 append 新 tick 到 `symbol -> tick buffer`
  - 用 spec 公式计算：`window_start_ts`、`window_end_ts`、`max_seen_ts`、`closed_boundary_ts`
  - 对同一 `(symbol, ts)` 用新值覆盖旧值，不重复累计
  - 只让 `window_end_ts <= closed_boundary_ts` 的窗口进入 realtime pipeline
  - 无闭合窗口时返回 `cycle_status = no_closed_window`
  - 只有窗口已成功标记为 processed 后，才允许清理该窗口结束时间之前的 tick
  - 若闭合窗口最终没有 candidate / 没有 inserted event，也必须仍然走 processed 逻辑，避免空窗口反复重跑

- [ ] **Step 3: 实现 `run_once()` 的唯一主流程**
  - 校验 `realtime_loop_enabled`
  - 校验 `is_cycle_running`，冲突时抛可映射 `409` 的异常
  - 逐 symbol 调 provider：
    - payload/envelope 级错误 -> 整轮 failed
    - record/stale/parse 错误 -> skip symbol
  - 调共享窗口 helper
  - 调 realtime pipeline 入口，拿到 `inserted_event_ids`
  - 仅在入库事务成功后打点 `processed_window_keys`
  - 再按 `realtime_auto_orchestration_enabled` 决定是否推进下游
  - 当 `realtime_auto_orchestration_enabled = false` 时，必须明确停在事件入库：`orchestration_runs = 0`、`execution_runs = 0`、`downstream_failed_events = 0`

- [ ] **Step 4: 实现 `run_once()` 的状态统计与 `cycle_status` 判定**
  - 正确填充：`polled_symbols`、`accepted_symbols`、`skipped_symbols`、`ticks`、`windows`、`candidates`、`inserted_events`、`orchestration_runs`、`execution_runs`、`downstream_failed_events`
  - 严格按 spec 判定：`failed`、`no_closed_window`、`success`、`partial_success`
  - `all-skipped` 必须是 `partial_success`

- [ ] **Step 5: 实现 `start()` / `stop()` / `get_state()`**
  - `start()`：若已运行直接返回当前 state；否则创建后台轮询任务
  - `stop()`：只请求停止，不强杀当前 cycle
  - `get_state()`：返回 `RealtimeLoopState`
  - 当 `realtime_loop_enabled = false` 时：
    - `get_state()` 允许返回 `enabled = false`
    - `start()` / `run_once()` 必须走 `503`
    - `stop()` 允许返回当前 state

 - [ ] **Step 6: 用 `lsp_diagnostics` 校验 `app/services/realtime_loop_service.py`**

### Task 6: realtime API 与路由接入

**Files:**
- Create: `app/api/realtime.py`
- Modify: `app/api/router.py:1-24`
- Reference: `app/schemas/realtime.py`
- Reference: `app/services/realtime_loop_service.py`

- [ ] **Step 1: 在 `app/api/realtime.py` 中实现四个接口与错误映射**
  - `GET /api/realtime/state` -> `RealtimeLoopState`
  - `POST /api/realtime/start` -> `RealtimeLoopState`
  - `POST /api/realtime/stop` -> `RealtimeLoopState`
  - `POST /api/realtime/run-once` -> `RunOnceResponse`
  - 明确映射：
    - 配置关闭/bridge 配置缺失 -> `503`
    - 正在执行 cycle 冲突 -> `409`
    - 非法配置值 / 解析错误 -> `422`

- [ ] **Step 2: 在 `app/api/router.py` 中追加挂载 `realtime_router`**
  - 只追加，不改变现有已有 router 的行为与顺序语义

- [ ] **Step 3: 用 `lsp_diagnostics` 校验 `app/api/realtime.py`、`app/api/router.py`**

## 5. 实施完成判断

- 所有新增/修改文件的 `lsp_diagnostics` 均无阻塞问题。
- `gmtrade_bridge/main.py` 的 `/quotes/snapshot` 已满足 11 个顶层字段契约。
- realtime path 已能从 bridge snapshot 生成 `NormalizedTick / NormalizedWindow`。
- realtime pipeline 已能返回 `inserted_event_ids`。
- `run-once` 已能输出稳定的 `{ state, cycle_result }`，且 `cycle_status`、`downstream_failed_events`、`orchestration_runs`、`execution_runs` 口径符合 spec。
- realtime auto path 已被锁死为 paper-only，不会生成 simulator/future_live 自动 intent，不会调用 `SimulatorIntegrationService.submit_event(...)`。
- CSV 离线入口保持可用。

## 6. 实施后记录要求

实现完成后，向用户汇总本轮自主决策，至少包括：

- `/quotes/snapshot` 最终补口的 11 个顶层字段与 `ts` 来源
- realtime provider 对 payload/envelope 错误 vs record 级坏数据的最终落点
- `build_tumbling_windows_from_ticks(...)` 或等价共享 helper 的闭合窗口复用方式
- realtime pipeline `inserted_event_ids` 的返回与分段事务位置
- realtime auto path 的 paper-only 接口落在哪个服务、采用何种最小补口方式
- `cycle_status` 与 `downstream_failed_events` 的最终实现口径
