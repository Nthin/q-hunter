# 实时自动闭环与实时数据切换设计

- 日期：2026-03-26
- 状态：设计定稿候选（待 spec review 与用户复核）
- 范围：在现有 CSV 批处理、事件识别、编排、纸面交易、dashboard、simulator 体系之上，补齐“最小可用实时闭环”：支持实时数据源切换接入，并在识别事件后自动推进到 orchestration / paper / eval；但 simulator 提交仍保持显式触发，不做全自动下单。

## 1. 背景与目标

### 1.1 当前链路现状

当前仓库里已经存在多段可串接的能力，但还不是单一自动流水线：

```text
CSV 输入
  -> data_ingest.NormalizedTick / NormalizedWindow
  -> feature_pipeline.generate_event_candidates()
  -> pipeline_runner._insert_event_instances()

EventInstance
  -> OrchestrationService.run_from_event()
  -> ExecutionOrchestratorService.run_for_orchestration()
  -> paper / dashboard / execution bundle 可见

SimulatorIntegrationService
  -> configure / test / sync / submit（显式触发）

gmtrade_bridge
  -> terminal health / quote snapshot / order bridge
```

当前明确存在的事实：

- `app/services/data_ingest.py` 仍是纯 CSV 摄取入口。
- `app/services/pipeline_runner.py` 只负责 CSV -> 事件候选 -> `EventInstance` 入库。
- `app/services/orchestration_service.py` 与 `app/services/execution_orchestrator_service.py` 可以按事件推进到运行时编排与 paper/execution 结果，但没有后台常驻 loop 自动串起前后段。
- `gmtrade_bridge/main.py` 已具备 `gm.api` / terminal quote / `/terminal/health` / `/quotes/snapshot` / 价格合法性校验骨架。
- `docs/windows-gm-api-terminal-setup.md` 说明了 Windows 终端服务的准备方式，但这仍属于 bridge Phase 2 的前置条件，不等于已经接入当前事件识别主链。

### 1.2 本次目标

- 新增一条**最小可用实时闭环**：
  - 实时数据源可接入现有事件识别主链；
  - 识别事件后自动推进到 orchestration / execution paper / dashboard 可见结果；
  - 保持 simulator 提交为显式触发，不做全自动下单。
- 保留现有 CSV 批处理链，不推翻既有离线入口。
- 不改变现有 `feature_pipeline` / `signal_service` / `strategy_service` 的业务规则语义。
- 不修改数据库表结构。

### 1.3 非目标

- 不做全自动 simulator submit。
- 不在首期实现 websocket / streaming consumer / 分布式多实例 loop。
- 不新增新的事件规则或调整现有事件阈值。
- 不把 `gmtrade_bridge` 改造成统一的复杂行情总线。
- 不引入新的持久化表或任务队列。

## 2. 关键事实与设计约束

### 2.1 当前事件识别主链绑定 `NormalizedTick / NormalizedWindow`

`app/services/data_ingest.py` 当前固定输入字段：

- `ts`
- `symbol`
- `bid_px_1`
- `bid_vol_1`
- `ask_px_1`
- `ask_vol_1`
- `last_px`
- `last_vol`

且 `feature_pipeline.generate_event_candidates()` 当前复用的是这套 120 秒窗口语义。

因此首期实时接入的最小风险方案不是重写 detector，而是：

- 保持 `NormalizedTick / NormalizedWindow` 为统一中间层；
- 让实时 quote 也先转换到同一中间层后，再复用既有事件识别链。

### 2.2 bridge 侧已有实时 quote 能力，但还没接入主链

`gmtrade_bridge/main.py` 已明确具备：

- `BridgeRuntimeConfig.terminal_enabled / serv_addr / strategy_id`
- `_import_gmquote()`：尝试 `gm.api` / `gm`
- `/terminal/health`
- `/quotes/snapshot`
- quote cache / timeout / validation 开关

但当前仓库内没有看到：

- bridge/gm.api -> `NormalizedTick`
- source switch / provider switch
- 实时 quote -> `pipeline_runner` 的适配层

并且当前 `gmtrade_bridge/main.py` 的 `/quotes/snapshot` 现状只稳定暴露：

- `symbol`
- `quote_validation_status`
- `quote_warning`
- `quote_source`
- `quote_context.last_price`
- `quote_context.best_bid_price`
- `quote_context.best_ask_price`
- `quote_context.upper_limit_price`
- `quote_context.lower_limit_price`
- `quote_context.quote_ts`

这套结构**不足以直接满足**当前事件识别主链要求的 `NormalizedTick` 契约，因为还缺：

- `bid_vol_1`
- `ask_vol_1`
- `last_vol`
- 可直接作为窗口键的毫秒级 `ts`

因此首期必须把 bridge 视为**允许且预期存在最小补口**的组件，而不是“默认完全不改”。

### 2.3 自动闭环当前是分段触发，不是单一 orchestrator

当前最接近自动闭环的主控落点是：

- `app/services/pipeline_runner.py`
- `app/services/orchestration_service.py`
- `app/services/execution_orchestrator_service.py`
- `app/services/paper_trading_service.py`

但它们当前仍依赖：

- `run_ingest.py` / CSV 手工导入
- API 按钮触发
- simulator `configure/test/sync/submit`
- manual review `approve/reject/comment/cancel`

因此首期不应试图把所有段一次性做成全自动下单闭环，而应补齐“输入切换 + 自动推进到 paper/eval”为止。

### 2.4 必须保护现有批处理链与 simulator 手工提交流程

现有主链已经可工作，且 simulator 外部依赖风险较高。因此本次改造必须遵守：

- 默认关闭 realtime loop。
- 现有 CSV 批处理链保持不变。
- 自动闭环不得直接调用 `SimulatorIntegrationService.submit_event(...)`。
- 任何实时链错误都不能拖垮主服务，也不能影响已有 simulator 手工接口。

## 3. 总体决策

本次设计采用方案：**新增独立 realtime loop + realtime market data provider，在不推翻现有 detector / orchestration / execution 规则的前提下，补齐实时输入切换与自动推进链。**

```text
bridge quote / csv
  -> realtime_market_data_service / data_ingest
  -> NormalizedTick / NormalizedWindow
  -> pipeline_runner 共享事件入库后半段
  -> EventInstance
  -> OrchestrationService.run_from_event()
  -> ExecutionOrchestratorService.run_for_orchestration()
  -> paper / dashboard / execution bundle 可见

simulator submit
  -> 仍保留显式触发
```

核心设计原则：

1. **输入统一**：实时数据先转成 `NormalizedTick / NormalizedWindow`，下游 detector 不感知数据源差异。
2. **主控独立**：自动轮询与自动推进逻辑放入独立 `RealtimeLoopService`，不把常驻循环硬塞进现有 orchestrator/service。
3. **首期轮询**：实时模式采用轻量轮询，不做 websocket / 流式消费者。
4. **终点收敛**：自动闭环只到 orchestration / paper / eval，禁止自动 simulator submit。
5. **默认关闭**：所有 realtime 能力必须显式启用，服务启动默认不自动跑。

## 4. 模块边界与职责拆分

### 4.1 `realtime_market_data_service`

新增文件：`app/services/realtime_market_data_service.py`

职责：

- 从 `gmtrade_bridge` 拉实时快照。
- 把 bridge quote 规范化成 `NormalizedTick`。
- 校验 quote freshness 与必需字段完整性。
- 提供“单次拉取一批 symbol 实时 tick”的能力。

### 4.1.1 bridge quote 首期最小响应契约（必须补齐）

`bridge_quote` 作为首期唯一 realtime source，必须直接提供下列**扁平字段**：

- `quote_validation_status: str`
- `quote_warning: str | null`
- `quote_source: str`
- `symbol: str`
- `ts: int`（毫秒级时间戳）
- `bid_px_1: float`
- `bid_vol_1: float`
- `ask_px_1: float`
- `ask_vol_1: float`
- `last_px: float`
- `last_vol: float`

`/quotes/snapshot` 的首期 response envelope 必须固定为**单 symbol、单对象** JSON：

```text
{
  quote_validation_status,
  quote_warning,
  quote_source,
  symbol,
  ts,
  bid_px_1,
  bid_vol_1,
  ask_px_1,
  ask_vol_1,
  last_px,
  last_vol
}
```

请求侧 contract 也必须唯一锁定为：

- 首期 `RealtimeMarketDataService` 采用 **一 symbol 一次调用** 的 pull 模式；
- 请求形式固定为：`GET /quotes/snapshot?symbol=<normalized_symbol>`；
- 首期 **不支持 batch snapshot request**；
- `symbols` 列表由 `RealtimeLoopService` 在应用内逐个轮询，不允许把 batch 语义留给 bridge 或 provider 自由发挥。

唯一规则：

- `RealtimeMarketDataService` **只接受**这套扁平字段，不从 `quote_context` 猜测映射，不伪造 volume，不做 best-effort 填补。
- 若 HTTP 非 2xx、响应不是 JSON object、或缺少上述任一顶层字段，则视为 **payload / envelope 级违约**：本轮 cycle 直接失败。
- 若 response envelope 完整，但某个 symbol 的业务值不满足要求（例如 `ts` 过旧、价格/数量为空、非正数、无法转成 `NormalizedTick`），则视为 **record / symbol 级坏数据**：只跳过该 symbol，不让整轮 cycle fail。
- 若 bridge 侧拿不到上述字段，则 `bridge_quote` 源在首期视为**不满足 MVP 前置条件**；这是 payload / envelope 级问题，不允许静默退化成“全部 symbol 都 skip”。

### 4.1.2 bridge 补口边界

首期允许对 `gmtrade_bridge/main.py` 做**最小必要补口**，且补口边界必须锁定为：

- 仅补 `/quotes/snapshot` 的响应契约，使其满足上面的 11 个顶层字段；
- 不把 bridge 扩展成复杂行情总线；
- 不修改现有下单、账户同步、session 管理语义；
- 不引入新的 bridge 常驻消费或推送机制。

非职责：

- 不负责事件识别。
- 不负责 orchestration / execution / simulator。
- 不负责持久化。

### 4.2 `data_ingest` 的窗口构造 helper 复用

修改文件：`app/services/data_ingest.py`

职责调整：

- 保留 `ingest_csv_inputs()` 的现有语义。
- 抽出可复用的 tick -> tumbling window 构造 helper，让 CSV 与 realtime provider 共用 120 秒窗口规则。

禁止事项：

- 不改变 CSV 列契约。
- 不改变 `window_size == 120` 的现有硬约束。

### 4.3 `pipeline_runner` 的共享入库后半段

修改文件：`app/services/pipeline_runner.py`

职责调整：

- 保留现有 `run_pipeline(inputs, ...)` 离线入口。
- 新增 realtime 入口或共享后半段入口，用于直接消费 `list[NormalizedWindow]`：
  - `generate_event_candidates(windows)`
  - `_upsert_event_types(session)`
  - `_insert_event_instances(session, candidates, sector_mapping)`

设计要求：

- 不复制事件入库逻辑。
- CSV 与 realtime 共用同一候选生成和入库后半段。

### 4.3.1 realtime 入口返回契约（必须唯一）

新增的 realtime 入口必须返回至少以下字段：

- `windows: int`
- `candidates: int`
- `inserted_events: int`
- `inserted_event_ids: list[int]`

唯一规则：

- realtime 自动推进 **只允许**遍历 `inserted_event_ids`，不得按候选列表、symbol、时间范围或“最新事件”去二次猜测。
- 事件插入与后续 orchestration / execution 自动推进必须是**分段事务**：
  - 事件入库先提交；
  - 后续自动推进失败不得回滚已入库事件；
  - cycle result 需要显式记录“已入库但后续推进失败”的数量。

`processed_window_keys[(symbol,start_ts,end_ts)]` 的唯一打点规则如下：

1. 只有当“本批闭合窗口对应的事件入库事务”成功提交后，才允许把这些窗口标记为 processed。
2. 该规则对“有候选事件的窗口”和“零候选事件的窗口”都成立：
   - 只要该闭合窗口已经完成 detector 与事件入库阶段（即使 `inserted_event_ids` 为空），也应标记为 processed，避免下轮重复处理同一空窗口。
3. orchestration / execution 的自动推进失败**不得撤销**已打点的 processed window。
4. 这意味着首期 realtime path 不承诺“下游失败后自动重试同一窗口”；首期唯一保证的是“不重复插入同一窗口的事件”。
5. 若事件入库事务本身失败，则这些窗口不得打点为 processed，也不得清理其 tick buffer。

### 4.4 `realtime_loop_service`

新增文件：`app/services/realtime_loop_service.py`

职责：

- 管理 realtime loop 的 `start / stop / run_once / state`。
- 串行执行单轮 cycle：
  1. 拉实时 quote
  2. 转 `NormalizedTick`
  3. 构造 `NormalizedWindow`
  4. 生成事件并入库
  5. 对新事件自动推进 orchestration
  6. 对 orchestration run 自动推进 execution/paper
- 维护 in-memory 状态：最后成功时间、最后失败原因、本轮统计。

### 4.4.1 跨轮 tick buffer 与闭合窗口规则（必须唯一）

首期 realtime loop **必须**维护进程内的 `symbol -> tick buffer`，而不是按“单轮 snapshot 直接建窗口”实现。

唯一规则：

1. 每轮先把本轮新 tick append 到对应 symbol 的内存 buffer。
2. 120 秒窗口对齐锚点固定为 Unix epoch 毫秒：

```text
window_start_ts = floor(ts / 120000) * 120000
window_end_ts = window_start_ts + 120000
```

3. 对单个 symbol，在每轮 append 完新 tick 后，取当前 buffer 中最大的 `ts` 作为：

```text
max_seen_ts
```

并计算当前轮唯一合法的闭合边界：

```text
closed_boundary_ts = floor(max_seen_ts / 120000) * 120000
```

4. 只有满足 `window_end_ts <= closed_boundary_ts` 的窗口，才允许视为**闭合窗口**并进入 detector。
5. 当前轮没有闭合窗口时，`run-once` 可以返回 `windows = 0`，且 `cycle_status = "no_closed_window"`；这不算失败。
6. 对同一 symbol 的重复 snapshot：
   - 若 `(symbol, ts)` 已存在于 buffer，则用本轮新值覆盖旧值；
   - 不允许把同一 `(symbol, ts)` 作为两个 tick 重复累计。
7. 某窗口被成功标记为 processed 后，才允许清理该窗口结束时间之前的 tick。
8. 不允许把“当前轮只有一个快照 / 未满 120 秒”的情况误判成实时链失败。

非职责：

- 不自动调用 simulator submit。
- 不把 loop 状态持久化入 DB。

### 4.5 `orchestration_service` 与 `execution_orchestrator_service`

修改文件：

- `app/services/orchestration_service.py`
- `app/services/execution_orchestrator_service.py`

职责要求：

- `RealtimeLoopService` 只复用它们既有的“按事件 / 按 orchestration run 推进”的显式入口。
- 如需最小补口，只允许补：
  - 自动调用场景下的幂等保护
  - 更明确的“自动推进入口”
- 不改现有策略、guard、income、decision 业务规则。

### 4.5.1 realtime 自动 execution 必须强制 paper-only

当前 `OrchestrationService.run_from_event()` 在 `run_status=decided` 且无 manual review 时，会自动调用 `ExecutionOrchestratorService.maybe_run_for_orchestration()`；而后者默认允许把 `FinalDecision.route_candidate` 解析到 `paper / simulator / future_live`。

这不符合本次 realtime spec 的最小边界，因此首期必须补成唯一规则：

- realtime auto path 的 execution **必须强制 `route_target = paper`**；
- `final_decision.route_candidate` 在 realtime auto path 中只允许作为观测字段保留，不得驱动 `simulator` 或 `future_live` 路由；
- realtime auto path **不得创建** `route_target = simulator` 或 `route_target = future_live` 的 `ExecutionIntent`；
- `RealtimeLoopService` 在调用 `OrchestrationService` 后，**不得再单独直调** `ExecutionOrchestratorService.run_for_orchestration()`，避免双重触发；
- 如需最小补口，只允许新增一个明确的 `auto/paper-only` 推进入口，或给现有自动推进入口增加 `force_route_target = paper` 的唯一参数规则。

### 4.6 `realtime API`

新增文件：`app/api/realtime.py`

暴露接口：

- `GET /api/realtime/state`
- `POST /api/realtime/start`
- `POST /api/realtime/stop`
- `POST /api/realtime/run-once`

修改文件：`app/api/router.py`

- 追加挂载 `realtime_router`
- 不改变现有路由行为和顺序语义

## 5. 核心数据对象

### 5.1 `RealtimeLoopState`

首期建议作为 service 内部对象，不落 DB。字段建议：

- `enabled: bool`
- `source_type: str`
- `symbols: list[str]`
- `is_running: bool`
- `is_cycle_running: bool`
- `last_cycle_started_at: str | None`
- `last_cycle_finished_at: str | None`
- `last_success_at: str | None`
- `last_error: str | None`
- `last_processed_window_end_ts: int | None`
- `last_cycle_stats: dict[str, int | str | list[str] | None]`

字段语义必须锁定为：

- `enabled` = 配置特性开关，只反映 `realtime_loop_enabled`
- `is_running` = 后台轮询任务是否已启动
- `is_cycle_running` = 当前是否有 cycle 正在执行
- `last_processed_window_end_ts` = 当前进程最近一次**成功处理的窗口集合中的最大 `end_ts`**，仅用于观测，不是幂等判定依据

### 5.2 `RealtimeCycleResult`

首期作为 service 内部对象或 API 响应拼装对象，字段建议：

- `source_type: str`
- `polled_symbols: list[str]`
- `accepted_symbols: list[str]`
- `skipped_symbols: list[dict[str, str]]`
- `ticks: int`
- `windows: int`
- `candidates: int`
- `inserted_events: int`
- `orchestration_runs: int`
- `execution_runs: int`
- `downstream_failed_events: int`
- `cycle_status: str`
- `error: str | None`

`cycle_status` 首期唯一枚举固定为：

- `success`
- `partial_success`
- `no_closed_window`
- `failed`

判定矩阵唯一规则：

- `failed`：出现配置错误、payload/envelope 级 bridge 错误、或本轮在事件入库前就被中止。
- `no_closed_window`：本轮 cycle 成功执行，但所有已接受 symbol 都未形成闭合窗口。
- `success`：本轮存在闭合窗口，且没有 symbol 被跳过、没有 downstream 失败、没有 cycle 级错误。
- `partial_success`：除上述三种外的所有“本轮有有效推进但并不完整”的情况，包括但不限于：
  - 有 symbol 被 skip；
  - 有事件已入库但 downstream 自动推进部分失败；
  - 有闭合窗口，但并非所有已轮询 symbol 都成功进入后续链路。

补充唯一规则：

- 若 `polled_symbols > 0` 且全部 symbol 都因为 record 级坏数据 / stale / 无法转 tick 而被 skip，则 `cycle_status = "partial_success"`；
- 该场景不得记为 `failed`，也不得记为 `no_closed_window`。

计数字段唯一规则：

- `orchestration_runs` = 本轮对 `inserted_event_ids` 中实际成功调用并返回非空 detail 的 orchestration 次数；
- `execution_runs` = 本轮在 realtime auto path 下实际成功触发的 paper-only execution 次数；
- `downstream_failed_events` = 已入库但后续 orchestration 或 execution 自动推进失败的 event 数量。

### 5.3 统一窗口幂等键

首期不改 DB schema，因此窗口级幂等键只作为 service 内部判定依据：

```text
(symbol, start_ts, end_ts)
```

幂等原则：

- 同一个 symbol 的同一个 120 秒窗口，只允许在 realtime loop 中处理一次。
- 同一轮或重复轮询命中同一窗口时，必须跳过，不允许重复插入新事件。

幂等作用域唯一规则：

- 首期幂等仅保证**单进程生命周期内**；
- 进程重启后不承诺跨重启去重；
- `processed_window_keys[(symbol,start_ts,end_ts)]` 仅存在于进程内内存状态，不落 DB。

## 6. 运行模式与配置

### 6.1 新增配置项

修改文件：`app/core/config.py`

新增：

- `realtime_loop_enabled: bool = False`
- `realtime_source_type: str = "bridge_quote"`
- `realtime_symbols: str | None = None`
- `realtime_bridge_base_url: str | None = None`
- `realtime_bridge_bearer_token: str | None = None`
- `realtime_poll_interval_seconds: int = 5`
- `realtime_quote_staleness_seconds: int = 8`
- `realtime_auto_orchestration_enabled: bool = True`
- `realtime_autostart_on_boot: bool = False`

配置契约唯一规则：

- `realtime_source_type` 首期唯一合法值是 `"bridge_quote"`，其他值均校验失败；
- `realtime_symbols` 为逗号分隔字符串，启动时按 `,` split、trim、去重、保序；解析后为空列表则失败；
- 当 `realtime_source_type == "bridge_quote"` 时，`realtime_bridge_base_url` 与 `realtime_bridge_bearer_token` 必须同时存在，否则 `start/run-once` 直接失败；
- `realtime_bridge_base_url` 与 `realtime_bridge_bearer_token` 若为 `""` 或仅空白字符串，也视为缺失；
- 首期不从现有 simulator 配置复用 bridge URL 或 token，不做隐式猜测。

### 6.2 首期不开放为配置的项

以下内容首期固定写死，不做运行时配置：

- `window_size = 120`
- 自动 simulator submit 始终关闭
- 不支持多个 realtime provider 动态切换策略
- 不支持自定义 detector 阈值

### 6.3 运行模式

首期仅支持：

1. **离线批处理模式**
   - 继续沿用 CSV -> `run_pipeline()`

2. **实时轮询模式**
   - bridge quote -> `RealtimeLoopService`
   - 定时间隔轮询，不做 streaming consumer

### 6.4 启动策略

首期默认：

- 服务启动后不自动开启 realtime loop
- 通过 API 显式调用：
  - `POST /api/realtime/start`
  - `POST /api/realtime/stop`
  - `POST /api/realtime/run-once`

若 `realtime_autostart_on_boot = true`，可作为后续阶段扩展点，但首期不要求实现自动启动。

feature flag 唯一规则：

- 当 `realtime_loop_enabled = false` 时：
  - `GET /api/realtime/state` 仍可调用，并返回 `enabled = false`；
  - `POST /api/realtime/start` 与 `POST /api/realtime/run-once` 必须直接返回 `503`；
  - `POST /api/realtime/stop` 允许返回当前 state，不报错。

## 7. API 控制面

### 7.1 `GET /api/realtime/state`

返回 `RealtimeLoopState`，其中至少包含：

- `enabled`
- `source_type`
- `symbols`
- `is_running`
- `is_cycle_running`
- `last_cycle_started_at`
- `last_cycle_finished_at`
- `last_success_at`
- `last_error`
- `last_processed_window_end_ts`
- `last_cycle_stats`

### 7.2 `POST /api/realtime/start`

语义：

- 启动内存中的 realtime loop
- 如果已经在运行，则直接返回当前状态，不重复启动第二个 loop

返回：更新后的 `RealtimeLoopState`

### 7.3 `POST /api/realtime/stop`

语义：

- 请求停止 loop
- 不强杀当前执行中的 cycle
- 允许当前 cycle 收尾后安全停止

返回：更新后的 `RealtimeLoopState`

### 7.4 `POST /api/realtime/run-once`

语义：

- 只执行一轮 realtime cycle：
  - 拉实时 quote
  - 转 tick/window
  - 生成事件
  - 自动推进 orchestration / paper / eval
- 不进入持续轮询

首期 `run-once` 是最重要的联调入口。

唯一规则：

- 当 `is_cycle_running = true` 时，`run-once` 直接返回 `409`，不排队、不并发执行；
- `run-once` 返回结构固定为：

```text
{
  state: RealtimeLoopState,
  cycle_result: RealtimeCycleResult
}
```

## 8. 数据流与控制流

### 8.1 CSV 批处理链保持不变

```text
CSV
  -> data_ingest.ingest_csv_inputs()
  -> pipeline_runner.run_pipeline()
  -> EventInstance
```

### 8.2 实时轮询链新增

```text
bridge /quotes/snapshot
  -> RealtimeMarketDataService.fetch_ticks()
  -> RealtimeMarketDataService.to_normalized_ticks()
  -> data_ingest.build_tumbling_windows_from_ticks(...)
  -> pipeline_runner.run_realtime_pipeline(...) / 共享后半段
  -> EventInstance
  -> OrchestrationService.run_from_event(event_id)
  -> auto/paper-only execution trigger
  -> paper / dashboard / execution bundle 可见
```

### 8.3 自动闭环终点

首期自动闭环**必须**停在：

```text
... -> paper / dashboard / execution bundle
```

首期**禁止**自动调用：

```text
SimulatorIntegrationService.submit_event(...)
```

## 9. 幂等与安全边界

### 9.1 单实例 loop 约束

首期要求：

- 同一进程内最多一个 realtime loop。
- 同一时刻最多一个 cycle 在跑。
- `start` 重复调用不能生成第二个后台 loop。
- 若上一轮 cycle 尚未结束，下一次调度必须跳过，不允许并发执行。

### 9.2 窗口级幂等

首期以窗口键实现幂等：

```text
(symbol, start_ts, end_ts)
```

要求：

- 同一窗口不得被 realtime loop 重复处理。
- 同一窗口重复轮询时必须跳过，不允许重复插入事件。

### 9.3 单 symbol 跳过，不拖垮整轮 cycle

本节只适用于：**4.1.1 已成立，即 `/quotes/snapshot` 的 response envelope 完整、顶层字段齐全** 之后的 record 级坏数据处理。

唯一规则：

- **字段缺失不属于本节。** 若缺少任一必需顶层字段，统一按 `4.1.1` 处理为 payload / envelope 级违约，并使本轮 cycle `failed`。
- 只有在字段**已经存在**的前提下，若这些字段的值为空 / 非正数 / 过旧 / 无法转成 `NormalizedTick`，才属于本节的 symbol 级 skip。

若某个 symbol 当前快照中以下关键字段的值不合法，则该 symbol 本轮必须跳过：

- `ts`
- `bid_px_1`
- `bid_vol_1`
- `ask_px_1`
- `ask_vol_1`
- `last_px`
- `last_vol`

不得为了复用现有 detector 而伪造字段值。

### 9.4 陈旧行情保护

若 quote 时间戳距离当前时间超过 `realtime_quote_staleness_seconds`：

- 该 symbol 本轮跳过
- 记录 skip reason
- 不让整个 cycle fail

### 9.5 自动推进边界

自动推进只做：

- 事件入库
- orchestration
- execution paper-only / bundle 可见

不做：

- simulator submit
- 自动 approve manual review
- 自动修改 simulator 配置
- `route_target=simulator/future_live` 的自动 `ExecutionIntent`

## 10. 错误处理

### 10.1 配置错误

例如：

- `realtime_loop_enabled=true` 但 `realtime_symbols` 未配
- `realtime_source_type=bridge_quote` 但 bridge URL 未配
- `realtime_source_type=bridge_quote` 但 bridge bearer token 未配
- poll interval 非法

处理：

- `start` / `run-once` 直接失败
- 返回明确错误
- 主服务不崩

### 10.2 数据源错误

例如：

- bridge 不可达
- `/quotes/snapshot` 超时
- bridge 500
- 返回结构非法
- bridge 返回字段不满足 realtime quote 最小契约

处理：

- 本轮 cycle 标记失败
- 更新 `last_error`
- 下一轮允许继续重试
- 不影响已有 CSV 链和其它 API

### 10.3 单 symbol 数据质量错误

例如：

- 数值非正数
- quote 过旧
- 无法转 `NormalizedTick`

处理：

- 跳过该 symbol
- 记录 `skipped_symbols`
- 其它 symbol 继续执行

### 10.4 下游推进错误

例如：

- 事件入库成功，但 orchestration 失败
- orchestration 成功，但 execution/paper 推进失败

处理：

- 记录到本轮 cycle result
- 不回滚整轮采集
- 其它事件与其它 symbol 继续推进

### 10.5 `realtime_auto_orchestration_enabled=false` 的行为

唯一规则：

- 当 `realtime_auto_orchestration_enabled = false` 时，cycle 只执行：
  - 拉 quote
  - 规范化 tick
  - 构造闭合窗口
  - 生成并入库事件
- 不调用 orchestration
- 不调用 execution
- `RealtimeCycleResult` 中必须显式返回：
  - `orchestration_runs = 0`
  - `execution_runs = 0`
  - `downstream_failed_events = 0`

## 11. 最小文件改动清单

### 11.1 必改文件

- `app/core/config.py`
- `app/services/data_ingest.py`
- `app/services/pipeline_runner.py`
- `app/services/orchestration_service.py`
- `app/services/execution_orchestrator_service.py`
- `app/api/router.py`

### 11.2 新增文件

- `app/services/realtime_market_data_service.py`
- `app/services/realtime_loop_service.py`
- `app/api/realtime.py`

### 11.3 明确不改的文件

- `app/services/feature_pipeline.py`
- `app/services/signal_service.py`
- `app/services/strategy_service.py`
- `app/services/simulator_integration_service.py`
- `app/db/models.py`

`gmtrade_bridge/main.py` 不作为业务主链重构目标；但首期**允许且预期**仅对 `/quotes/snapshot` 做满足最小 quote 契约的必要补口。

## 12. 验收边界

### 12.1 本次交付完成的标准

当以下条件同时满足时，认为首期“最小可用实时闭环”完成：

1. 可以通过配置选择开启 realtime loop。
2. 可以通过 `run-once` 成功拉 bridge quote 并转换成 `NormalizedTick / NormalizedWindow`。
3. realtime 入口能复用现有 detector 产出 `EventInstance`。
4. 新事件识别后可自动推进到 orchestration / execution paper / dashboard 可见结果。
5. `GET /api/realtime/state` 能看到运行状态、最后错误和最近一次 cycle 统计。
6. CSV 批处理入口保持可用，不被实时模式破坏。
7. simulator submit 仍然只能通过现有显式接口触发，不会被 realtime loop 自动调用。

### 12.2 本次明确不承诺的能力

- 不承诺全自动 simulator submit。
- 不承诺多进程/多实例协调。
- 不承诺 bridge 断线自动恢复得像消息队列一样完备。
- 不承诺前端首期就有完整 realtime 页面；首期可先以 API 控制面为主。

## 13. 风险与规避

### 13.1 quote 结构与现有 detector 字段不完全对齐

风险：bridge quote 未必天然等价于 CSV 里的 L1 字段。

规避：

- 仅在字段齐备时转换为 `NormalizedTick`
- 缺少任一必需顶层字段时，按 `4.1.1` 视为 payload / envelope 级违约，并使本轮 cycle `failed`
- 不伪造 `bid/ask/last` 语义

### 13.2 重复轮询导致事件重复插入

风险：同一窗口被重复处理。

规避：

- 以 `(symbol, start_ts, end_ts)` 做窗口级幂等
- realtime loop 内必须维护最近已处理窗口键

### 13.3 realtime loop 拖慢主服务

风险：后台轮询影响正常 API。

规避：

- 默认关闭
- 单实例、单 cycle 串行执行
- API 显式启动
- symbol 级错误跳过，cycle 级失败不 crash 主服务

### 13.4 误触发 simulator submit

风险：自动闭环越界成自动下单。

规避：

- spec 明确禁止 realtime loop 调用 `SimulatorIntegrationService.submit_event(...)`
- 首期 execution 只推进到 paper/bundle/dashboard

## 14. 阻塞点决策记录

### 14.1 为什么不一步做全自动 simulator submit

决策：首期不做自动 simulator submit。

原因：

- bridge / gm.api 外部依赖风险高
- 当前系统还未形成统一自动流水线
- 先补“实时输入切换 + 自动推进到 paper/eval”更稳、更符合最小范围原则

### 14.2 为什么不重写 detector

决策：复用现有 `NormalizedTick / NormalizedWindow` 与 detector 主链。

原因：

- 当前主链已稳定
- 本次核心缺口在输入切换与自动推进，不在事件规则本身

### 14.3 为什么首期做轮询，不做流式订阅

决策：首期 realtime 采用 polling loop。

原因：

- 改动更小
- 更容易联调与停机控制
- 不引入复杂并发与流式状态管理

### 14.4 为什么通过 API 显式控制 start/stop/run-once

决策：首期默认不随服务启动自动跑。

原因：

- 便于联调
- 便于观察每轮结果
- 降低 bridge 不稳定时的 blast radius

## 15. 下一步计划

下一步进入 implementation plan，按以下顺序拆任务：

1. 配置与 realtime schema / state contract
2. bridge quote -> `NormalizedTick / NormalizedWindow` provider
3. `pipeline_runner` 共享后半段与 realtime 入库入口
4. `RealtimeLoopService` 的状态机、幂等与 run-once/start/stop
5. orchestration / execution 自动推进接线
6. realtime API 路由接入与最小观测面
