# 实施计划 v2 — 偏离修复 & 分阶段交付

> **版本**: v2.0 (经用户确认)  
> **对比基准**: [docs/implementation_plan.md](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/docs/implementation_plan.md)  
> **确认日期**: 2026-03-28

---

## 用户决策记录

| # | 问题 | 决策 |
|---|------|------|
| 1 | 内置策略种子范围 | 先仅实现依赖「盘口微观 + 日K」的策略（#1-#6），北向/公告/龙虎榜策略待事件源接入后再添加 |
| 2 | 数据 SDK 选型 | **统一使用 AkShare 作为唯一外部数据 SDK**。AkShare 覆盖日K、分K、北向资金、龙虎榜、公告，无需登录，API 友好。移除 baostock 适配器。 |
| 3 | 回测引擎深度 | 实现**完整的公式引擎**，从 `compiler_payload` 解析出交易逻辑，支持动态持仓周期、阈值触发、止盈止损 |
| 4 | 数据存储策略 | 保留现有持久化链路（回测结果 → `BacktestRun` 表），新增 `config.py` 开关控制行情数据来源（本地 SQLite vs AkShare 实时查询） |

---

## 一、核心偏差清单（按优先级排序）

### 偏差 A：历史回测引擎 — 🔴 严重

**现状问题**:
- [historical_replay_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_replay_service.py) 使用**固定 5 日持仓 + 开盘买/收盘卖**的机械回放
- [historical_strategy_adapter.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_strategy_adapter.py) 硬编码 `planned_holding_trading_days=5`，不读取策略版本的 `compiler_payload`
- [historical_market_data_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_market_data_service.py) 仅从本地 SQLite 的 `daily_kline` 表查询

**目标**: 策略驱动的公式引擎，从 `compiler_payload` / `parameter_set` 提取交易规则动态执行

---

### 偏差 B：内置策略种子映射 — 🔴 严重

**现状问题**:
- [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py) 生成 12 个策略 = 3 事件类型 × 4 policy_hint 的笛卡尔积
- 策略名称为泛化的 operation_profile（如「盘口闪断事件」），不体现具体量化因子
- 无 `core_factor` 字段

**目标**: 6 个独立策略蓝图（#1-#6），每个对应一种量化操作特征，包含核心因子标签

---

### 偏差 C：策略 CRUD 不完整 — 🟡 中等

**现状问题**:
- 缺少 `PUT`（更新策略）和 `DELETE`（删除策略）API 端点
- 前端策略详情无参数编辑/版本历史/数据需求面板

---

### 偏差 D：模拟交易控制台 — 🟡 中等

**现状问题**:
- 缺少实时持仓汇总面板
- 无 MyQuant 状态回调/轮询同步

---

### 偏差 E：前端视觉 & UX — 🟢 轻微

**现状问题**: 部分二级页面信息密度高、缺少折叠/面包屑

---

## 二、分阶段实施计划

```mermaid
graph LR
    S1[Sprint 1<br/>策略管理补全] --> S2[Sprint 2<br/>策略种子重构]
    S2 --> S3[Sprint 3<br/>AkShare 接入<br/>+ 数据源切换]
    S3 --> S4[Sprint 4<br/>公式引擎<br/>回测重构]
    S4 --> S5[Sprint 5<br/>模拟交易增强]
    S5 --> S6[Sprint 6<br/>前端品质 &<br/>收尾]
```

---

### Sprint 1：策略管理 CRUD 补全

**目标**: 完成策略的完整生命周期管理（创建/读取/更新/删除），补全前端策略详情面板

#### 后端

##### [MODIFY] [strategy.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/api/strategy.py)

新增两个 API 端点：

1. **`PUT /api/strategy/specs/{strategy_key}`** — 更新策略
   - 接受 JSON body 包含可修改字段：`name`, `description`, `category`, `event_type_code`, `policy_hint`, `strategy_family`, `strategy_template`, `enabled`, `trading_constraints`, `expected_return_bps`
   - 内置策略 (`is_builtin=True`) 仅允许修改 `enabled` 和 `expected_return_bps`
   - 返回更新后的策略详情

2. **`DELETE /api/strategy/specs/{strategy_key}`** — 删除策略
   - 内置策略不可删除 → 返回 `403 Forbidden`
   - 级联删除关联的 `StrategyVersion`、`StrategyParameterSet`、`StrategyDataRequirement`、`StrategyExtensionBinding`
   - 返回 `204 No Content`

##### [MODIFY] [strategy_registry_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_registry_service.py)

新增两个 Service 方法：

1. `update_strategy(strategy_key: str, payload: dict) -> StrategySpec | None` — 更新策略 Spec 并递增版本
2. `delete_strategy(strategy_key: str) -> bool` — 删除策略及关联记录

#### 前端

##### [MODIFY] [index.html](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/static/index.html)

1. 策略卡片增加「核心因子」标签（如 `CancelRate`, `OFI`, `VPIN`）
2. 新增策略详情抽屉（Drawer）组件，包含：
   - **参数配置面板**: 从 `compiler_payload` / `parameter_set` 读取并展示策略参数，支持编辑
   - **版本历史时间线**: 从 `versions` 数组渲染版本列表
   - **数据需求展示**: 从 `data_requirements` 渲染所需事件源类型
3. 策略卡片增加「编辑」和「删除」按钮
4. 编辑触发策略创建对话框的预填充模式

##### [MODIFY] [app.js / strategies 相关 JS](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/static/js/)

1. 新增 `updateStrategy(key, payload)` 和 `deleteStrategy(key)` API 调用
2. Drawer 组件的打开/关闭/数据加载逻辑
3. 策略卡片点击 → 打开详情 Drawer

#### 验证

- `PUT /api/strategy/specs/{key}` 对用户自建策略的字段修改成功
- `PUT /api/strategy/specs/{key}` 对内置策略仅允许修改 `enabled` / `expected_return_bps`
- `DELETE /api/strategy/specs/{key}` 对用户自建策略成功删除
- `DELETE /api/strategy/specs/{key}` 对内置策略返回 403
- 前端策略详情 Drawer 正确展示参数/版本/需求

---

### Sprint 2：内置策略种子重构

**目标**: 将笛卡尔积种子替换为 6 个独立策略蓝图，每个策略对应 q_hunter 中的一类量化操作特征

> [!IMPORTANT]
> 本 Sprint 仅覆盖依赖「盘口微观 + 日K」的策略 #1-#6。北向资金/公告/龙虎榜相关策略 (#7-#12) 将在 AkShare 事件源接入后再添加。

#### 6 个首批策略蓝图

| # | 策略代码 | 策略名称 | 类型 | 核心因子 | 事件源依赖 |
|---|---------|---------|------|---------|-----------|
| 1 | `hf_cancel_avoid` | 高频报撤规避策略 | Avoid | CancelRate, OrderFlowToxicity | 盘口微观(CSV tick) |
| 2 | `book_flicker_avoid` | 盘口闪烁规避策略 | Avoid | BookFlickerScore, SpreadVolatility | 盘口微观(CSV tick) |
| 3 | `ofi_rebound_income` | OFI 回补获利策略 | Income | OFI (Order Flow Imbalance) | 盘口微观(CSV tick) |
| 4 | `vpin_momentum_income` | VPIN 动量跟随策略 | Income | VPIN, TradeIntensity | 盘口微观(CSV tick) |
| 5 | `breakout_follow_income` | 日K突破跟随策略 | Income | BreakoutPct, VolumeRatio | 日K (AkShare/本地) |
| 6 | `reversal_rebound_income` | 日K反转回补策略 | Income | DrawdownPct, ReversalBodyPct | 日K (AkShare/本地) |

#### 后端

##### [MODIFY] [models.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/db/models.py) — StrategySpec 模型

新增字段：
```python
core_factor: Mapped[str | None] = mapped_column(String(256), nullable=True)
# 存储核心因子名称，如 "CancelRate, OrderFlowToxicity"
```

##### [MODIFY] [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py)

重构 `_build_builtin_blueprints()`：
- 移除笛卡尔积生成逻辑
- 替换为 6 个独立蓝图定义
- 每个蓝图包含：`code`, `name`, `category`, `event_type_code`, `policy_hint`, `strategy_family`, `strategy_template`, `core_factor`, `description`, `compiler_payload`（含公式引擎参数）
- 种子迁移逻辑：检测旧种子 → 标记废弃 → 写入新种子

##### [MODIFY] [strategy_registry_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_registry_service.py)

- `create_strategy` 和 `get_spec` 适配 `core_factor` 字段

#### 前端

##### [MODIFY] [index.html](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/static/index.html)

- 策略卡片展示 `core_factor` 标签（pill badge）
- 策略创建对话框增加 `core_factor` 输入字段

#### 验证

- 系统启动后自动种子化 6 个策略，旧笛卡尔积种子被替代
- 每个策略的 `core_factor` 字段正确存储和展示
- `StrategyCompilerService.compile_plan()` 对新策略蓝图正常生成 `StrategyPlan`

---

### Sprint 3：AkShare 接入 & 数据源切换

**目标**: 统一使用 AkShare 作为唯一外部数据 SDK，实现日K行情真实拉取，并保留本地持久化 + 实时查询的双模式切换

> [!NOTE]
> AkShare 无需 API Key、无需登录，直接 `pip install akshare` 后调用函数式 API。它覆盖日K、分K、北向资金、龙虎榜、公告，满足系统所有数据需求。

#### 后端

##### [MODIFY] [config.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/core/config.py)

新增配置项：
```python
# 行情数据来源模式：local（本地 SQLite） | akshare（实时查询）
market_data_source: str = "local"  # 默认使用已有持久化链路
# AkShare 查询结果缓存到本地的开关
akshare_cache_to_local: bool = True
```

##### [NEW] [akshare_market_data_provider.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/akshare_market_data_provider.py)

AkShare 数据提供者，实现与 `historical_market_data_service` 相同的 `HistoricalBar` 输出接口：

- `fetch_daily_bars(symbol, start_date, end_date) -> list[HistoricalBar]` — 调用 `ak.stock_zh_a_hist()` 获取日K
- `fetch_minute_bars(symbol, start_date, end_date, period) -> list[HistoricalBar]` — 调用 `ak.stock_zh_a_hist_min_em()` 获取分K
- 内部处理 AkShare DataFrame → `HistoricalBar` 的字段映射
- 若 `akshare_cache_to_local=True`，将拉取结果写入本地 `daily_kline` 表

##### [NEW] [market_data_router.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/market_data_router.py)

数据源路由器，根据 `config.market_data_source` 决定走本地还是 AkShare：

```python
class MarketDataRouter:
    def load_bars(self, symbol, start_date, end_date) -> list[HistoricalBar]:
        if settings.market_data_source == "akshare":
            return akshare_provider.fetch_daily_bars(symbol, start_date, end_date)
        else:
            return local_provider.load_bars(symbol, start_date, end_date)
```

##### [MODIFY] [event_source_adapters.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_source_adapters.py)

- 移除 `BaostockEventSource` Stub 类
- 重写 `AkShareEventSource`：替换 Stub 为真实 AkShare 调用
  - `get_historical_data()` → 调用 `akshare_market_data_provider.fetch_daily_bars()`
  - `supports_realtime()` → `False`（AkShare 不支持实时推送）

##### [MODIFY] [historical_market_data_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_market_data_service.py)

- `load_bars_by_symbol_for_scope()` 增加路由分支：若 `market_data_source == "akshare"`，调用 `MarketDataRouter` 而非直接查 SQLite

#### 依赖安装

```
pip install akshare
```

在 `requirements.txt` / `pyproject.toml` 中添加 `akshare` 依赖。

#### 前端

##### [MODIFY] 设置页面（`page-settings`）

- 新增「数据源配置」区域，显示当前模式（本地 / AkShare）
- 前端展示为只读信息（模式切换通过 `.env` 配置，非运行时切换）

#### 验证

- `market_data_source=akshare` 时，`/api/historical/replay` 正常拉取 AkShare 数据
- `market_data_source=local` 时，行为与当前完全一致
- `akshare_cache_to_local=True` 时，AkShare 拉取的数据正确写入 `daily_kline` 表
- AkShare 拉取失败时，graceful fallback 到本地数据（如本地有缓存）

---

### Sprint 4：公式引擎 & 回测重构

**目标**: 实现完整的策略公式引擎，从 `compiler_payload` 解析出交易逻辑，替换固定 5 日机械回放

> [!WARNING]
> 这是本计划中最复杂的 Sprint，依赖 Sprint 2（策略种子含 `compiler_payload`）和 Sprint 3（AkShare 数据源）。

#### 公式引擎架构

```mermaid
graph TD
    A[BacktestRunRequest<br/>strategy_key + 时间范围] --> B[StrategyFormulaEngine]
    B --> C{读取 compiler_payload}
    C --> D[entry_rules: 入场条件表达式]
    C --> E[exit_rules: 离场条件表达式]
    C --> F[position_sizing: 仓位计算]
    C --> G[risk_control: 止盈止损]
    B --> H[MarketDataRouter<br/>获取行情数据]
    H --> I[逐 Bar 遍历]
    I --> J{entry_rules<br/>是否满足?}
    J -->|Yes| K[开仓]
    K --> L{exit_rules<br/>是否满足?}
    L -->|Yes| M[平仓<br/>记录 trade]
    L -->|No| N{止盈/止损<br/>是否触发?}
    N -->|Yes| M
    N -->|No| O[下一 Bar]
    O --> L
    J -->|No| P[下一 Bar]
    P --> J
    M --> Q[BacktestRunResult]
```

#### `compiler_payload` 公式规范

每个策略的 `compiler_payload` 将采用以下 JSON Schema：

```json
{
  "formula_version": "v2",
  "entry_rules": {
    "conditions": [
      {"field": "volume_ratio", "op": ">=", "value": 2.5},
      {"field": "change_pct", "op": ">=", "value": 3.0}
    ],
    "logic": "AND"
  },
  "exit_rules": {
    "mode": "dynamic",
    "max_holding_days": 10,
    "trailing_stop_pct": 0.05,
    "take_profit_pct": 0.08,
    "stop_loss_pct": 0.03
  },
  "position_sizing": {
    "mode": "fixed_pct",
    "target_pct": 0.1,
    "max_pct": 0.15
  },
  "risk_control": {
    "max_daily_trades": 5,
    "max_concurrent_positions": 3,
    "cooldown_bars": 2
  }
}
```

#### 后端

##### [NEW] [strategy_formula_engine.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_formula_engine.py)

核心公式引擎，职责：

1. **`FormulaEngine` 类**:
   - `__init__(compiler_payload: dict, parameter_set: dict)` — 解析公式
   - `evaluate_entry(bar: HistoricalBar, context: dict) -> bool` — 评估入场条件
   - `evaluate_exit(bar: HistoricalBar, position: OpenPosition, context: dict) -> ExitSignal | None` — 评估离场条件（含止盈/止损/最大持仓天数）
   - `compute_position_size(available_capital: float, bar: HistoricalBar) -> int` — 计算下单数量

2. **条件评估器**:
   - 支持运算符：`>=`, `<=`, `>`, `<`, `==`, `!=`, `between`
   - 支持字段：`HistoricalBar` 的所有数值字段 + 派生指标（`volume_ratio`, `breakout_pct`, `amplitude`等）
   - 支持逻辑组合：`AND`, `OR`

3. **退出模式**:
   - `fixed`: 固定持仓天数（兼容旧逻辑）
   - `dynamic`: 动态止盈止损 + 最大持仓天数
   - `trailing`: 追踪止损
   - `signal`: 等待反向信号

##### [MODIFY] [historical_strategy_adapter.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_strategy_adapter.py)

- 重构 `build_strategy_plan()`：不再硬编码 `planned_holding_trading_days=5`
- 从 `StrategySpec` 的活跃 `StrategyVersion` 读取 `compiler_payload`
- 将 `compiler_payload` 传递给 `FormulaEngine`

##### [MODIFY] [historical_replay_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_replay_service.py)

- 重构 `replay_event()`：
  - 接收 `FormulaEngine` 实例作为参数
  - 替换固定 5 日买卖逻辑 → 调用 `engine.evaluate_entry()` / `engine.evaluate_exit()`
  - 支持动态持仓周期（由公式引擎决定何时离场）

##### [MODIFY] [strategy_backtest_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_backtest_service.py)

- `BacktestRunRequest` 新增可选字段 `version_id: int | None` — 指定使用的策略版本
- `run()` 方法重构：
  1. 加载 `StrategySpec` + 活跃 `StrategyVersion`（或指定版本）
  2. 从 `compiler_payload` + `parameter_set` 实例化 `FormulaEngine`
  3. 通过 `MarketDataRouter` 获取行情数据
  4. 调用重构后的 `replay_event()` → 公式引擎驱动回测
  5. 持久化时记录 `version_id` 用于版本对比

##### [MODIFY] [models.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/db/models.py) — BacktestRun 模型

新增字段：
```python
version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
# 回测使用的策略版本 ID，用于版本对比
```

#### 前端

##### [MODIFY] 历史回溯页面（`page-historical-eval`）

- 策略选择下拉框增加版本选择
- 回测结果增加"所用策略版本"标记
- 支持两次回测结果并排对比

#### 验证

- 使用策略 `breakout_follow_income` 的 `compiler_payload` 回测 → 入场/离场符合公式规则
- 修改 `exit_rules.max_holding_days` 从 5 → 10 → 回测结果中持仓天数变化
- 修改 `exit_rules.stop_loss_pct` → 回测中亏损交易在止损线平仓
- 对不含 `formula_version: v2` 的旧 payload → 自动 fallback 到固定 5 日逻辑（向后兼容）

---

### Sprint 5：模拟交易增强

**目标**: 补全模拟交易控制台的持仓面板、MyQuant 状态回调和数据源标记

#### 后端

##### [NEW] [position_summary_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/position_summary_service.py)

- `get_active_positions() -> list[PositionSummary]` — 从 `PaperTrade`(状态=entered) + `BrokerSimulatorOrder`(状态=filled 且未平仓) 聚合当前持仓
- 每个 `PositionSummary` 包含：`symbol`, `strategy_name`, `quantity`, `avg_cost`, `current_price`(如可获取), `unrealized_pnl`, `holding_since`

##### [MODIFY] [strategy.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/api/strategy.py)

新增端点 `GET /api/strategy/positions` — 返回当前活跃持仓汇总

##### [NEW] [myquant_status_poller.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/myquant_status_poller.py)

- 定时轮询 `gmtrade_bridge` 的订单状态接口
- 将远端订单状态同步到本地 `BrokerSimulatorOrder` 表
- 通过 FastAPI lifespan 启动轮询任务（可配置间隔和开关）

##### [MODIFY] [config.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/core/config.py)

新增配置项：
```python
myquant_status_poll_enabled: bool = False
myquant_status_poll_interval_seconds: int = 30
```

##### [MODIFY] [models.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/db/models.py) — PaperTrade / BrokerSimulatorOrder

- 新增 `data_source: str` 字段，取值 `paper` / `backtest` / `simulator`

#### 前端

##### [MODIFY] 模拟交易控制台（`page-simulator-console`）

1. 新增**持仓汇总面板**（在账户概览下方）：
   - 活跃持仓列表（标的/策略/数量/成本/浮动盈亏）
   - 总浮动 P&L 小计
2. 交易记录增加**数据源标记列**（纸面 / 回测 / 模拟器）
3. 增加「刷新状态」按钮（手动触发 MyQuant 状态同步）

#### 验证

- 持仓面板正确聚合 PaperTrade + BrokerSimulatorOrder 的活跃持仓
- MyQuant 状态轮询开启时，远端订单状态变更后本地同步更新
- 交易记录中的数据源标记正确区分来源

---

### Sprint 6：前端品质 & 收尾

**目标**: 前端 UX 优化、事件源管理面板、Phase 3 收尾

#### 前端

##### [MODIFY] [index.html](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/static/index.html)

1. **折叠优化**: 编排详情、设置页的高级配置区域统一使用 `<details>` 折叠
2. **面包屑/返回**: 所有二级页面增加面包屑导航或「返回上一页」链接
3. **信息密度**: 总览页快捷入口卡从 4 个精简为 2 个主入口 + 折叠展开更多
4. **Badge 统一**: 统一使用 `container` 色盘柔和背景色，移除纯色硬编码

##### [MODIFY] 设置页面（`page-settings`）

新增 **「事件源管理」** 面板：
- 列出所有已注册的事件源及状态（调用 `GET /api/event-sources`）
- 每个事件源卡片展示：名称、类型、是否支持实时、测试连接按钮
- 测试按钮调用 `POST /api/event-sources/{type}/test`

#### 后端

##### [MODIFY] [strategy_optimizer_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_optimizer_service.py)

- `dismiss_suggestion()` 持久化实现，新增 `DismissedSuggestion` 表或在 `StrategySpec` 中增加 `dismissed_suggestions: JSON` 字段

##### [MODIFY] [deviation_analysis_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/deviation_analysis_service.py)

- 增加 2 个归因维度：
  - **滑点归因**: 比较入场价与计划价差
  - **换手率归因**: 高换手率日 vs 低换手率日的收益差异

#### 验证

- 全系统 Smoke Test：首页加载 → 策略管理 CRUD → 回测运行 → 模拟交易 → 偏差分析 → 优化建议
- 事件源面板正确展示已注册源
- AkShare 事件源测试连接成功
- 前端所有页面信息层次清晰，无明显 UX 问题

---

## 三、关键文件变更矩阵

| 文件 | S1 | S2 | S3 | S4 | S5 | S6 |
|-----|----|----|----|----|----|----|
| `app/api/strategy.py` | ✏️ | | | | ✏️ | |
| `app/services/strategy_registry_service.py` | ✏️ | ✏️ | | | | |
| `app/services/strategy_seed_service.py` | | ✏️ | | | | |
| `app/db/models.py` | | ✏️ | | ✏️ | ✏️ | |
| `app/core/config.py` | | | ✏️ | | ✏️ | |
| `app/services/event_source_adapters.py` | | | ✏️ | | | |
| `app/services/historical_market_data_service.py` | | | ✏️ | | | |
| `app/services/akshare_market_data_provider.py` | | | 🆕 | | | |
| `app/services/market_data_router.py` | | | 🆕 | | | |
| `app/services/strategy_formula_engine.py` | | | | 🆕 | | |
| `app/services/historical_strategy_adapter.py` | | | | ✏️ | | |
| `app/services/historical_replay_service.py` | | | | ✏️ | | |
| `app/services/strategy_backtest_service.py` | | | | ✏️ | | |
| `app/services/position_summary_service.py` | | | | | 🆕 | |
| `app/services/myquant_status_poller.py` | | | | | 🆕 | |
| `app/services/strategy_optimizer_service.py` | | | | | | ✏️ |
| `app/services/deviation_analysis_service.py` | | | | | | ✏️ |
| `app/static/index.html` | ✏️ | ✏️ | | ✏️ | ✏️ | ✏️ |
| `app/static/styles.css` | | | | | | ✏️ |
| `app/static/js/` | ✏️ | ✏️ | | ✏️ | ✏️ | ✏️ |

**图例**: ✏️ 修改 | 🆕 新建

---

## 四、依赖与阻塞分析

> [!TIP]
> 所有 Sprint 已按依赖关系排序，**不存在阻塞项**。

```mermaid
graph TD
    S1["Sprint 1: 策略CRUD"] --> S2["Sprint 2: 种子重构"]
    S2 --> S3["Sprint 3: AkShare接入"]
    S3 --> S4["Sprint 4: 公式引擎"]
    S1 -.->|无硬依赖| S5["Sprint 5: 模拟交易"]
    S4 --> S5
    S5 --> S6["Sprint 6: 收尾"]

    style S4 fill:#fff3cd,stroke:#ffc107
    style S3 fill:#cfe2ff,stroke:#0d6efd
```

| Sprint | 依赖 | 阻塞风险 |
|--------|------|---------|
| Sprint 1 | 无 | 无 — 纯 CRUD 补全 |
| Sprint 2 | Sprint 1（需要 PUT API 支持种子迁移） | 无 |
| Sprint 3 | Sprint 2（新种子需 AkShare 数据验证） | **风险**: AkShare API 限流 → 缓解: `akshare_cache_to_local` 开关 |
| Sprint 4 | Sprint 2 + Sprint 3 | **风险**: 公式引擎复杂度 → 缓解: 旧 payload 自动 fallback 到固定 5 日模型 |
| Sprint 5 | Sprint 1（需策略关联持仓） | 无 — 可与 Sprint 3/4 并行 |
| Sprint 6 | Sprint 1-5 全部完成 | 无 — 收尾性质 |

**向后兼容保证**:
- 已有的 `BacktestRun` 数据不受影响
- 旧 `compiler_payload`（不含 `formula_version: v2`）自动 fallback 到固定 5 日逻辑
- `market_data_source=local` 时行为与当前完全一致

---

## 五、配置变更汇总

Sprint 3 和 Sprint 5 需新增的 `.env` 配置项：

```env
# Sprint 3: 数据源
MARKET_DATA_SOURCE=local        # local | akshare
AKSHARE_CACHE_TO_LOCAL=true     # AkShare 查询结果缓存到本地

# Sprint 5: MyQuant 轮询
MYQUANT_STATUS_POLL_ENABLED=false
MYQUANT_STATUS_POLL_INTERVAL_SECONDS=30
```

所有新配置均有安全默认值，无需修改即可正常运行现有功能。

---

## 六、待后续迭代的功能（不在本轮范围）

以下功能已在实施计划中提及但明确排除在本轮之外：

1. **策略 #7-#12**: 依赖北向资金/公告/龙虎榜/社交情绪事件源，待 AkShare 对应接口接入后再添加种子
2. **实时数据推送**: AkShare 不支持实时订阅，需在后续迭代中评估 WebSocket 数据源
3. **前端暗黑模式**: CSS 变量已预留 `color-scheme`，但暗色主题 token 未定义
4. **策略市场/分享**: 用户间策略分享功能，属于后续产品规划

---

## 七、分阶段实施任务清单

> [!NOTE]
> 以下任务清单供编码阶段逐项推进使用。每项任务标注了前置依赖（`⬅` 标记），无依赖项可并行执行。

---

### Sprint 1：策略管理 CRUD 补全

#### 后端任务

- [x] **S1-B1** 在 `strategy_registry_service.py` 新增 `update_strategy(strategy_key, payload) -> StrategySpec | None`
  - 查找 `StrategySpec` by `code`
  - 区分 `is_builtin`：内置策略仅允许修改 `enabled`, `expected_return_bps`
  - 用户自建策略允许修改 `name`, `description`, `category`, `event_type_code`, `policy_hint`, `strategy_family`, `strategy_template`, `enabled`, `trading_constraints`, `expected_return_bps`
  - 修改后自动递增 `StrategyVersion`（`version_no += 1`）
  - 调用 `session.commit()`，返回更新后的 Spec

- [x] **S1-B2** 在 `strategy_registry_service.py` 新增 `delete_strategy(strategy_key) -> bool`
  - 查找 `StrategySpec` by `code`
  - 若 `is_builtin=True` → 返回 `False`（由 API 层转为 403）
  - 级联删除：`StrategyExtensionBinding` → `StrategyDataRequirement` → `StrategyParameterSet` → `StrategyVersion` → `StrategySpec`
  - 调用 `session.commit()`

- [x] **S1-B3** 在 `app/api/strategy.py` 新增 `PUT /api/strategy/specs/{strategy_key}` 端点 ⬅ S1-B1
  - 请求体 Pydantic Schema `StrategyUpdateRequest`
  - 调用 `registry.update_strategy()`
  - 成功 → 200 + 策略详情
  - 找不到 → 404

- [x] **S1-B4** 在 `app/api/strategy.py` 新增 `DELETE /api/strategy/specs/{strategy_key}` 端点 ⬅ S1-B2
  - 调用 `registry.delete_strategy()`
  - 内置不可删 → 403
  - 成功 → 204
  - 找不到 → 404

- [x] **S1-B5** 新增 Pydantic Schema `StrategyUpdateRequest` 到 `app/schemas/strategy.py`

#### 前端任务

- [x] **S1-F1** 策略卡片增加「核心因子」标签展示区域（pill badge 样式）
  - 从 API 返回的 `core_factor` 字段渲染
  - 暂时为空（Sprint 2 种子重构后才有数据）

- [x] **S1-F2** 新增策略详情 Drawer 组件 HTML 结构
  - 在 `page-strategies` 区域末尾添加 `<aside id="strategy-detail-drawer">` 容器
  - 包含 3 个 Tab：`参数配置` / `版本历史` / `数据需求`
  - 参数配置面板：表单式展示 `compiler_payload` 中的关键参数
  - 版本历史面板：时间线列表展示 `versions` 数组
  - 数据需求面板：表格展示 `data_requirements`

- [x] **S1-F3** Drawer 交互逻辑（JS） ⬅ S1-F2
  - 策略卡片点击 → 调用 `GET /api/strategy/specs/{key}` → 填充 Drawer → slide-in 动画
  - Drawer 关闭按钮 / 背景点击 → slide-out
  - Tab 切换逻辑

- [x] **S1-F4** 策略卡片增加「编辑」「删除」操作按钮
  - 「编辑」→ 打开策略创建对话框的预填充模式，提交时调用 `PUT` API
  - 「删除」→ 确认弹窗 → 调用 `DELETE` API → 刷新列表
  - 内置策略隐藏「删除」按钮

- [x] **S1-F5** 新增 JS 方法 `updateStrategy(key, payload)` 和 `deleteStrategy(key)` ⬅ S1-B3, S1-B4
  - 封装 `fetch()` 调用
  - 成功/失败 Toast 通知

- [x] **S1-F6** Drawer CSS 样式
  - 右侧滑出，宽度 480px
  - `--glass-bg` 背景 + `--elevation-float` 阴影
  - Tab 切换动画

#### 验证任务

- [x] **S1-V1** 验证 `PUT` 对用户自建策略全字段修改成功
- [x] **S1-V2** 验证 `PUT` 对内置策略仅允许 `enabled` 和 `expected_return_bps`
- [x] **S1-V3** 验证 `DELETE` 成功删除用户自建策略及其关联数据
- [x] **S1-V4** 验证 `DELETE` 对内置策略返回 403
- [x] **S1-V5** 验证前端 Drawer 正确展示策略详情 3 个 Tab

---

### Sprint 2：内置策略种子重构

#### 后端任务

- [x] **S2-B1** 在 `app/db/models.py` 的 `StrategySpec` 模型新增 `core_factor` 字段
  - `core_factor: Mapped[str | None] = mapped_column(String(256), nullable=True)`
  - 运行 SQLAlchemy 自动建表（`create_all` 补列）

- [x] **S2-B2** 定义 6 个策略蓝图数据结构（可用 Python dict 或 dataclass）⬅ S2-B1
  - 每个蓝图包含完整字段：`code`, `name`, `category`, `event_type_code`, `policy_hint`, `strategy_family`, `strategy_template`, `core_factor`, `description`
  - 对照 Sprint 2 蓝图表 #1-#6

- [x] **S2-B3** 为每个蓝图编写 `compiler_payload` 公式参数 ⬅ S2-B2
  - `hf_cancel_avoid`: entry_rules 基于 CancelRate 阈值，exit 为 fixed 模式
  - `book_flicker_avoid`: entry_rules 基于 FlickerScore，exit 为 fixed 模式
  - `ofi_rebound_income`: entry_rules 基于 OFI 反转信号，exit 为 dynamic + trailing_stop
  - `vpin_momentum_income`: entry_rules 基于 VPIN 动量突破，exit 为 dynamic + take_profit
  - `breakout_follow_income`: entry_rules 基于 breakout_pct + volume_ratio，exit 为 dynamic
  - `reversal_rebound_income`: entry_rules 基于 drawdown_pct + reversal_body_pct，exit 为 dynamic

- [x] **S2-B4** 重构 `strategy_seed_service.py` 的 `_build_builtin_blueprints()` ⬅ S2-B2, S2-B3
  - 移除 3×4 笛卡尔积逻辑
  - 替换为 6 个独立蓝图
  - 确保 `compiler_payload` 包含 `formula_version: "v2"` 标记

- [x] **S2-B5** 实现种子迁移逻辑 ⬅ S2-B4
  - 在 `seed_if_empty()` 或新增 `migrate_seeds()` 中：
    - 检测旧笛卡尔积种子（by `is_builtin=True` + 旧 `code` 模式匹配）
    - 将旧种子标记 `enabled=False`（不删除，保留历史数据关联）
    - 写入 6 个新种子

- [x] **S2-B6** 修改 `strategy_registry_service.py` 适配 `core_factor` 字段 ⬅ S2-B1
  - `create_strategy()` 接受 `core_factor` 参数
  - `get_spec()` / `list_specs()` 返回 `core_factor`
  - API Schema 增加 `core_factor` 字段

#### 前端任务

- [x] **S2-F1** 策略卡片渲染 `core_factor` pill badge ⬅ S2-B6
  - 解析逗号分隔的 `core_factor` 字符串为多个 badge
  - 样式：`--md-tertiary-container` 背景 + `--md-tertiary` 文字，`border-radius: var(--radius-pill)`

- [x] **S2-F2** 策略创建对话框 Step 1 增加 `core_factor` 输入字段
  - 类型为 `<input type="text">` ，提示 `如：OFI, VPIN（逗号分隔）`
  - 提交时传入 API

#### 验证任务

- [x] **S2-V1** 系统启动 → 自动种子化 6 个新策略，旧种子被标记 `enabled=False`
- [x] **S2-V2** 每个新策略的 `core_factor`, `compiler_payload` 字段非空
- [x] **S2-V3** 前端策略列表正确展示 6 个新策略及其因子标签
- [x] **S2-V4** `StrategyCompilerService.compile_plan()` 对新蓝图生成有效 `StrategyPlan`

---

### Sprint 3：AkShare 接入 & 数据源切换

#### 后端任务

- [x] **S3-B1** `pip install akshare` 并添加到 `requirements.txt` / `pyproject.toml`

- [x] **S3-B2** 在 `app/core/config.py` 新增配置项
  - `market_data_source: str = "local"`
  - `akshare_cache_to_local: bool = True`

- [x] **S3-B3** 新建 `app/services/akshare_market_data_provider.py` ⬅ S3-B1
  - 实现 `fetch_daily_bars(symbol, start_date, end_date) -> list[HistoricalBar]`
    - 调用 `ak.stock_zh_a_hist(symbol=..., period="daily", start_date=..., end_date=..., adjust="")`
    - DataFrame 列映射 → `HistoricalBar` 字段
    - 处理 AkShare 的股票代码格式（6位纯数字 → AkShare 格式）
  - 实现 `fetch_minute_bars(symbol, start_date, end_date, period="5") -> list[HistoricalBar]`
    - 调用 `ak.stock_zh_a_hist_min_em()`
  - 实现 `_cache_bars_to_local(bars) -> None`（如 `akshare_cache_to_local=True`）
    - 将 bars 批量写入本地 `daily_kline` 表（upsert 模式）
  - 错误处理：AkShare 网络异常 → 返回空列表 + 日志警告

- [x] **S3-B4** 新建 `app/services/market_data_router.py` ⬅ S3-B2, S3-B3
  - `MarketDataRouter` 类
  - `load_bars(symbol, start_date, end_date) -> list[HistoricalBar]`
    - `if settings.market_data_source == "akshare"` → 调用 AkShare provider
    - `else` → 调用本地 SQLite 查询（复用 `_load_symbol_bars()`）
  - `load_bars_by_symbol_for_scope(scope) -> dict[str, list[HistoricalBar]]`
    - 多 symbol 的批量路由

- [x] **S3-B5** 修改 `event_source_adapters.py` ⬅ S3-B3
  - 移除 `BaostockEventSource` 类定义
  - 重写 `AkShareEventSource.get_historical_data()` → 调用 `akshare_market_data_provider.fetch_daily_bars()`
  - 移除 `init_default_event_sources()` 中 Baostock 的注册
  - 确保 `list_event_sources()` 返回更新后的列表

- [x] **S3-B6** 修改 `historical_market_data_service.py` 增加路由分支 ⬅ S3-B4
  - `load_bars_by_symbol_for_scope()` 开头判断 `settings.market_data_source`
  - `== "akshare"` → 委托 `MarketDataRouter`
  - `== "local"` → 走现有 SQLite 逻辑（保持不变）
  - Fallback 策略：若 AkShare 返回空且本地有缓存 → 使用本地

#### 前端任务

- [x] **S3-F1** 设置页面新增「数据源配置」只读面板
  - 调用 `GET /api/event-sources` 获取事件源列表
  - 显示当前 `market_data_source` 模式（本地 / AkShare）
  - 提示修改需编辑 `.env` 文件

#### 验证任务

- [x] **S3-V1** `.env` 设置 `MARKET_DATA_SOURCE=akshare` → `/api/historical/replay` 正常返回 AkShare 拉取的行情数据
- [x] **S3-V2** `.env` 设置 `MARKET_DATA_SOURCE=local` → 行为与修改前完全一致
- [x] **S3-V3** `AKSHARE_CACHE_TO_LOCAL=true` → AkShare 拉取后在 `daily_kline` 表中新增行
- [x] **S3-V4** 断网或 AkShare 异常时 → graceful 告警，不崩溃
- [x] **S3-V5** 前端事件源列表中 AkShare 源状态正确显示，Baostock 已移除

---

### Sprint 4：公式引擎 & 回测重构

#### 后端任务

- [x] **S4-B1** 定义公式引擎辅助数据结构
  - `OpenPosition` dataclass：`symbol`, `entry_price`, `entry_bar_index`, `entry_date`, `quantity`, `highest_price`, `lowest_price`
  - `ExitSignal` dataclass：`reason` (take_profit / stop_loss / trailing_stop / max_holding / signal), `exit_price`
  - `FormulaCondition` dataclass：`field`, `op`, `value`
  - 放置于 `app/services/strategy_formula_engine.py` 或独立的 `app/schemas/formula.py`

- [x] **S4-B2** 实现 `FormulaEngine` 核心类 ⬅ S4-B1
  - `__init__(compiler_payload: dict, parameter_set: dict)` — 解析 `entry_rules`, `exit_rules`, `position_sizing`, `risk_control`
  - 若 `compiler_payload` 无 `formula_version: v2` → 设置 `self.legacy_mode = True`
  - Legacy 模式下的 evaluate 方法直接 fallback 到固定 5 日逻辑

- [x] **S4-B3** 实现条件评估器 `_evaluate_condition(condition, bar, context) -> bool` ⬅ S4-B2
  - 从 `bar` 的属性或 `context` dict 中获取 `field` 的值
  - 支持运算符：`>=`, `<=`, `>`, `<`, `==`, `!=`, `between`
  - 支持派生字段：`volume_ratio`（需 context 中的 `avg_volume`）等

- [x] **S4-B4** 实现 `evaluate_entry(bar, context) -> bool` ⬅ S4-B3
  - 遍历 `entry_rules.conditions`，依据 `logic`（AND/OR）组合结果
  - Legacy 模式 → 恒返回已有事件检测结果（兼容）

- [x] **S4-B5** 实现 `evaluate_exit(bar, position, context) -> ExitSignal | None` ⬅ S4-B2
  - 按 `exit_rules.mode` 分支：
    - `fixed`: 持仓天数 >= `max_holding_days` → 退出
    - `dynamic`: 止盈（`take_profit_pct`）、止损（`stop_loss_pct`）、最大持仓天数
    - `trailing`: 追踪止损（从最高价回撤 `trailing_stop_pct`）
    - `signal`: 检查反向入场条件是否满足
  - 更新 `position.highest_price` 和 `position.lowest_price`

- [x] **S4-B6** 实现 `compute_position_size(available_capital, bar) -> int` ⬅ S4-B2
  - `fixed_pct` 模式：`quantity = floor(available_capital * target_pct / bar.close / 100) * 100`
  - 上限不超过 `max_pct`
  - 最小 100 股

- [x] **S4-B7** 重构 `historical_strategy_adapter.py` 的 `build_strategy_plan()` ⬅ S4-B2
  - 接收 `StrategySpec` 参数（而非仅 `HistoricalEventCandidate`）
  - 从 Spec 的活跃 Version 获取 `compiler_payload`
  - 实例化 `FormulaEngine`
  - 将 `planned_holding_trading_days` 从 `compiler_payload.exit_rules.max_holding_days` 动态获取
  - 返回的 `HistoricalStrategyPlan` 携带 `formula_engine` 引用

- [x] **S4-B8** 重构 `historical_replay_service.py` 的 `replay_event()` ⬅ S4-B5, S4-B7
  - 新增参数 `formula_engine: FormulaEngine | None`
  - 若 `formula_engine` 非空且非 legacy：
    - 入场：使用 `engine.evaluate_entry()` 替代固定逻辑
    - 遍历后续 bars：每日调用 `engine.evaluate_exit()` 判断是否离场
    - 离场时记录实际退出价和退出日期
  - 若 `formula_engine` 为空或 legacy → 保持现有固定 5 日逻辑

- [x] **S4-B9** 重构 `strategy_backtest_service.py` 的 `run()` ⬅ S4-B7, S4-B8
  - 加载 `StrategyVersion`（活跃版本 or `payload.version_id` 指定）
  - 实例化 `FormulaEngine(version.compiler_payload, parameter_set)`
  - 传递 engine 给 `replay_event()`
  - `BacktestRun` 持久化时记录 `version_id`

- [x] **S4-B10** 在 `app/db/models.py` 的 `BacktestRun` 新增 `version_id` 字段
  - `version_id: Mapped[int | None] = mapped_column(Integer, nullable=True)`

- [x] **S4-B11** `BacktestRunRequest` Schema 新增 `version_id: int | None = None` 可选字段

#### 前端任务

- [x] **S4-F1** 历史回溯页面策略选择下拉框增加「版本」二级选择
  - 选择策略后 → 调用 `GET /api/strategy/specs/{key}` → 获取 `versions` → 渲染版本下拉

- [x] **S4-F2** 回测结果卡片增加「所用策略版本」标记
  - 显示 `version_code`（如 `v1.0`）

- [x] **S4-F3** 回测历史列表支持两次结果并排对比
  - 选择两条记录 → 并排展示 KPI + 收益曲线差异

#### 验证任务

- [x] **S4-V1** 策略 `breakout_follow_income` 回测 → 入场仅在 `breakout_pct >= 0.02 AND volume_ratio >= 1.8` 时触发
- [x] **S4-V2** 修改 `exit_rules.max_holding_days` 5→10 → 回测中持仓时长变化
- [x] **S4-V3** 设置 `stop_loss_pct=0.03` → 亏损交易在 -3% 时平仓
- [x] **S4-V4** 设置 `take_profit_pct=0.08` → 盈利交易在 +8% 时平仓
- [x] **S4-V5** 旧 payload（无 `formula_version`） → fallback 到固定 5 日，结果与修改前一致
- [x] **S4-V6** `BacktestRun` 记录包含 `version_id`，可用于后续版本对比查询

---

### Sprint 5：模拟交易增强

#### 后端任务

- [x] **S5-B1** 新增 `PositionSummary` Pydantic Schema
  - 字段：`symbol`, `strategy_name`, `strategy_key`, `quantity`, `avg_cost`, `current_price`, `unrealized_pnl`, `holding_since`, `data_source`

- [x] **S5-B2** 新建 `app/services/position_summary_service.py` ⬅ S5-B1
  - `get_active_positions() -> list[PositionSummary]`
  - 数据来源 1：`PaperTrade` where `trade_status = 'entered'`
  - 数据来源 2：`BrokerSimulatorOrder` where `order_status IN ('filled', 'FILLED')` 且无对应平仓记录
  - 聚合：同 symbol + strategy 合并为一条

- [x] **S5-B3** 在 `app/api/strategy.py` 新增 `GET /api/strategy/positions` ⬅ S5-B2
  - 调用 `position_summary_service.get_active_positions()`
  - 返回 `{"items": [...]}`

- [x] **S5-B4** 在 `app/db/models.py` 为 `PaperTrade` 和 `BrokerSimulatorOrder` 新增 `data_source` 字段
  - `data_source: Mapped[str] = mapped_column(String(32), nullable=False, default="paper")`
  - 取值：`paper` / `backtest` / `simulator`

- [x] **S5-B5** 在 `strategy_backtest_service.py` 中：创建 PaperTrade 时设置 `data_source="backtest"` ⬅ S5-B4

- [x] **S5-B6** 新建 `app/services/myquant_status_poller.py`
  - `poll_once()`: 调用 gmtrade_bridge 的订单查询 API → 更新本地 `BrokerSimulatorOrder` 状态
  - `start_polling(interval)`: 协程循环，每隔 `interval` 秒调用一次 `poll_once()`
  - 在 `main.py` lifespan 中：若 `myquant_status_poll_enabled=True` → 启动 polling task

- [x] **S5-B7** 在 `app/core/config.py` 新增 MyQuant 轮询配置 ⬅ S5-B6
  - `myquant_status_poll_enabled: bool = False`
  - `myquant_status_poll_interval_seconds: int = 30`

- [x] **S5-B8** 新增 `POST /api/simulator/sync-status` 手动触发端点 ⬅ S5-B6
  - 调用一次 `poll_once()`
  - 返回同步结果（更新了多少条订单）

#### 前端任务

- [x] **S5-F1** 模拟交易控制台新增持仓汇总面板 HTML ⬅ S5-B3
  - 在「账户概览」section 下方新增 `<section class="panel">` 持仓列表
  - 表格列：标的 / 策略 / 数量 / 成本均价 / 当前价 / 浮动盈亏 / 来源
  - 底部小计行：总浮动 P&L

- [x] **S5-F2** 持仓面板数据加载逻辑（JS）
  - 页面切换到模拟交易时 → `GET /api/strategy/positions` → 渲染表格
  - 每 60 秒自动刷新

- [x] **S5-F3** 交易记录表格增加「来源」列
  - 从 `data_source` 字段渲染 badge：`纸面` / `回测` / `模拟器`
  - 不同来源使用不同 badge 背景色

- [x] **S5-F4** 新增「刷新 MyQuant 状态」按钮 ⬅ S5-B8
  - 点击 → `POST /api/simulator/sync-status` → Toast 通知同步结果
  - 按钮旁显示「上次同步：XX:XX」时间戳

#### 验证任务

- [x] **S5-V1** 持仓面板正确聚合并展示 PaperTrade + BrokerSimulatorOrder 的活跃持仓
- [x] **S5-V2** 交易记录中的数据源标记正确区分 paper / backtest / simulator
- [x] **S5-V3** `myquant_status_poll_enabled=true` 时，polling 正常启动并定时同步
- [x] **S5-V4** 手动「刷新状态」按钮触发同步后，前端持仓面板自动更新

---

### Sprint 6：前端品质 & 收尾

#### 前端任务

- [x] **S6-F1** 编排详情页高级配置区域改用 `<details>` 折叠
  - 参数配置、数据范围、校验预执行 → 默认折叠

- [x] **S6-F2** 设置页高级配置区域改用 `<details>` 折叠
  - API 密钥区、桥接健康诊断 → 默认折叠

- [x] **S6-F3** 所有二级页面增加面包屑导航
  - 格式：`总览 / 策略管理 / 策略详情`
  - 每级可点击跳转

- [x] **S6-F4** 总览页信息密度优化
  - 快捷入口卡从 4 个精简为 2 个主入口
  - 新增「展开更多入口」折叠按钮

- [x] **S6-F5** Badge 样式统一
  - 移除所有硬编码 `background-color`
  - 统一使用 `--md-*-container` 色盘变量

- [x] **S6-F6** 设置页新增「事件源管理」面板
  - 调用 `GET /api/event-sources` → 渲染事件源卡片列表
  - 每张卡片展示：名称 / 类型 / 实时支持状态
  - 「测试连接」按钮 → `POST /api/event-sources/{type}/test` → 展示结果

#### 后端任务

- [x] **S6-B1** `dismiss_suggestion()` 持久化实现
  - 在 `StrategySpec` 新增 `dismissed_suggestions: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)`
  - `dismiss_suggestion()` 时将 suggestion 的 `title` 添加到列表
  - `get_dashboard()` 时过滤已忽略的建议

- [x] **S6-B2** 偏差归因增加「滑点归因」维度 in `deviation_analysis_service.py`
  - 比较 `entry_price` 与 `expected_entry_price`（从 `signal_context` 获取）
  - 计算平均滑点 bp

- [x] **S6-B3** 偏差归因增加「换手率归因」维度 in `deviation_analysis_service.py`
  - 按 `turnover_rate` 高/低分组，比较两组收益差异

#### 验证任务

- [x] **S6-V1** 全链路 Smoke Test
  - 首页加载 → 策略管理 → 创建/编辑/删除策略 → 回测运行 → 模拟交易 → 偏差分析 → 优化建议

- [x] **S6-V2** 事件源面板正确展示已注册数据源
- [x] **S6-V3** AkShare 事件源「测试连接」返回 ok
- [x] **S6-V4** 前端所有页面的折叠/面包屑/Badge 样式一致
- [x] **S6-V5** 偏差分析中新增的 2 个归因维度正确计算并展示

---

### 任务依赖全景图

```mermaid
graph TD
    subgraph Sprint1["Sprint 1 — CRUD"]
        S1B1["S1-B1 update_strategy"]
        S1B2["S1-B2 delete_strategy"]
        S1B3["S1-B3 PUT API"] --> S1B1
        S1B4["S1-B4 DELETE API"] --> S1B2
        S1F2["S1-F2 Drawer HTML"]
        S1F3["S1-F3 Drawer JS"] --> S1F2
        S1F4["S1-F4 编辑/删除按钮"]
        S1F5["S1-F5 API 方法"] --> S1B3
        S1F5 --> S1B4
    end

    subgraph Sprint2["Sprint 2 — 种子"]
        S2B1["S2-B1 core_factor 字段"]
        S2B2["S2-B2 蓝图定义"] --> S2B1
        S2B3["S2-B3 compiler_payload"] --> S2B2
        S2B4["S2-B4 重构种子服务"] --> S2B3
        S2B5["S2-B5 迁移逻辑"] --> S2B4
    end

    subgraph Sprint3["Sprint 3 — AkShare"]
        S3B3["S3-B3 AkShare Provider"]
        S3B4["S3-B4 DataRouter"] --> S3B3
        S3B5["S3-B5 适配器重写"] --> S3B3
        S3B6["S3-B6 路由分支"] --> S3B4
    end

    subgraph Sprint4["Sprint 4 — 公式引擎"]
        S4B2["S4-B2 FormulaEngine"]
        S4B4["S4-B4 evaluate_entry"] --> S4B2
        S4B5["S4-B5 evaluate_exit"] --> S4B2
        S4B8["S4-B8 replay重构"] --> S4B5
        S4B9["S4-B9 backtest重构"] --> S4B8
    end

    Sprint1 --> Sprint2
    Sprint2 --> Sprint3
    Sprint3 --> Sprint4
    Sprint4 --> Sprint5["Sprint 5 — 模拟交易"]
    Sprint5 --> Sprint6["Sprint 6 — 收尾"]
```
