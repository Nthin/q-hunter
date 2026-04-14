# Q-Hunter 核心流程分析：不足、优化点与技术债

> 分析日期：2026-04-11
> 分析范围：内置策略库 → 策略组合编排 → 历史回测评估 → 模拟交易实测 → 收益追踪

---

## 一、内置策略库

### 1.1 现状

- 17 个内置策略（8 Hunt + 5 Avoid + 4 Experimental），13 个 enabled
- 统一 `StrategyProtocol.evaluate(ctx, symbol) -> StrategyResult` 接口
- 因子按需计算 + 单次运行缓存（`FactorCache`）

### 1.2 不足与技术债

| 编号  | 问题                                    | 位置                                                           | 严重度 | 说明                                                                      |
|-----|---------------------------------------|--------------------------------------------------------------|-----|-------------------------------------------------------------------------|
| S-1 | **策略 evaluate 异常被静默吞掉**               | `backtest_service.py:1639` / `paper_trading_service.py:1067` | 高   | 策略 evaluate 抛异常后仅 `continue`，无任何日志记录，无法区分"策略未触发"和"策略运行崩���"             |
| S-2 | **FactorContext 字段全部为 `Any` 类型**      | `factors/base.py:81-90`                                      | 中   | `daily_bars`、`minute_bars`、`northbound` 等均为 `Any`，丧失类型安全；上游传错类型不会被发现    |
| S-3 | **因子注册表无版本管理**                        | `factors/__init__.py`                                        | 中   | 因子计算逻辑变更后，历史回测结果不可重现；`strategy_fingerprints` 仅覆盖策略元数据+参数，不含因子版本         |
| S-4 | **4 个 Experimental 策略全部依赖 tick_data** | `registry.py:177-231`                                        | 低   | tick_data 数据源无接入计划，这些策略长期处于不可用状态                                        |
| S-5 | **策略间无互斥/协作机制**                       | `signal_aggregator.py`                                       | 中   | 同类 hunt 策略可能对同一标的重复评分（如 dragon_tiger + northbound_flow 同时触发），权重叠加可能过度拟合 |

---

## 二、策略组合编排

### 2.1 现状

- `StrategyGroupService` 提供完整 CRUD
- 支持 `triggered_relative` / `absolute_contribution` 两种权重模式
- `action_policy` 支持 open/add/reduce/exit 四档阈值 + `time_stop_days`
- `avoid_policy` 支持 `block_only` / `force_exit`

### 2.2 不足与技术债

| 编号  | 问题                          | 位置                                  | 严重度 | 说明                                                                                                                                                 |
|-----|-----------------------------|-------------------------------------|-----|----------------------------------------------------------------------------------------------------------------------------------------------------|
| G-1 | **重复检测性能差**                 | `strategy_group_service.py:223-278` | 中   | `_check_duplicate_group` 全表扫描 `strategy_groups` + 逐组查成员，N 组 × M 成员 = O(N×M) 查询；组数增多后明显拖慢创建                                                         |
| G-2 | **策略组无版本/快照历史**             | `strategy_groups` 表                 | 中   | 修改策略组参数后，之前基于旧参数的回测结果关联的 group_snapshot 是运行时冻结的，但组级别没有变更审计日志                                                                                       |
| G-3 | **universe 过滤规则硬编码**        | `backtest_service.py:1091-1099`     | 中   | ST 排除、板块过滤逻辑分散在 `BacktestEngine._get_coarse_candidates` 和 `PaperTradingService._get_coarse_candidates` 中重复实现且硬编码，策略组的 `selection_filters` 字段实际未被消费 |
| G-4 | **cooldown_days 字段定义了但未实现** | `models.py:66` + 回测/模拟盘服务           | 中   | `StrategyGroup.cooldown_days` 有默认值和校验，但回测和模拟盘执行逻辑中均未用该字段做冷却期过滤                                                                                     |
| G-5 | **risk_budget 字段定义了但未实现**   | `models.py:62`                      | 中   | `StrategyGroup.risk_budget` 为 JSON 字段，但无任何消费代码，仅在快照构建中透传                                                                                           |

---

## 三、历史回测评估

### 3.1 现状

- 完整日级 bar-by-bar 回测引擎，支持多策略聚合评估
- 进程池异步执行 (`ProcessPoolExecutor`)，支持断点恢复
- 预加载日线 + 日期索引加速，分钟线按需加载
- 佣金/印花税/滑点模型，100 股整数倍约束

### 3.2 不足与技术债

| 编号  | 问题                             | 位置                              | 严重度 | 说明                                                                                                          |
|-----|--------------------------------|---------------------------------|-----|-------------------------------------------------------------------------------------------------------------|
| B-1 | **粗筛候选池固定截断 300 只**            | `backtest_service.py:1102`      | 高   | `_DEFAULT_COARSE_CANDIDATE_LIMIT = 300`，使用 SHA256 伪随机排序截断，导致回测结果高度依赖截断位置；当 universe 指定全市场时仍受此限制             |
| B-2 | **分钟线逐股票、逐交易日按需加载**            | `backtest_service.py:1579-1585` | 高   | 对每只候选股每个交易日单独调用 `baostock_provider.get_minute_bars`，无预加载/批量优化；300 只 × 250 天 = 75,000 次 provider 调用，严重拖慢回测速度 |
| B-3 | **Sharpe 计算未扣除无风险利率**          | `backtest_service.py:2019-2022` | 中   | `mean_r / std_r * sqrt(250)`，标准 Sharpe 应为 `(mean_r - rf) / std_r`，会系统性高估 Sharpe 比率                          |
| B-4 | **回测引擎直接耦合 `AkshareProvider`** | `backtest_service.py:159`       | 中   | `BacktestEngine.__init__` 硬编码 `self.provider = AkshareProvider()`，无法注入替代 provider（如回放历史数据或 mock），不利于回测可重现性  |
| B-5 | **回测进度写入器每次创建新 session**       | `backtest_service.py:119-147`   | 中   | `_RunProgressReporter.update` 每次调用都 `SessionLocal()` → commit → close，高频进度更新下 DB 连接池压力大                     |
| B-6 | **买入以收盘价执行且固定在 9:30**          | `backtest_service.py:1793`      | 低   | `entry_time` 固定 9:30 但用的是当日收盘价，语义不一致；真实场景应区分信号日和执行日（T+1 开盘买入）                                               |
| B-7 | **回测 buy/sell 未关联成对**          | `backtest_trades` 表             | 低   | buy 和 sell 是独立记录，无 `trade_pair_id` 关联，计算单笔持仓完整盈亏需要额外逻辑                                                      |
| B-8 | **缺少基准对比**                     | 回测汇总                            | 中   | 无沪深300/中证500等基准收益率对比，无法评估策略是否跑赢市场（alpha vs beta）                                                            |

---

## 四、模拟交易实测

### 4.1 现状

- 基于 `gmtrade_bridge` 外部执行，本地只做 tracking projection
- 完整订单生命周期：submitted → filled/rejected/bridge_error
- 支持每日执行 + 盘中执行（intraday）双模式
- 结构化拒单分类（6 类）与处置建议
- 自动重启恢复（回补缺失交易日）
- 止损自动暂停（`max_loss_budget`）

### 4.2 不足与技术债

| 编号  | 问题                                                             | 位置                                                                 | 严重度 | 说明                                                                                                 |
|-----|----------------------------------------------------------------|--------------------------------------------------------------------|-----|----------------------------------------------------------------------------------------------------|
| P-1 | **回测与模拟盘大量代码重复**                                               | `backtest_service.py` vs `paper_trading_service.py`                | 高   | 策略评估循环、因子上下文构建、板块统计计算、粗筛候选池等核心逻辑在两个文件中几乎完全重复（各 ~2000 行），任何策略评估逻辑变更都需同步两处                           |
| P-2 | **`_MINUTE_BAR_STRATEGIES` / `_SECTOR_DATA_STRATEGIES` 硬编码重复** | `backtest_service.py:51-60` + `paper_trading_service.py:335-346`   | 高   | 策略→数据依赖的映射硬编码在两处，且与 `registry.py` 中 `StrategyMeta.data_dependencies` 信息重复；新增策略需要改三处                |
| P-3 | **单 active 会话限制**                                              | `paper_trading_service.py:637-639`                                 | 中   | 系统全局仅允许一个 active 模拟盘会话，无法并行追踪多个策略组的模拟盘表现                                                           |
| P-4 | **bridge 不可用时卖出价格兜底链脆弱**                                       | `paper_trading_service.py:1830-1856`                               | 中   | `_get_sell_fallback_price` 依次尝试 avg_cost → prev_close → market_value/qty，极端情况下（新股/新持仓）可能全部失败导致无法卖出 |
| P-5 | **盘中执行依赖 pytdx 实时行情**                                          | `paper_trading_intraday.py` + `paper_trading_service.py:1666-1678` | 中   | 板块统计获取实时涨跌幅完全依赖 pytdx，pytdx 挂掉时板块策略整体失效；无降级路径                                                      |
| P-6 | **模拟盘每日执行逐股票拉日线**                                              | `paper_trading_service.py:990-997`                                 | 高   | 与回测不同，模拟盘 `execute_daily` 对 300 只候选股逐只调用 `get_daily_bars`，无预加载优化，每日执行耗时较长                          |
| P-7 | **idempotency_key 粒度不足**                                       | `paper_trading_service.py:77-79`                                   | 低   | `pt_{session_id}_{trade_date}_{symbol}_buy` 意味着同一天同一标的只允许一次买入，但盘中多次信号触发时无法区分                       |

---

## 五、收益追踪

### 5.1 现状

- 回测：`BacktestDailySnapshot` + `BacktestTrade`，汇总 total_return / annualized_return / max_drawdown / sharpe /
  win_rate
- 模拟盘：`PaperDailySnapshot` + `PaperTrade` + `PaperPosition`，日净值曲线
- `DecisionSnapshot` 记录每次决策的 hunt/avoid 信号详情，可关联 `linked_trade_id`

### 5.2 不足与技术债

| 编号  | 问题                                     | 位置                                 | 严重度 | 说明                                                                                                   |
|-----|----------------------------------------|------------------------------------|-----|------------------------------------------------------------------------------------------------------|
| T-1 | **模拟盘缺少汇总统计指标**                        | `PaperTradingSession` 模型           | 中   | 仅有 `total_return` 和 `max_drawdown`，缺少 Sharpe、win_rate、trade_count 等指标；只在 `close_session` 时计算，运行中无法查看 |
| T-2 | **模拟盘 drawdown 未逐日计算**                 | `paper_trading_service.py:2213`    | 中   | `PaperDailySnapshot.drawdown` 始终为 `None`，仅在 session 关闭时批量回溯计算 `max_drawdown`；运行期间前端无法展示回撤曲线          |
| T-3 | **回测 PnL 仅计算卖出交易**                     | `backtest_service.py:2024-2028`    | 中   | 持仓中的浮动盈亏未单独追踪；win_rate 仅基于已平仓交易，不含期末未平仓部分的潜在表现                                                       |
| T-4 | **模拟盘 PnL 依赖 `cost_basis_at_fill` 快照** | `paper_trading_service.py:265-301` | 低   | `derive_trade_pnl_from_snapshot` 仅对有快照的交易计算 PnL，历史无快照数据的交易 PnL 永远为 None                              |
| T-5 | **缺少策略级归因分析**                          | 全局                                 | 中   | 只有整体组级收益指标，无法拆解单个策略的贡献度、触发频率、胜率，难以评估哪个策略是 alpha 来源                                                   |
| T-6 | **缺少交易成本归因**                           | 全局                                 | 低   | 回测有佣金/印花税/滑点记录但无汇总；模拟盘无佣金追踪                                                                          |

---

## 六、横切面技术债

### 6.1 代码重复（最严重的系统性技术债）

**回测 vs 模拟盘共享核心逻辑重复度极高**，以下代码块在 `backtest_service.py` 和 `paper_trading_service.py`（以及
`paper_trading_intraday.py`）中几乎逐行重复：

| 重复模块                                                        | 约行数    | 涉及文件                                                              |
|-------------------------------------------------------------|--------|-------------------------------------------------------------------|
| 策略评估主循环（FactorContext 构建 → evaluate → aggregate）            | ~120 行 | backtest_service / paper_trading_service / paper_trading_intraday |
| 粗筛候选池逻辑                                                     | ~50 行  | backtest_service / paper_trading_service                          |
| `_materialize_frozen_group` / `_materialize_frozen_members` | ~40 行  | backtest_service / paper_trading_service                          |
| `_build_run_snapshots`                                      | ~70 行  | backtest_service / paper_trading_service                          |
| 板块统计预计算 `_compute_sector_stats`                             | ~80 行  | backtest_service / paper_trading_service                          |
| `_MINUTE_BAR_STRATEGIES` / `_SECTOR_DATA_STRATEGIES` 常量     | ~10 行  | backtest_service / paper_trading_service                          |

**风险**：策略评估逻辑修改（如新增数据依赖、改变聚合规则）必须同步 3 个文件，遗漏概率高。

**建议方向**：提取 `StrategyEvaluationEngine` 共享核心，回测和模拟盘只负责数据喂入和执行差异。

### 6.2 数据 Provider 层

| 编号  | 问题                          | 说明                                                     |
|-----|-----------------------------|--------------------------------------------------------|
| D-1 | **Provider 无统一限速策略**        | AkShare 依赖内部 throttle，BaoStock 无限速，并发场景下可能触发上游封禁       |
| D-2 | **缓存一致性无保障**                | Redis 缓存无失效通知机制；日线缓存在交易日盘中被写入后，盘后收盘数据不会自动刷新            |
| D-3 | **`get_disk_cache()` 命名误导** | `cache.py:110` 函数名为 `get_disk_cache` 但实际已重构为纯 Redis 实现 |

### 6.3 数据库与并发

| 编号  | 问题                                | 说明                                                                                                        |
|-----|-----------------------------------|-----------------------------------------------------------------------------------------------------------|
| C-1 | **回测进程池 spawn 模式下 DB session 管理** | `ProcessPoolExecutor` 用 spawn 模式，子进程需重新初始化 engine；当前 `SessionLocal()` 依赖模块级 engine 初始化顺序                  |
| C-2 | **status 字段均为字符串**                | `BacktestRun.status`、`PaperTradingSession.status`、`PaperTrade.order_status` 均为 `String(32)`，无枚举约束，依赖代码正确性 |
| C-3 | **级联删除手动实现**                      | `strategy_group_service.py:411-487` 删除策略组时手动逐表 delete 6+ 个关联表，脆弱且新增表时容易遗漏                                 |

### 6.4 配置与可观测性

| 编号  | 问题              | 说明                                                                    |
|-----|-----------------|-----------------------------------------------------------------------|
| O-1 | **交易约束常量散落硬编码** | 佣金率、印花税率、滑点等在 `backtest_service.py` 头部硬编码，模拟盘执行不复用这些常量                |
| O-2 | **缺少结构化指标输出**   | 无 Prometheus/OpenTelemetry 埋点，无法监控策略评估耗时、provider 调用成功率、缓存命中率等关键运行时指标 |

---

## 七、优先级建议

### P0 — 直接影响正确性

- **S-1**：策略异常静默吞掉 → 至少加 warning 日志
- **B-3**：Sharpe 未扣无风险利率 → 修正公式

### P1 — 影响可维护性与扩展性

- **P-1/P-2**：核心评估逻辑重复 → 提取共享引擎（最高 ROI 的重构）
- **G-3**：粗筛候选池逻辑统一 → 消除回测/模拟盘重复 + 消费 `selection_filters`
- **G-4/G-5**：`cooldown_days` / `risk_budget` → 要么实现要么移除死代码

### P2 — 影响性能与体验

- **B-2/P-6**：分钟线/日线逐只加载 → 批量预加载
- **B-1**：300 只截断 → 基于流动性/成交额的动态筛选
- **T-2/T-5**：模拟盘运行期间指标与策略归因

### P3 — 长期质量提升

- **B-8**：基准对比
- **S-3**：因子版本追踪
- **O-2**：运行时可观测性
