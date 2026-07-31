# Q Hunter 系统重构 - 架构设计

> 本文档定义重构后系统的整体架构、核心概念和数据模型。
>
> 最后更新：2026-05-08（在 2026-05-07 基线上完成三项正文整改：① backtest 全链路从架构主链中正式移除，相关章节正文删除而非
> banner 标注；② `northbound_flow` / `index_rebalance` 因数据源长期不可用，降级为 EXPERIMENTAL，不再以 ENABLED 占用组合权重；③
`tail_execution_continuation` 升级为盘中 14:50~14:55 专属窗口策略，PRD "14:50~14:55 自动限价挂单" 语义落地，详见顶部"止血公告
> 3"）。当日追加：§13.2 新增"事实信号贡献"列（差距报告 §3.2 落地），与新增 `docs/q_hunter/README.md` 一起把 5 份 LLM
> 灵感稿、架构文档、运行事实三层收敛到统一对照表。
>
> 本文档为当前运行架构的**唯一权威视图**。历史 Phase B-4 ~ B-12 的实施细节（拆分过程、验证记录、一次性清理 SQL 等）此前存放在
`docs/common/phases.md`，该文件已下线；其中对"当前系统长期语义"仍有价值的要点已收敛到本文件 3.1 节"Phase A / 任务 #x
> 已落地"要点段、5.2 节 ER 图、14.2 / 14.3 核心故事线优化点清单等位置。

> ℹ️ **【系统范围说明：Backtest 全链路已下线，本文档不再包含回测设计】**
>
> Phase 2 起 backtest 已从代码中删除，**未来不会再加回测功能**：`app/api/backtest.py` / `app/schemas/backtest.py` /
`app/services/backtest_service.py` / `app/services/backtest_runtime.py` 均已删除；`app/db/models.py` 不再包含
`BacktestRun` / `BacktestTrade` / `BacktestDailySnapshot`；`grep -rn backtest app/` 命中数为 0；`tests/` 下也无回测相关测试。
>
> 系统主链已从原 5 步（内置策略库 → 策略组合编排 → 历史回测评估 → 模拟交易实测 → 收益追踪）收敛为 **4 步：内置策略库 →
策略组合编排 → 模拟交易实测 → 收益追踪**。如有"在历史交易日序列上重放策略"的零星需求，可在脚本层复用
`paper_trading_daily.execute_daily(session_id, trade_date)` 手工驱动，不作为架构主链 contract。
>
> 本文档此前的"5.2 `backtest_run` / `backtest_trade` / `backtest_daily_snapshot` ER 图"、原"9.0 回测内核与查询预算"中"
> 回放内核 / 缺数处理 / 1m bar-by-bar"段落、原"9.1 回测数据流"整节、原"14.3 历史回测评估"整节已正式删除；目录树、术语表、核心架构
> ASCII 图、5.3 / 5.4 / 9.x Run Input Manifest 中对 `backtest_run` / `backtest_trade` 的引用同步清理；9.0 节保留并改名为"
> 查询预算与候选池粗筛 Contract"（仅保留对 paper_trading 仍有效的部分）；删除 9.1 后将 9.2 / 9.3 / 9.4 / 9.5 顺势改名为 9.1 /
> 9.2 / 9.3 / 9.4。

> ℹ️ **【`northbound_flow` / `index_rebalance` 当前为 EXPERIMENTAL】**
>
> 这两个 hunt 策略 **当前在 qh 环境不可用**，已在 `app/domain/strategies/registry.py` 中将 `status` 由 `ENABLED` 改为
`EXPERIMENTAL`，因此：
>
> - 不会再被 `paper_trading_daily._step_load_strategies` / `paper_trading_intraday._load_intraday_strategies` 加载；
> - 即使在策略组 `members` 中残留，也会被自动跳过，**不再占用组合权重**；
> - `signal_aggregator` 不会收到这两个策略的结果（视同未注册）。
>
> **下架原因**：
>
> - `northbound_flow`：AkShare `stock_hsgt_hold_stock_em` 长期返回 2024-08-16 历史快照，provider 7 天 `lag_days`
    阈值始终触发降级 → 因子链 `northbound_flow` 100% 返回 `MISSING_DATA`；详见 `data-source-registry.md` 二节运行期隐形缺失清单；
> - `index_rebalance`：缺稳定的指数调仓事件源，仅有"当前成分快照"无法生成 diff 事件 → 因子 `index_rebalance_score` 100% 为
    0，策略 100% `not_triggered`。
>
> **历史影响**：本次整改前，这两个策略以 `ENABLED` 形态进入 `group-recommendations.md` 推荐的"激进 / 均衡 / 保守"
> 三组，并占据较高权重；实际"missing_data 不入分母 / not_triggered 0 分入分母"导致组合得分被噪声分母稀释。下架后：
>
> - 第 6.1 节"Hunt 策略（11 个）" 中这两个保留为登记可见，但不再算入"enabled"；
> - 第 13.2 节当前 enabled 数量从 13 → **11**；
> - `group-recommendations.md` 顶部已加 banner，三组 JSON 入参中两策略 member 已置 `enabled: false`。
>
> **恢复条件**：
>
> - `northbound_flow`：AkShare 主链恢复实时快照，**或** 接入雪球 / 东财 / 港交所替代源（替代源评估为"待启动"路线项），并通过
    `northbound` lane 7 天 lag 阈值；
> - `index_rebalance`：接入指数调仓事件源（成分 diff 公告解析或交易所定期发布），并能产出 `index_rebalance_score > 0` 的非零分布；
> - 满足任一恢复条件后，再将 `status` 改回 `StrategyStatus.ENABLED`，并把 banner 从本文件移除。

> ℹ️ **【止血公告 3：`tail_execution_continuation` 升级为盘中 14:50~14:55 专属窗口策略 / 2026-05-08】**
>
> 整改前：`tail_execution_continuation` 在 `StrategyMeta` 中标注 `intraday_executable=False`，仅在 `paper_trading_daily`
> 流程（收盘 15:05 后）评估；PRD 明确要求的 "14:50~14:55 自动限价挂单" 语义长期未实现 —— 系统永远捕捉不到当日尾盘机会，只能博次日延续（详见
`docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md` 2.2 节）。
>
> 整改内容：
>
> 1. `StrategyMeta` 新增两个字段：
     >
- `intraday_windows: tuple[tuple[str,str], ...]`：策略专属盘中触发窗口（HH:MM-HH:MM），非空时覆盖
  `group.execution_constraints.entry_time_window` 对该策略的约束。仅 OPEN / ADD 受此窗口约束，EXIT / REDUCE
  不受约束（风控不能被窗口阻塞）。
>    - `execute_in_daily_flow: bool = True`：是否在 daily 流程评估；`False` 时 daily 流程跳过该策略，避免 intraday 已触发后
       daily 再触发导致重复下单。
> 2. `FactorContext` 新增 `now: datetime | None`：盘中 wall-clock 透传给因子上下文，策略 evaluate 内部做自 gate（窗口外返回
     `NOT_TRIGGERED`，不进入 aggregator 的 triggered_hunts）。
> 3. `tail_execution_continuation` 注解：`intraday_executable=True` + `intraday_required_lanes=("minute_bars",)` +
     `intraday_windows=(("14:50","14:55"),)` + `execute_in_daily_flow=False`；`holding_period` 从 `"intraday"` 改为
     `"2-5d"` 以匹配 PRD T+1~T+5 延续语义。
> 4. `paper_trading_intraday._execute_intraday_impl`：派发 OPEN / ADD 前新增 `_is_strategy_open_dispatch_allowed(...)`
     判定，优先读 `trigger_code` 对应 meta 的 `intraday_windows`；为空则回退 group 级 `entry_time_window`（与旧行为完全等价）。
> 5. `paper_trading_daily._step_load_strategies`：`execute_in_daily_flow=False` 的策略被明确排除，并记录
     `paper daily skip intraday-only strategies` 日志。
>
> **物理前提**：`tail_execution_continuation` 的 `intraday_required_lanes=("minute_bars",)`，`_load_intraday_strategies`
> 会在 `settings.pytdx_enabled=False` 时自动跳过本策略以保证 minute_bars 物理可用性。若部署环境 pytdx 未启用，策略维持"
> 不加载"状态，不会产生误触发。
>
> **阈值说明**：14:50 tick 时 minute_bars (freq=5) 实际只覆盖到 14:45~14:50 区间，`tail_volume_ratio` 分母是"
> 到当前时刻的全日累计量"而非"完整全日量"；当前默认阈值（`tail_vol_threshold=0.35` / `dev_vwap_min=0.005`）沿用 legacy，已在
`group-recommendations.md` 三组 JSON 的 `params_override` 中给出差异化覆盖。

## 1. 系统定位

一句话描述：**基于 A 股量化交易微观特征的反向策略评估与模拟交易系统**。

系统不是一个通用量化交易平台，而是围绕以下核心故事线运行：

```
内置策略库 → 策略组合编排 → 模拟交易实测 → 收益追踪
```

- **不支持**用户自定义策略（初期），仅提供内置策略
- **不支持**实盘交易，仅支持模拟交易（通过 gmtrade_bridge）
- **不支持**历史回测：Phase 2 起 backtest 全链路已下线，未来不会再加回测功能（详见顶部"系统范围说明"）
- **不做全量行情同步**，按需从外部 API 查询；分钟线由 GM Provider 前置获取，失败后回退 pytdx / BaoStock，并落到
  TimescaleDB `minute_bars`，由 scheduler 预下载热点数据。2026-05-11 qh 现网补充校准：盘中候选池批量快照预取已切到新浪/腾讯
  HTTP，
  PyTDX 保留为单标的快照兜底与分钟线回退；其批量 quote / 流通股本预取不再作为盘中执行硬依赖。

---

## 2. 术语对照表

| 系统术语                     | 量化专业术语                            | 说明                                     |
|--------------------------|-----------------------------------|----------------------------------------|
| **因子 (Factor)**          | Alpha Factor / Risk Factor        | 可复用的量化计算单元，如量比(VR)、VWAP偏离度、主动买卖比(ABR)等 |
| **策略 (Strategy)**        | Trading Strategy / Signal Model   | 基于一组因子的触发条件，产生买入/卖出信号的完整规则集            |
| **Hunt 策略**              | Alpha-seeking Strategy            | 追踪获利型策略，识别市场机会并产生交易信号                  |
| **Avoid 策略**             | Risk Filter / Guard               | 风险规避型策略，作为硬过滤器阻止在危险条件下开仓               |
| **策略组 (Strategy Group)** | Strategy Portfolio / Ensemble     | 多个策略的组合，avoid 作为前置过滤，hunt 加权评分后决策      |
| **信号 (Signal)**          | Trading Signal                    | 因子达到阈值后策略产生的买/卖/持有建议                   |
| **模拟交易 (Paper Trading)** | Paper Trading / Simulated Trading | 在模拟环境中实时运行策略组，追踪虚拟持仓和盈亏                |
| **标的池 (Universe)**       | Stock Universe                    | 策略扫描的股票范围，默认沪深主板（排除创业板等）               |
| **持仓周期 (Horizon)**       | Holding Period                    | 策略预期的持仓时间范围                            |

---

## 3. 核心架构

```
┌─────────────────────────────────────────────────────────────┐
│                        REST API Layer                        │
│  策略查询 │ 策略组管理 │ 模拟交易管理                        │
└─────────┬───────────┬───────────────────────────────────────┘
          │           │
┌─────────▼───────────▼───────────────────────────────────────┐
│                      Service Layer                           │
│  StrategyGroupService │ PaperTradingService                  │
└─────────┬─────────────┬──────────────────────────────────────┘
          │             │
┌─────────▼─────────────▼──────────────────────────────────────┐
│                      Domain Layer                             │
│  ┌──────────────┐  ┌──────────────┐  ┌─────────────────┐     │
│  │ Strategy     │  │ Factor       │  │ Signal           │     │
│  │ Registry     │  │ Engine       │  │ Aggregator       │     │
│  │ (17 built-in)│  │ (计算因子值) │  │ (avoid过滤+hunt │     │
│  │              │  │              │  │  加权评分)       │     │
│  └──────────────┘  └──────┬───────┘  └─────────────────┘     │
│                           │                                   │
└───────────────────────────┼───────────────────────────────────┘
                            │
┌───────────────────────────▼───────────────────────────────────┐
│                      Data Layer                                │
│  ┌────────────────┐  ┌────────────────┐  ┌────────────────┐   │
│  │ AkShare        │  │ BaoStock       │  │ Cninfo         │   │
│  │ Provider       │  │ Provider       │  │ Provider       │   │
│  │ (日线+北向+龙虎│  │ (分钟线历史回退│  │ (巨潮公告API) │   │
│  │ 榜+指数成分+A股│  │ +行业分类主路径)│  │                │   │
│  │ 列表+THS低频增强；│               │  │                │   │
│  │ 不稳定源短熔断) │               │  │                │   │
│  └────────────────┘  └────────────────┘  └────────────────┘   │
│  ┌────────────────┐  ┌────────────────┐  ┌────────────────┐   │
│  │ Event          │  │ LLM Scorer     │  │ iTick          │   │
│  │ Provider       │  │ (OpenAI兼容)   │  │ Provider       │   │
│  │ (分类+评分引擎)│  │ (事件精判+冻结)│  │ (L2盘口,预留)  │   │
│  └────────────────┘  └────────────────┘  └────────────────┘   │
│  ┌────────────────┐  ┌──────────────────────────────────────┐  │
│  │ PyTDX          │  │ RealtimeMarket DataProvider          │  │
│  │ Provider       │  │ (bridge `/quotes/snapshot`→PyTDX 聚合)│  │
│  │ (实时快照补齐+分│  │                                      │  │
│  │ 批量预取)      │  │                                      │  │
│  └────────────────┘  └──────────────────────────────────────┘  │
│                                                                │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │              Abstract DataProvider Interface              │  │
│  └──────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────┘
                            │
                    ┌───────▼───────┐
                    │ gmtrade_bridge │  (模拟交易执行，保留现有实现)
                    └───────────────┘
```

---

### 3.1 2026-04 Phase A：Universe 与候选池执行架构

- **模拟盘采用两层候选池**：业务 universe 为沪深主板全量；盘中执行只消费 `execution candidates ∪ 当前持仓`。Phase A 的
  `execution_prefilter` 已落地：按组使用最近 10 个交易日的换手率 / 成交额做流动性预筛，`execution_candidate_count` 不再固定等于
  `base_coarse_count`；仅当 `daily_bars` 缺表、空表或查询异常时，才自动降级为 `selection_filters_only`。
- **候选池统计接口已上线**：
    - `GET /market-universe/base-snapshot`
    - `GET /strategy-groups/candidate-summary`
    - `GET /strategy-groups/{group_id}/execution-candidates/preview`
- **前端已同步接线**：策略组页展示
  `base_coarse_count / execution_candidate_count / runtime_candidate_count`；策略组详情抽屉展示执行候选与持仓补入明细；模拟盘详情展示
  runtime candidate 摘要。
- **Phase A 性能保护**：`StrategyGroupService` 对股票列表 provider 结果增加 300 秒进程内缓存，减少候选统计与前端重复查询时的外部源压力；持仓相关
  `runtime_candidate_count` 仍按请求实时合成，避免缓存造成盘中持仓口径滞后。
- **THS / AkShare 低频增强已接入**：`AkshareProvider` facade 下 `provider.security_master` 提供主营业务 / 股东高管变动 /
  盈利预测能力，`provider.sector` 提供 THS 概念板块映射；`EventDataProvider`
  会把主营业务上下文拼入评分文本，并把股东/高管/盈利预测转成 symbol 级事件进入 `build_symbol_event_view()`；
  `resolve_symbol_sector_data()`
  以 THS 概念板块优先、BaoStock 行业分类兜底生成 `sector_data`。本轮未接入全球资讯。
- **日线持久化链路已补齐**：`app/db/engine.py:init_db()` 会自动创建 `daily_bars`；
  `AkshareProvider().bars.get_daily_bars()`（`BarsProvider.get_daily_bars`）
  在命中内存缓存、Redis 缓存、Sina 源或 GM fallback 成功返回日线后，都会将同一份 DataFrame upsert 到 Postgres。Redis
  继续承担缓存职责，`execution_prefilter` 与候选摘要统一读取 `daily_bars` 作为持久化数据源。
- **AkShare provider 拆分完成（2026-05-06）**：原 3586 行 “上帝类” `AkshareProvider` 拆为 1 base + 4 sub-provider 联合
  facade。调用方仍以 `AkshareProvider()` 实例化，但访问路径改走子属性 `provider.bars` / `provider.market_flow` /
  `provider.security_master` / `provider.sector`；facade 内 4 个 sub-provider 共享 `_ProviderCache`、熔断器与 HTTP
  helper。所有方法签名 / 返回结构 / 缓存 key / TTL 与拆分前一致，provider 能力范围未变。
- **PaperTradingService 拆分完成（2026-05-07）**：原 ~3670 行 `PaperTradingService` 上帝类按职责域拆为 1 base + 6
  sub-service（`lifecycle` / `candidates` / `reconciler` / `orders` / `snapshot` / `daily`）+ `paper_trading_helpers`
  模块；facade 重写为 ~130 行。调用方实例化方式不变（`PaperTradingService(db)`），所有方法访问改走子属性：
  `svc.lifecycle.create_session(...)` / `svc.daily.execute_daily(...)` / `svc.daily.execute_intraday(...)` /
  `svc.reconciler.sync_positions(...)` / `svc.reconciler.reconcile_orders(...)` /
  `svc.candidates.warmup_enabled_group_candidate_snapshots(...)` / `svc.orders.place_buy_order(...)` 等。Sub-service 通过
  `self._service` back-ref 共享 `db / bridge / provider / registry` 与跨域调用；`_execute_daily_impl` 顺手拆为 7 个
  `_step_xxx` 子方法（止损检查 / 候选载入 / 市场预加载 / 信号评估 / time_stop / 卖出 / 买入 / 收尾）。所有方法签名 /
  返回结构 / 缓存 key / 熔断器与拆分前一致；4 个调用方（`api/paper_trading.py` / `paper_trading_scheduler.py` /
  `paper_trading_intraday.py` / `cache_warmup_service.py`）共 ~70 处零兼容 shim 全量迁移。
- **Phase B-16：PaperTradingService sub-service 分层契约（差距报告 3.4 止血，2026-05-08 落地）**：此前 8 个 sub-service 通过
  `self._service.<sub>` 互访无方向约束、也无白名单，调用图演化成网状，难以理解与回归。本期将所有 sub-service 按实际观察到的调用图冻结为
  **4 层架构**（变更只是契约落地，既有行为零改动）：
    - **L0 foundation（基础设施）**：`LifecycleService` / `CandidatePoolService` —— 只读 facade 共享资源（`db` / `bridge` /
      `provider` / `registry` / 懒加载 provider），`ALLOWED_CROSS_CALLS=frozenset()`，不得调用任何其它 sub-service。
    - **L1 atomic（原子操作）**：`OrderReconcilerService` / `OrderPlacementService` / `DecisionSnapshotService` /
      `AttributionService` —— 单笔操作；允许调用 L0 与白名单内的同层 peer（`orders ↔ reconciler`
      是唯一的同层双向边：卖单阻塞 + PnL 回填；`attribution` 被 `orders` / `reconciler` 反向调用且自身
      `ALLOWED_CROSS_CALLS=frozenset()`）。
    - **L2 workflow（流程编排）**：`DailyRunService` —— daily / intraday 主循环 orchestrator，可调所有 L0 + L1 sub-service，*
      *但不**调 L3 / `attribution`（归因由 `orders` 在落库时被动触发）。
    - **L3 readonly（只读报表）**：`ComparisonService` —— 只读 DB，不写入、不调任何其它 sub-service。
    - 实现要点：
        - `paper_trading_base.py` 新增 `SERVICE_LAYER` + `ALLOWED_CROSS_CALLS` 两个类属性 + `SubServiceContract`
          值对象 + 模块级 `SUB_SERVICE_CONTRACTS` 登记表；`BasePaperSubService.__init_subclass__` 在子类定义时校验
          `SERVICE_LAYER` 合法性与 `ALLOWED_CROSS_CALLS` 仅含已知 sub-service 名，并把每个子类登记到
          `SUB_SERVICE_CONTRACTS`。
        - `SubServiceContract.may_call(target_layer)` 实现层级方向规则：L0 不可调任何 sub-service；L1 可调 L0 + 同层
          peer；L2 可调 L0 + L1 + 同层；L3 只可调 L0（当前未使用）。
        - 8 个 sub-service 全部显式标注 `SERVICE_LAYER` + `ALLOWED_CROSS_CALLS`，枚举如下：`lifecycle=∅` /
          `candidates=∅` / `reconciler={lifecycle, orders, attribution}` / `orders={reconciler, attribution}` /
          `snapshot={reconciler, orders}` / `daily={lifecycle, candidates, reconciler, orders, snapshot}` /
          `comparison=∅` / `attribution=∅`。
    - 静态校验：新增 `tests/test_paper_service_layering.py`（18 例）用 `ast` 扫描 8 个 sub-service 源码，逐处
      `self._service.<attr>` 访问校验白名单 + 层级方向 +
      白名单无冗余；同时冻结层级分布与跨域边集，防止未来无声扩散。新增跨域调用的同步点：(a) 对应 service 的
      `ALLOWED_CROSS_CALLS`；(b) 若新增 sub-service，补 `KNOWN_SUB_SERVICE_ATTRS` + `PaperTradingService.__init__`；(c)
      `tests/test_paper_service_layering.py::EXPECTED_*`。
    - 外部契约不变：API / scheduler / intraday 等调用方继续用 `svc.lifecycle.x` / `svc.daily.x` / `svc.comparison.x`
      访问；facade `PaperTradingService(db)` 实例化路径与全部 public 方法签名零变更。
- **任务 #6 模拟盘策略级收益归因 + 多策略组对比（2026-05-07）已落地**：facade 新增 `svc.comparison`（
  `paper_trading_comparison.py`，~530 行）与 `svc.attribution`（`paper_trading_attribution.py`，~440 行）两个 sub-service。
  `svc.comparison.compare_sessions(session_ids, normalize='relative', include_closed=False)` 与 `compare_groups(...)`
  在共同期窗口对齐后输出 7 个 KPI（cumulative_return / annualized_return / max_drawdown / current_drawdown / sharpe /
  win_day_rate / calmar），默认 `relative` 归一化（`portfolio_value / baseline_equity`，`baseline_equity<=0` fallback
  `initial_cash`，再为 0 → warnings + 绝对值），closed session 默认排除并写入 `excluded_session_ids`。归因方法学 =
  score_weighted：从 `DecisionSnapshot.hunt_signals` 取 `status='ok' && score>0` 的策略按 score 占比加权分摊到新表
  `paper_trade_attribution`（trade_id × strategy_code 唯一约束）；buy 路径直接读 hunt_signals，sell 路径 FIFO 沿用同 symbol
  上一笔 buy 的权重；任何分支拿不到信号 → 单条 `strategy_code='unattributed'` weight=1.0。归因写入接在
  `OrderPlacementService.place_buy_order` / `place_sell_order` commit 之后与
  `OrderReconcilerService.apply_trade_pnl_if_possible` 之内，service 内部 try/except + logger.warning，**不**阻塞主交易链路。新增
  5 个 API 端点：`GET /comparison/sessions`、`GET /comparison/groups`、`GET /sessions/{id}/strategy-attribution`、
  `GET /sessions/{id}/strategy-attribution/daily`、`GET /sessions/{id}/trades?strategy_code=`；前端新增顶级「多组对比」页 +
  session 详情抽屉「策略归因」tab，B → A 形成下钻闭环。
- **任务 #8 盘中可执行性下沉到 StrategyMeta（2026-05-07）已落地**：`StrategyMeta` 新增 `intraday_executable: bool` 与
  `intraday_required_lanes: tuple[str, ...]` 字段（合法 lane：`minute_bars` / `events` / `northbound` / `dragon_tiger` /
  `sector_data`）；17 个内置策略元数据全部显式标注。`paper_trading_intraday.py` 删除 6 个 module-level set（
  `_BASE_INTRADAY_STRATEGIES` / `_EXTENDED` / `_EVENT` / `_NORTHBOUND` / `_DRAGON_TIGER` / `_SECTOR`），
  `_load_intraday_strategies` 改由 `meta.intraday_executable` + `intraday_required_lanes` + `pytdx_enabled` 驱动，
  `_drop_strategies_for_disabled_lanes` 与 4 处 `need_xxx` 数据加载判定改用 `strategy_runtime` 新增的
  `intraday_strategies_need_lane(...)` / `collect_intraday_strategies_blocked_by_disabled_lanes(...)` /
  `filter_intraday_executable_strategy_codes(...)` 三个 helper。daily 主流程 / `paper_trading_lifecycle.create_session` /
  IntradayLoadGuard 语义全部不变；新增策略未来仅需在 `registry.py` 标注 2 个字段即可参与盘中执行。`index_rebalance` 从「按
  northbound drop + 顺带拉 events」统一为 `intraday_required_lanes=("northbound","events")`，事实更严格但功能等价。
- **任务 #9 execution_prefilter 规则脱离 group_id 硬编码（2026-05-07）已落地**：`app/services/execution_prefilter.py` 删除
  `_GROUP_RULES` 字典；新增 `DEFAULT_EXECUTION_PREFILTER_RULES`（≈ 旧 group_id=2 阈值）+ `EXECUTION_PREFILTER_RULES_KEY` +
  `resolve_execution_prefilter_rules(selection_filters)`；`build_phase_a_execution_candidates` 增加
  `selection_filters: dict | None` 与 `rules: dict | None` 两个 keyword 参数（优先级
  `rules > selection_filters > DEFAULT`），`group_id` 仅作 diagnostic。规则源切到策略组的
  `selection_filters.execution_prefilter`（推荐子键写法 + 顶层兼容写法）；越界 / 类型不合法静默回退默认。
  `build_selection_filter_hash` 把生效阈值显式写入 `execution_prefilter.thresholds` 子节，
  `_CANDIDATE_FINGERPRINT_VERSION` 升级 v2 → v3（`phase_a_v3_rule_aware_10d_liquidity`），保证不同阈值的策略组拿到独立快照。
  `daily_bars` 表缺失错误匹配兼容 PostgreSQL / SQLite / MySQL 三种 backend。
- **任务 #10 统一 IntradayCache + 短熔断 / 降级装饰链（2026-05-07）已落地**：新增 `app/services/intraday_cache.py`（340 行）提供
  `IntradayLaneCache[T]`（单 lane 单 trade_date TTL cache，支持 `ttl_seconds=None` 一日有效）+ `IntradayLaneShortCircuit`
  （lane 级短熔断，默认 3 fail 触发 / 60s 冷却 / 单次 record_success 复位）+ `intraday_lane_call(...)`（cache →
  lane_enabled → short_circuit → fetch → exception / timeout / empty fallback 装饰链，统一返回
  `IntradayLaneResult(value, source, provider_timed_out)`）+ `IntradayLaneRegistry`（lane 名 → cache + short-circuit
  单例 + reset_all）。`paper_trading_intraday.py` **4 处 fetch 业务路径直改为 `intraday_lane_call(...)`** 调用，每处 fetch
  闭包仅返回成功值或 `None`（None = 触发 record_failure + stale fallback）；4 个 module-level dict cache（`_event_cache` /
  `_northbound_cache` / `_dragon_tiger_cache` / `_sector_cache`）与 4 个 compat wrapper 类（`_EventCacheCompat`
  等）已彻底删除（同日后续整改）；北向 `ProviderStatus.MISSING_DATA` 由 fetch 闭包显式返回 `{}` 视为成功写空 dict 缓存（不计
  short-circuit 失败）。`IntradayLoadGuard` / `_provider_result_timed_out` / `_is_provider_timeout_error` 不变，作为
  `intraday_lane_call(lane_enabled=..., is_timeout_result=..., is_timeout_exception=...)` 的输入；
  `_symbol_event_view_cache`（symbol-level secondary cache）保留，仅在 events lane `source=='fresh'` 时联动清理。
- **任务 #11 决策快照 retention 任务（2026-05-07）已落地**：
  `DecisionSnapshotService.purge_expired_decision_snapshots(*, retention_days=None, batch_size=None, keep_linked=None, now=None)`
  按 `settings.decision_snapshot_retention_days`（默认 90 天）批量分页删除过期 `DecisionSnapshot`，分批以
  `settings.decision_snapshot_retention_batch_size`（默认 5000）减少长事务持锁；默认 `keep_linked=True` 保留已 link 到
  `PaperTrade` 的快照（attribution 反查链路完整性）。`paper_trading_scheduler` 在每个交易日盘前 09:20 前一次性调度
  `_run_decision_snapshot_retention(trade_date)`，独立 SessionLocal + try/except 不阻塞主 tick。
  `retention_days <= 0 → status=disabled`；mid-flight 失败 → rollback + status=error + partial 计数，下次再跑可继续。
  `DecisionSnapshot` 表结构 / 索引 / TimescaleDB hypertable 配置不变；retention 仅做 DML（DELETE）。新增 settings：
  `decision_snapshot_retention_days` / `decision_snapshot_retention_batch_size` /
  `decision_snapshot_retention_keep_linked`。**首次手工清理（2026-05-07）**：在 qh 远端 `q_hunter_app` 容器内 `docker exec`
  调 `purge_expired_decision_snapshots(...)` 两次：默认 90d 路径（deleted=0 / cutoff 2026-02-06 / 0 batches，确认线路
  work）+ 演练 30d / batch_size=300（deleted=899 / 3 batches / 154ms，全部为 unlinked stale 决策快照）；线上行数 514470 →
  513571，最早 `decision_time` 推进到 2026-04-08，30d / 90d cutoff 之外均为 0；后续 scheduler 每日盘前增量删除即可，无长
  DELETE 风险。
- **任务 #7 拒单自动重试（2026-05-07）已落地**：`classify_trade_submission_result` 已把 broker 瞬时失败（rate_limited /
  network_error）标成 `recommended_action=retry_later`、bridge 不确定（unknown / bridge_error）标成 `submission_unknown` /
  `bridge_error`，但此前无代码消费。本期在 `OrderReconcilerService` 新增
  `retry_rejected_orders(session_id, trade_date, *, now)` 在 intraday tick 内按 60s/180s/540s 指数退避自动重试
  `retry_later` 与 `submission_unknown` trade（最多 `RETRY_MAX_ATTEMPTS=3` 次）；`place_buy_order` / `place_sell_order` 增加
  keyword 参数 `retry_attempt: int = 0` + `parent_trade: PaperTrade | None = None`，retry 模式下用
  `make_retry_idempotency_key(parent_key + _retry{N})` 构造新 UNIQUE key，sell retry bypass
  `find_same_day_blocking_sell_trade`；`submission_unknown` 必须先经 `reconcile_orders` 反查 broker（
  `extra.reconcile_submission_unknown_last_at` 写入）才允许重试，避免重复下单竞态；父 trade 保留原 `order_status`
  （保留诊断可观测性），通过 `retry_terminated_by_child_trade_id` 让 `_counts_as_effective_order` /
  `_should_block_same_day_sell_retry` 把它"软排除"；达上限写入 `extra[retry_final_failed]=True`，下一轮跳过。调度入口仅在
  `_execute_intraday_impl`（紧跟 `reconcile_orders` + `sync_positions`）一处，外层 try/except 不阻塞主 tick；daily
  模式不重试，仍按现有 `reconcile_orders` 4h auto-close 兜底。零新增表 / 零新增字段（retry 元数据复用 `PaperTrade.extra`
  JSON），调用方全部 keyword-only 默认值，老调用方零改动。
- **任务 #12 `tail_execution_continuation` 升级为盘中 14:50~14:55 专属窗口策略（2026-05-08）已落地**：`StrategyMeta` 新增
  `intraday_windows: tuple[tuple[str, str], ...] = ()` 与 `execute_in_daily_flow: bool = True` 两个字段；
  `intraday_windows` 非空时覆盖组级 `execution_constraints.entry_time_window` 对该策略的 OPEN / ADD 派发约束（EXIT /
  REDUCE 不受约束，风控不能被窗口阻塞），`execute_in_daily_flow=False` 时 daily 主循环跳过该策略避免重复下单。
  `FactorContext` 新增 `now: datetime | None` 透传盘中 wall-clock，策略 `evaluate` 内部做自 gate（窗口外返回
  `NOT_TRIGGERED`，不进入 aggregator 的 triggered_hunts 参与归一化分母）。`tail_execution_continuation` 元数据改为
  `intraday_executable=True` + `intraday_required_lanes=("minute_bars",)` + `intraday_windows=(("14:50","14:55"),)` +
  `execute_in_daily_flow=False`，`holding_period` 从 `"intraday"` 改为 `"2-5d"` 匹配 PRD T+1~T+5 延续语义；PRD "14:50~14:
  55 自动限价挂单" 语义正式落地。`paper_trading_intraday._execute_intraday_impl` 派发 OPEN / ADD 前新增
  `_is_strategy_open_dispatch_allowed(...)` 判定（优先读 `trigger_code` 对应 meta 的 `intraday_windows`，为空则回退 group
  级 `entry_time_window`，与旧行为完全等价）；`paper_trading_daily._step_load_strategies` 明确排除
  `execute_in_daily_flow=False` 的策略并记录 `paper daily skip intraday-only strategies` 日志。物理前提：
  `intraday_required_lanes=("minute_bars",)` 意味着 `settings.pytdx_enabled=False` 时 `_load_intraday_strategies`
  自动跳过本策略（与 `hidden_accumulation` / `high_distribution_divergence` / `machine_oscillation_harvest`
  行为一致）。阈值说明：14:50 tick 时 minute_bars (freq=5) 实际只覆盖到 14:45~14:50 区间，`tail_volume_ratio` 分母是"
  到当前时刻的全日累计量"而非"完整全日量"；当前默认阈值（`tail_vol_threshold=0.35` / `dev_vwap_min=0.005`）沿用 legacy，已在
  `group-recommendations.md` 三组 JSON 的 `params_override` 中给出差异化覆盖。
- **策略组候选快照已成为执行边界**：`strategy_group_candidate_snapshot` 按 `group_id + trade_date` 保存每组日级候选摘要与
  `candidate_symbols`，`selection_filter_hash` 当前字段名保留，但实际语义是候选集 fingerprint：覆盖 `selection_filters`、
  `universe_scope` 以及 Phase A `execution_prefilter` 规则版本/参数（fingerprint version 当前为
  `phase_a_v3_rule_aware_10d_liquidity`，Phase B-9 升级，把生效阈值显式写入指纹载荷以隔离不同策略组规则；
  v2 / v1 历史快照在下次 warmup 前不会被读取）。当前同一 group/date 仍只有一条快照，不支持多 fingerprint 并存；
  实时执行遇到不同 fingerprint 的既有快照时不得误用或覆盖，避免把旧候选用于新配置开仓。
- **daily 与 intraday 对快照的语义不同**：daily execute 只接受同日匹配快照，缺失时允许实时计算候选并继续执行；intraday
  execute
  必须 snapshot-only 且 `snapshot_fallback_trade_days=0`，无当日匹配快照时只保留已有持仓做退出/风控，不回退旧候选开新仓，也不在盘中慢算或写入候选快照。
  策略组 candidate summary/preview 属于展示接口，可以回退展示 stale snapshot，但必须透出 `used_snapshot_trade_date`、
  `stale_snapshot`、`snapshot_missing` 语义，不能把展示回退等同于盘中可执行候选。
- **上市天数、字段契约与动态市值已接入最小实现**：`gm_provider.get_stock_list()` 会保留并持久化 `listed_date` 到
  `security_instruments`，`selection_filters.exclude_new_listing_days_lt` 已接入主板基础池过滤，但仍依赖 `listed_date`
  覆盖率与交易日历；当 `listed_date` 缺失或交易日历不可用时，会降级跳过该过滤并透出说明。系统同时新增代码内字段契约注册表，为
  `security_instruments.listed_date`、`security_instruments.market_cap`、`security_instruments.float_market_cap`、
  `daily_bars.turnover_rate`、`daily_bars.amount` 统一定义来源、更新频率、新鲜度与缺失降级语义，并以 ready / degraded
  运行态透出到候选摘要、preview 接口与模拟盘运行态 manifest。`min_market_cap` 当前处于 soft ready / 低频补空增强：qh 当前
  `security_instruments` 中 6 位股票代码 5511 条，`total_shares` 和 `float_shares` 覆盖各 4920 条；雪球 screener 在 `/hq`
  预热后 56 页返回 5000 行，已完整覆盖激进型主策略组 2026-04-24 的 1584 个 execution candidate，且 `total_shares` /
  `float_shares` 校验 1584/1584 有效。系统可按 `trade_date` 使用
  `daily_bars.close × security_instruments.total_shares / 1e8` 动态派生总市值（亿元）；若 `daily_bars` /
  `security_instruments` 缺表、查询异常或字段整体不可用，则自动降级跳过过滤并透出契约说明；若仅单个标的缺少
  `close` 或 `total_shares`，则会跳过该标的的市值比较，意味着在覆盖率不足时实际筛选口径会放宽。严格 hard ready
  仍需覆盖率、新鲜度、异常率和缺失处理策略达标，
  不应把当前状态表述为完全硬过滤闭环；雪球 screener 只是 `total_shares` / `float_shares` 的低频批量辅源，quote detail
  只是单标的兜底 / 校验源，不能作为盘中实时依赖或静态元数据主源。
  Phase B-18（差距报告 §3.11 止血）新增 `selection_filters.min_market_cap_hard_filter_strict: bool` 严格性开关：默认
  `False` 保持上述 best-effort 行为向后兼容；置 `True` 时派生链路 ready 仍会把**单标的缺 `close`/`total_shares`**
  的样本直接剔除，避免硬过滤口径被动放宽。与之配套，新增 `GET /strategy-groups/{id}/coverage-audit` 接口：按策略组配置逐条透出
  `boards` / `exclude_st` / `exclude_new_listing_days_lt` / `min_market_cap` / `min_turnover_rate` 的 ready / degraded /
  not_configured 状态、`scope_total` / `covered_count` / `coverage_ratio`、以及 `min_market_cap` 的 `strict_mode`
  旗标，供创建 / 编辑组前的预演查询。
  `selection_filters.min_turnover_rate` 当前仍未实现硬过滤，属于配置保留项；当前换手率筛选仅由 Phase A
  `execution_prefilter` 按组内置阈值独立执行，与该配置值无关。当前还会同步返回 `field_contract_summary`、
  `contract_violation_count` 与审计矩阵，作为最小覆盖率/违约摘要。

---

## 4. 目录结构

```
app/
├── __init__.py
├── main.py                              # FastAPI 应用入口
├── core/
│   ├── __init__.py
│   ├── config.py                        # 精简配置
│   └── dependencies.py                  # FastAPI 依赖注入
├── db/
│   ├── __init__.py
│   ├── engine.py                        # 数据库连接
│   └── models.py                        # 精简数据模型
├── schemas/
│   ├── __init__.py
│   ├── strategy.py                      # 策略/策略组 请求/响应模型
│   └── paper_trading.py                 # 模拟交易 请求/响应模型
├── domain/
│   ├── __init__.py
│   ├── strategies/
│   │   ├── __init__.py
│   │   ├── base.py                      # 策略基类、类型定义
│   │   ├── registry.py                  # 内置策略注册表
│   │   ├── signal_aggregator.py         # 信号聚合器(avoid过滤 + hunt评分)
│   │   ├── hunt/                        # Hunt 策略实现 (8 个独立文件；另有 3 个 experimental hunt 在 registry.py 中以 UnimplementedStrategy 占位注册，无独立文件)
│   │   │   ├── __init__.py
│   │   │   ├── tail_execution.py        # 尾盘执行残留延续（enabled，盘中 14:50~14:55 专属窗口）
│   │   │   ├── opening_auction.py       # 开盘竞价承接延续（enabled）
│   │   │   ├── hidden_accumulation.py   # 隐性吸筹波段（enabled）
│   │   │   ├── index_rebalance.py       # 指数/ETF调仓流跟随（2026-05-08 降级 experimental，data_source_unavailable）
│   │   │   ├── announcement_event.py    # 公告事件驱动（enabled，依赖 LLM 精判）
│   │   │   ├── northbound_flow.py       # 北向资金追踪（2026-05-08 降级 experimental，data_source_unavailable）
│   │   │   ├── dragon_tiger.py          # 龙虎榜机构席位追踪（enabled）
│   │   │   └── sector_leader_diffusion.py # 龙头带动板块扩散（enabled）
│   │   └── avoid/                       # Avoid 策略实现 (5 个独立文件；另有 1 个 experimental avoid `liquidity_toxicity_alert` 在 registry.py 中以 UnimplementedStrategy 占位注册，无独立文件)
│   │       ├── __init__.py
│   │       ├── false_breakout.py        # 假突破陷阱
│   │       ├── high_distribution.py     # 高位派发/量价背离
│   │       ├── crowded_momentum.py      # 拥挤动量末端
│   │       ├── machine_oscillation.py   # 机器震荡收割日
│   │       ├── regulatory_risk.py       # 监管/问询/风险提示压制
│   │       └── liquidity_toxicity.py    # 流动性毒性升高
│   └── factors/
│       ├── __init__.py
│       ├── base.py                      # 因子基类
│       ├── price_volume.py              # 量价因子: VR, VWAP, CP, UR, LR, Gap, DevVWAP, TailVolRatio
│       ├── order_flow.py                # 订单流因子: abr（占位 unavailable）/ northbound_flow / money_flow_main（OFI/VPIN/DepthImb/Spread/BSR 规划中 tick/L2，当前未注册）
│       ├── momentum.py                  # 动量因子: ret_20, turnover_rate, crowding_score
│       ├── rolling.py                   # 滚动因子辅助：60 日分位 / 横向分位 helper
│       ├── technical.py                 # 技术因子: MA, VOLMA, Amp, HHV, LLV, Drawdown
│       └── event.py                     # 事件因子: event_score / risk_flag / dragon_tiger_strength / index_rebalance_score / leader_strength / sector_breadth / business_relevance / ths_sector_purity / holder_change_signal / earnings_expectation_delta
├── services/
│   ├── __init__.py
│   ├── data/
│   │   ├── __init__.py
│   │   ├── provider_base.py             # 数据提供者抽象接口
│   │   ├── akshare_provider.py          # AkshareProvider facade (聚合 4 sub-provider，调用方走 .bars/.market_flow/.security_master/.sector)
│   │   ├── akshare_provider_base.py     # _ProviderCache + _ApiCircuitBreaker + BaseAkshareProvider；模块级 northbound_holdings_today_breaker / dragon_tiger_breaker / p0_datacenter_breaker
│   │   ├── akshare_bars_provider.py     # BarsProvider：日线 / 分钟线 / 交易日历 / 指数成分变更
│   │   ├── akshare_market_flow_provider.py # MarketFlowProvider：北向 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 已下线资金流与市场宽度兼容签名
│   │   ├── akshare_security_master_provider.py # SecurityMasterProvider：A 股列表 / 个股股本 / 业务基础信息 / 股东高管变动 / 业绩预测 / daily_basic 估值
│   │   ├── akshare_sector_provider.py   # SectorProvider：同花顺概念板块 / 业绩预告 / 财报预约
│   │   ├── baostock_provider.py         # BaoStock 实现 (分钟线历史回退+行业分类主路径+TimescaleDB minute_bars)
│   │   ├── cninfo_provider.py           # 巨潮资讯网公告 API
│   │   ├── itick_provider.py            # iTick 实现 (L2, 预留接口)
│   │   ├── event_provider.py            # 事件数据采集(巨潮+AkShare 低频增强) + 关键词分类 + LLM批量评分 + 冻结
│   │   ├── llm_scorer.py                # LLM 事件批量评分器（OpenAI 兼容协议）
│   │   ├── pytdx_provider.py            # PyTDX 实时快照补齐+分钟线回退，批量预取
│   │   ├── realtime_market.py           # 盘中行情聚合网关，bridge+PyTDX 主链路
│   │   ├── cache.py                     # Redis优先/磁盘降级的日线缓存协调
│   │   └── redis_cache.py               # Redis 日线/静态数据缓存
│   ├── strategy_group_service.py        # 策略组 CRUD 与组合逻辑
│   ├── bridge_adapter.py                # gmtrade_bridge HTTP 适配器
│   ├── paper_trading_service.py         # PaperTradingService facade（聚合 8 sub-service，调用方走 .lifecycle/.candidates/.reconciler/.orders/.snapshot/.daily/.comparison/.attribution）
│   ├── paper_trading_base.py            # BasePaperSubService：sub-service 共享基类（self._service 反向引用 + db）
│   ├── paper_trading_helpers.py         # 共享纯函数 / 模块级常量 / _ExecutionGuard / 涨跌停校验 / classification 函数 / 可卖数量分析
│   ├── paper_trading_lifecycle.py       # LifecycleService：会话生命周期 + get_session + build_run_snapshots
│   ├── paper_trading_candidates.py      # CandidatePoolService：候选池粗筛/快照/runtime manifest/横向分位/雪球评分/板块统计/入场冷却
│   ├── paper_trading_reconciler.py      # OrderReconcilerService：sync_positions / reconcile_orders / open_buy/sell map / PnL 回填 / stale buy 撤单
│   ├── paper_trading_orders.py          # OrderPlacementService：place_buy_order / place_sell_order / 价格 helper（close / prev_close / sell fallback）
│   ├── paper_trading_snapshot.py        # DecisionSnapshotService：create_daily_snapshot / link_decision_snapshot_to_trade
│   ├── paper_trading_daily.py           # DailyRunService：execute_daily / execute_intraday / predownload_minute_bars / detect_time_stop_exits；_execute_daily_impl 拆为 7 个 _step_xxx
│   ├── paper_trading_comparison.py      # ComparisonService（任务 #6 - B）：跨 session 净值对齐 + 7 KPI 计算 + group → session 解析
│   ├── paper_trading_attribution.py     # AttributionService（任务 #6 - A）：score_weighted 归因写入 / PnL 分摊 / session × strategy KPI 聚合
│   ├── paper_trading_intraday.py        # 模拟盘盘中执行（候选扫描+信号评估+下单）
│   ├── intraday_cache.py                # IntradayLaneCache + IntradayLaneShortCircuit + intraday_lane_call 装饰链 + Registry（Phase B-10）
│   ├── intraday_load_guard.py           # 盘中负载守卫（Circuit Breaker + 动态候选预算）
│   ├── paper_trading_scheduler.py       # 模拟盘调度守护线程（每日+盘中+恢复）
│   ├── decision_snapshot_helper.py      # 决策快照辅助函数
│   └── cache_warmup_service.py          # 缓存预热服务
└── api/
    ├── __init__.py
    ├── router.py                        # 路由聚合
    ├── strategies.py                    # 内置策略查询 API
    ├── strategy_groups.py               # 策略组 CRUD API
    ├── paper_trading.py                 # 模拟交易 API
    └── cache_warmup.py                  # 缓存预热 API
```

---

## 5. 数据模型

### 5.1 内置策略（代码定义，非数据库）

内置策略以 Python 类的形式定义在 `domain/strategies/` 下，每个策略包含以下元信息：

```python
@dataclass
class StrategyMeta:
    code: str                                # 唯一标识，如 "tail_execution_continuation"
    name: str                                # 显示名称，如 "尾盘执行残留延续"
    category: StrategyCategory               # hunt | avoid
    status: StrategyStatus                   # enabled | experimental | disabled
    description: str                         # 策略逻辑说明
    factor_dependencies: list[str]           # 依赖的因子 ID 列表
    data_dependencies: list[str]             # 数据依赖标签，如 ["daily_bars", "minute_bars"]
    holding_period: str                      # "intraday" | "1d" | "2-3d" | "5-10d"
    default_params: dict                     # 默认参数（阈值等）
    # ↓ Phase B-8 下沉的盘中可执行性元数据
    intraday_executable: bool = False        # 是否允许在盘中 tick 中评估
    intraday_required_lanes: tuple[str, ...] = ()
                                             # 盘中执行所需 data lane；任一 lane 不可用 → 剖除
    # ↓ Phase B-12 新增策略专属盘中窗口 + daily 流程排除标志
    intraday_windows: tuple[tuple[str, str], ...] = ()
                                             # 策略专属盘中窗口（HH:MM-HH:MM），覆盖 group entry_time_window；
                                             # 非空时 OPEN/ADD 仅在窗口内派发；EXIT/REDUCE 不受约束。
    execute_in_daily_flow: bool = True       # False 时 daily 流程跳过该策略（避免重复下单）
                                             # 合法取值（intraday_required_lanes）：minute_bars / events /
                                             #         northbound / dragon_tiger / sector_data
```

### 5.2 数据库模型

仅存储用户创建的策略组与模拟交易数据：

```
┌──────────────────┐      ┌───────────────────────┐
│  strategy_group   │──1:N─│ strategy_group_member  │
│──────────────────│      │───────────────────────│
│ id (PK)          │      │ id (PK)               │
│ name (UNIQUE)    │      │ group_id (FK)          │
│ description      │      │ strategy_code          │ ← 引用内置策略 code
│ created_at       │      │ weight                 │
│ updated_at       │      │ enabled                │
└──────┬───────────┘      │ role / notes(optional) │
       │                  └───────────────────────┘
       │
       ├──1:N─┐
       │      │
┌──────▼──────────────┐    ┌───────────────────┐
│paper_trading_session │─N─│ paper_position     │
│─────────────────────│   │───────────────────│
│ id (PK)             │   │ id (PK)           │
│ group_id (FK)       │   │ session_id (FK)   │
│ initial_cash        │   │ stock_code        │
│ current_cash        │   │ quantity          │
│ status              │   │ avg_cost          │
│ last_daily_executed_at │ │ current_price     │
│ last_intraday_tick_at  │ │ unrealized_pnl    │
│ created_at             │ │                   │
│ updated_at             │ └───────────────────┘
└──────┬──────────────┘
       │
       ├──1:N──┐
       │       │
┌──────▼───────┐       ┌──────────────────────────┐
│ paper_trade   │      │ paper_daily_snapshot       │
│──────────────│      │──────────────────────────│
│ id (PK)      │      │ id (PK)                   │
│ session_id   │      │ session_id (FK)           │
│ trigger_strategy_code │      │ date                  │
│ stock_code   │      │ total_value, cash         │
│ trade_date   │      │ positions (JSON)          │
│ direction    │      │ daily_return              │
│ price, qty   │      │ cumulative_return         │
│ amount       │      └──────────────────────────┘
│ commission   │
│ signal_reason│        ┌──────────────────────────────┐
│ bridge_order_id│ ←─N─│ paper_trade_attribution        │
└──────┬───────┘       │──────────────────────────────│
       │ 1:N           │ id (PK)                       │
       │               │ trade_id (FK paper_trades_v2) │
       └───────────────│ session_id (FK)               │
                       │ strategy_code                  │
                       │ weight (score / sum scores)    │
                       │ gross_pnl_share / net_pnl_share│
                       │ attribution_method             │
                       │ UQ(trade_id, strategy_code)    │
                       └──────────────────────────────┘
```

> 上图只展示主干关系，未展开运行期约束字段与运行快照字段，详见下一节。

### 5.3 策略组运行契约（Runtime Contract）

为了避免“策略组定义变了，历史模拟交易结果随之漂移”，策略组不能只保存名称与成员关系，还必须显式保存**可运行契约**。

#### 组级运行参数

`strategy_group` 至少需要以下运行字段（可以是显式列，也可以是结构化 JSON，但必须是稳定 schema）：

- `universe_scope`：标的池范围，例如 `main_board_a_share`
- `selection_filters`：板块/市场过滤条件，例如排除创业板、ST、停牌
- `rebalance_schedule`：运行频率，例如 `open_5m` / `intraday_5m` / `close_10m`
- `signal_threshold`：hunt 聚合后的触发阈值
- `risk_budget`：组级风险预算
- `max_positions`：最大持仓数
- `max_position_pct`：单票最大仓位占比
- `cooldown_bars` / `cooldown_days`：重复信号冷却期
- `avoid_policy`：avoid 对持仓的影响策略，见第 8.3 节
- `execution_constraints`：A 股交易约束，如 `t_plus_one=true`、涨跌停不可成交

#### 成员级参数覆盖（params_override）

Phase 1 **已开放策略级 `params_override`**，允许在策略组成员上覆盖策略的 `default_params`，但有严格校验：

- 仅允许覆写策略 `default_params` 中已有的键
- 值类型必须与默认值类型兼容（通过 `_validate_params_override` 强制转换）
- 写入 `strategy_fingerprints` 用于追溯

Phase 1 允许用户调整的有：

- 组成员是否启用
- 组成员权重
- **组成员级 `params_override`**（白名单校验）
- 组级阈值
- 组级风险预算
- 最大持仓数 / 单票仓位上限 / 调度频率
- `action_policy`（含 `open_threshold` / `add_threshold` / `reduce_threshold` / `exit_threshold` / `time_stop_days` /
  `reduce_fraction`）

#### 运行快照字段

`paper_trading_session` 必须冻结当次运行上下文，而不是运行时动态读取“当前策略组配置”。

至少要持久化：

- `group_snapshot`：运行时的完整策略组快照
- `strategy_fingerprints`：内置策略版本指纹（例如策略 code + code hash + 参数版本）
- `provider_manifest`：运行时绑定的数据源清单
- `action_policy_snapshot`：动作优先级与成交约束快照
- `input_manifest`：本次运行的查询窗口、失败处理策略、事件评分冻结配置

这样可以保证：

1. 模拟交易行为可解释
2. 运行上下文可追溯
3. 策略代码后续迭代不会污染历史结果

### 5.4 决策快照与运行审计模型

仅靠 `paper_trade.trigger_strategy_code` 无法表达“多策略聚合后为什么买/为什么没买”。

因此需要引入两类审计对象，并把它们视为 **Phase 1 必选持久化对象**。

#### Decision Snapshot

新增 `decision_snapshot` 表，按“**每个运行上下文 + 每只股票 + 每个调度点一条**”保存聚合决策：

- `context_type`：`paper_trading`（历史上预留该字段以区分运行上下文类型，当前只有 `paper_trading` 一种取值）
- `context_id`：`session_id`
- `symbol`
- `decision_time`
- `hunt_signals`：命中的 hunt 列表、各自得分、权重、动作建议
- `avoid_hits`：命中的 avoid 列表、阻断原因、是否触发 `force_exit`
- `final_action`：最终动作
- `final_score`：最终聚合分数
- `reason_summary`：面向 UI/日志的摘要
- `linked_trade_id`：若产生交易，则关联 `paper_trade`

约束：

- 唯一键建议：`(context_type, context_id, symbol, decision_time)`
- `hunt_signals`、`avoid_hits` Phase 1 采用结构化 JSON 字段存储
- `linked_trade_id` 允许为空，因为“被阻断/被跳过”的决策也必须保留

#### 运行审计对象

新增两个明细表：

- `run_query_record`：记录关键外部查询
- `event_score_snapshot`：冻结事件类评分结果

#### 存储落位

- `paper_trading_session`：保存 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、
  `action_policy_snapshot`、`input_manifest`
- `decision_snapshot`：保存单次决策的多策略聚合上下文
- `run_query_record`：保存 provider 查询明细
- `event_score_snapshot`：保存 run 内冻结后的事件评分

这样系统才能稳定回答以下问题：

- 为什么开仓
- 为什么没有开仓
- 是哪个 avoid 阻断了开仓
- 是哪些 hunt 联合推高了最终得分
- 这次结论用了哪些事件与哪些外部查询结果

#### 5.4.1 决策快照前端展示约定（2026-04-28 更新）

决策快照的持久化结构保持不变，但前端展示层已经按“结论层 → Avoid 阻断 → Hunt 评分 → 补充明细”的顺序稳定落地，文档同步约束如下：

- 结论层优先展示 `中文名称（代码）`、`final_action`、`final_score` 与 `decision_time`
- `avoid_hits` 与 `hunt_signals` 均通过 `strategy_code + strategy_name + reason` 的结构化字段渲染，不再依赖前端硬编码英文
  code
- `hunt_signals` 在 UI 中以三列表格展示：`策略`、`状态/评分`、`信号说明`
- 模拟交易会话详情的交易记录清单不展示券商/bridge 委托编号，默认展示“策略快照”摘要：触发策略中文名、策略描述、综合分、动作阈值、关键实时因子值、Avoid
  阻断提示。
- 交易记录中的策略组可用性摘要来自 `paper_trading_session.input_manifest`，重点展示 `execution_prefilter_status`、
  `selection_filter_status`、`runtime_candidate_count`、`held_symbol_count`、字段契约降级、快照缺失、运行池裁剪等用户可判断策略组有效性的信号。
- 前端展示标签必须使用中文映射，例如 `base_coarse_count` 显示为“主板基础池”、`execution_candidate_count` 显示为“执行候选数”、
  `runtime_candidate_count` 显示为“运行池数量”。
- 空评分统一显示为 `—`，避免将 `null`/缺失值误导成 `0.000`
- `detail` 不再统一视为“因子”；前端按 `factor_snapshot` 与聚合上下文字段拆成“底层因子 / 决策上下文”两组展示
- 对象型 detail 值必须先展开或格式化后再展示，禁止直接输出 `[object Object]`

这意味着后续若继续扩展 `decision_snapshot.extra/detail` 字段，需要同时考虑：

1. 是否属于“底层因子”还是“决策上下文”
2. 是否应补充中文 label / desc
3. 是否会影响快照页的可读性与表格布局

---

## 6. 内置策略清单

### 6.1 Hunt 策略（追踪获利，11 个登记 / 当前 enabled 6 个）

> 说明：本节列出 11 个登记策略，注册表中可见。但其中 4 个为 `experimental`（依赖 tick/L2 数据，Phase 1 不可用，在
`registry.py` 中以 `UnimplementedStrategy` 占位注册，`hunt/` 目录下无独立文件；`compute_abr()` 直接返回 `unavailable`），另有
> 2 个被 2026-05-08 整改降级为 `experimental`（数据源不可用，详见顶部"止血公告 2"；这两个有独立实现文件，仅 status 被下调）。*
*实际 hunt enabled 数量从原 8 退为 6**：`tail_execution_continuation` / `hidden_accumulation` / `announcement_event` /
`dragon_tiger` / `opening_auction_continuation` / `sector_leader_diffusion`。

| ID                             | 名称          | 持仓周期       | 核心因子                                           | 来源文档                                | 当前状态                                                                                                                                                                                                                                                                                                                     |
|--------------------------------|-------------|------------|------------------------------------------------|-------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `tail_execution_continuation`  | 尾盘执行残留延续    | T+1~T+5    | TailVolRatio, DevVWAP, ABR_30m                 | claude-3, gemini-5.1, gpt-3         | enabled（2026-05-08 整改：`intraday_executable=True` + `intraday_windows=14:50~14:55` + `execute_in_daily_flow=False`，PRD 14:50 自动限价挂单语义已落地；daily 流程不再评估，避免重复下单）                                                                                                                                                             |
| `impact_sweep_recovery`        | 冲击扫单后回补     | T+1~T+3    | OFI, DevVWAP, V_5min                           | claude-2, gemini-5.2, gpt-4(部分)     | experimental（依赖 tick / OFI；registry.py 中 `UnimplementedStrategy` 占位）                                                                                                                                                                                                                                                     |
| `liquidity_crash_recovery`     | 流动性踩踏恢复     | T+1~T+10   | MaxDrawdown_30m, LR, VR, Spread                | claude-6, gemini-5.4, gpt-4         | experimental（依赖 tick / L2 Spread；registry.py 中 `UnimplementedStrategy` 占位）                                                                                                                                                                                                                                               |
| `hidden_accumulation`          | 隐性吸筹/派发波段   | 5~20日      | Amp_5, TurnoverRate, MA_20, DevVWAP            | claude-5, grok-5, gpt-5             | enabled                                                                                                                                                                                                                                                                                                                  |
| `index_rebalance`              | 指数/ETF调仓流跟随 | 生效日前后1~10日 | index_rebalance_score, northbound_flow, ret_20 | claude-7, gemini-5.6, gpt-7, grok-3 | **experimental（2026-05-08 降级，data_source_unavailable：仅有当日成分快照，无 diff 事件源）**                                                                                                                                                                                                                                              |
| `announcement_event`           | 公告事件驱动      | T~T+10     | event_score, gap, abr（abr 占位）                  | claude-11, gemini-5.5(部分), gpt-6    | enabled（依赖 LLM；`LLM_PROVIDER_TYPE=disabled` 时退化为关键词粗分；`llm_call_budget_per_run` 语义为 **事件条数**（非 batch 数），默认 200；超预算时按 `_LLM_PRIORITY_ORDER = (regulatory, announcement_negative, announcement_positive, index_rebalance)` 稳定排序截断，保住硬阻断类 `regulatory` 优先进入 LLM；需通过 `target_symbols = execution_candidates ∪ positions` 过滤） |
| `northbound_flow`              | 北向资金实时追踪    | 日内~5日      | northbound_flow 累计, 时段流入速率                     | claude-10                           | **experimental（2026-05-08 降级，data_source_unavailable：AkShare 主链长期 stale 至 2024-08-16）**                                                                                                                                                                                                                                  |
| `dragon_tiger`                 | 龙虎榜机构席位追踪   | 3~10日      | dragon_tiger_strength, turnover_rate           | claude-12                           | enabled（注：`min_net_buy_m=3000` 对应 `min_strength=0.06` 实测分布偏 0，建议改横向分位阈值）                                                                                                                                                                                                                                                 |
| `opening_auction_continuation` | 开盘竞价承接延续    | T~T+2      | Gap, MA_5, MA_20                               | gpt-1                               | enabled                                                                                                                                                                                                                                                                                                                  |
| `intraday_execution_follow`    | 盘中未完成执行跟随   | 当日尾盘~T+3   | ABR_5m 连续, DevVWAP, VR                         | gpt-2                               | experimental（依赖 tick ABR 时间序列；registry.py 中 `UnimplementedStrategy` 占位）                                                                                                                                                                                                                                                  |
| `sector_leader_diffusion`      | 龙头带动板块扩散    | T~T+7      | leader_strength, sector_breadth, ret_20 差异     | gpt-8                               | enabled                                                                                                                                                                                                                                                                                                                  |

### 6.2 Avoid 策略（风险规避，6 个）

| ID                             | 名称           | 生效周期 | 核心因子                         | 来源文档                           |
|--------------------------------|--------------|------|------------------------------|--------------------------------|
| `false_breakout_trap`          | 假突破陷阱        | 短期   | HHV20Prev, Gap, RSI_14       | gpt-9                          |
| `high_distribution_divergence` | 高位派发/量价背离    | 中期   | Ret20, VR, CP, UR            | gpt-10                         |
| `crowded_momentum_terminal`    | 拥挤动量末端       | 中长期  | Ret20, Turnover比, RSI, Amp比  | claude-4+9, gpt-11             |
| `machine_oscillation_harvest`  | 机器震荡收割日      | 短期   | Amp_5, TurnoverRate, DevVWAP | gpt-12                         |
| `regulatory_risk_suppression`  | 监管/问询/风险提示压制 | 短中期  | RiskFlag, Ret_3, ABR         | gpt-13                         |
| `liquidity_toxicity_alert`     | 流动性毒性升高      | 短中期  | Spread比, 波动率, OFI反转频率        | claude-1+9, gemini-5.3, gpt-14 |

---

## 7. 因子体系

因子是策略的原子计算单元，所有策略共享因子池。

### 7.1 量价因子 (price_volume)

| 因子ID           | 名称      | 公式                                         | 所需数据 |
|----------------|---------|--------------------------------------------|------|
| `VR`           | 量比      | `V / VOLMA_20`                             | 日线   |
| `VWAP`         | 成交量加权均价 | `Amt(开盘→t) / V(开盘→t)`                      | 分钟线  |
| `DevVWAP`      | VWAP偏离度 | `(C - VWAP) / VWAP`                        | 分钟线  |
| `CP`           | 收盘相对位置  | `(C-L) / (H-L+ε)`                          | K线   |
| `UR`           | 上影线占比   | `(H-max(O,C)) / (H-L+ε)`                   | K线   |
| `LR`           | 下影线占比   | `(min(O,C)-L) / (H-L+ε)`                   | K线   |
| `Gap`          | 缺口幅度    | `O / REF(C,1) - 1`                         | 日线   |
| `TailVolRatio` | 尾盘量比    | `V(14:30→15:00) / AVG[V(14:30→15:00), 5日]` | 分钟线  |

### 7.2 订单流因子 (order_flow)

| 因子ID              | 名称               | 公式                                                    | 所需数据               | 当前状态                                                                                                                       |
|-------------------|------------------|-------------------------------------------------------|--------------------|----------------------------------------------------------------------------------------------------------------------------|
| `abr`             | 主动买卖比            | `主动买入额 / (主动买入额 + 主动卖出额)`                             | 逐笔成交/分钟线           | 占位 `unavailable`：依赖逐笔数据，iTick 未接入，T9 阶段视接入情况实现；`compute_abr()` 直接返回 `unavailable`。策略 hunt 表中凡列 ABR 的因子，当前实际等同 MISSING_DATA |
| `northbound_flow` | 北向资金净买入量（标的级，万元） | `AkShare stock_hsgt_hold_stock_em(market="北向") 今日净买入` | 北向标的级              | 2026-05-08 主链 stale → `MISSING_DATA(snapshot_lag_too_large)`；`northbound_flow` 策略已降级 experimental                          |
| `money_flow_main` | 个股主力净流入          | Eastmoney `qt/stock/fflow/kline/get`                  | 资金流快照              | 仅 live / paper 运行模式可用；配置 `money_flow_confirm_min` 时作为 `northbound_flow`（策略）的软确认                                            |
| `OFI`（规划中）        | 订单流失衡            | `(V_buy - V_sell) / (V_buy + V_sell)`                 | 逐笔成交               | 未注册；依赖 iTick 接入                                                                                                            |
| `VPIN`（规划中）       | 订单流毒性            | `Σ                                                    | V_buy_i - V_sell_i | / (n * V_avg)`                                                                                                             | 逐笔成交      | 未注册；依赖 iTick 接入 |
| `DepthImb`（规划中）   | 盘口深度失衡           | `(Σ买1-5量 - Σ卖1-5量) / (Σ买1-5量 + Σ卖1-5量)`               | L2盘口               | 未注册；依赖 L2                                                                                                                  |
| `Spread`（规划中）     | 买卖价差             | `(卖一 - 买一) / 中间价`                                     | L2盘口               | 未注册；依赖 L2                                                                                                                  |
| `BSR`（规划中）        | 主动买卖笔数比          | `Σ主动买笔 / Σ主动卖笔`                                       | 逐笔成交               | 未注册；依赖 iTick 接入                                                                                                            |

### 7.3 动量因子 (momentum)

| 因子ID             | 名称      | 公式                            | 所需数据 | 实际注册 |
|------------------|---------|-------------------------------|------|------|
| `ret_20`         | 20 日收益率 | `P_t / P_{t-20} - 1`          | 日线   | ✅    |
| `turnover_rate`  | 换手率     | 来自 `daily_bars.turnover_rate` | 日线   | ✅    |
| `crowding_score` | 因子拥挤度   | 基于雪球热度榜的横向拥挤代理                | 雪球热度 | ✅    |
| `RSI`（规划中）       | 相对强弱指标  | 标准 RSI 公式，默认 14 周期            | 日线   | 未注册  |

### 7.4 技术因子 (technical)

| 因子ID         | 名称    | 公式                    | 所需数据 |
|--------------|-------|-----------------------|------|
| `MA_n`       | n日均线  | 简单移动平均                | 日线   |
| `VOLMA_n`    | n日均量  | 成交量简单移动平均             | 日线   |
| `Amp`        | 振幅    | `(H-L) / REF(C,1)`    | 日线   |
| `HHV_n`      | n日最高价 | `MAX(H, n)`           | 日线   |
| `LLV_n`      | n日最低价 | `MIN(L, n)`           | 日线   |
| `Drawdown_n` | n日回撤  | `(HHV_n - C) / HHV_n` | 日线   |

### 7.5 事件因子 (event)

> 口径说明：原 PRD（`docs/q_hunter/*.md`）中使用
`EventScore / SentimentScore / RiskFlag / InstitScore / LeaderStrength / Breadth / NorthFlow / IndexAddProb`
> 等大写驼峰命名；当前代码实际注册的因子 ID 见下表"因子ID"列。部分 PRD 命名在代码里已**收敛或改名**：`SentimentScore` 与
`EventScore` 已合并为 `event_score`（单字段承载正负情感 + LLM 评分）；`InstitScore` 实际叫 `dragon_tiger_strength`；
`IndexAddProb` 未实现，由 `index_rebalance_score` 承担指数调仓事件驱动分值；`NorthFlow` 归属订单流因子 `northbound_flow`（见
> 7.2）。

| 因子ID                         | 名称         | 说明                                        | 数据来源                                  | 实际注册                                             |
|------------------------------|------------|-------------------------------------------|---------------------------------------|--------------------------------------------------|
| `event_score`                | 事件评分       | 关键词粗分 + LLM 对公告的正负情感 + 评分冻结；单字段承载合并后的情绪语义 | 巨潮 / AkShare 公告 + LLM                 | ✅                                                |
| `risk_flag`                  | 风险标记       | 监管函 / 问询 / ST / 减持 / 大额质押 / 诉讼等硬风险信号      | 公告解析（关键词规则）                           | ✅                                                |
| `dragon_tiger_strength`      | 龙虎榜机构席位强度  | 机构席位净买入占比（原 PRD 中的 `InstitScore`）         | AkShare 龙虎榜                           | ✅                                                |
| `index_rebalance_score`      | 指数调仓事件驱动分值 | 基于事件链路的调仓预期强度（替代 PRD 未实现的 `IndexAddProb`） | 巨潮事件 + 成分快照                           | ✅（2026-05-08 因事件源缺失事实上常为 0，所属策略已降级 experimental） |
| `leader_strength`            | 龙头强度       | 板块龙头涨幅与量能                                 | AkShare 行业板块 + 龙虎榜 + 北向               | ✅                                                |
| `sector_breadth`             | 板块扩散度      | 板块内上涨股票占比                                 | AkShare 行业板块成分 + 日线                   | ✅                                                |
| `business_relevance`         | 主营业务相关度    | 主营业务关键词与事件文本命中率（THS 低频增强）                 | AkShare `stock_zyjs_ths`              | ✅                                                |
| `ths_sector_purity`          | THS 概念纯度   | THS 概念板块覆盖度与关联标的数                         | AkShare `stock_board_concept_cons_em` | ✅                                                |
| `holder_change_signal`       | 股东/高管变动信号  | 股东与高管增减持方向与幅度                             | AkShare 股东高管变动接口                      | ✅                                                |
| `earnings_expectation_delta` | 盈利预测变动     | 业绩预告 / 盈利预测环比变动                           | AkShare 业绩预测接口                        | ✅                                                |

> 原 PRD 中的 `SentimentScore`（情感评分）与 `EventScore`（事件评分）在本系统中**不是两个独立字段**，已合并为单一的
`event_score`；关键词粗分承担 neutral / LLM-worthy 分类，LLM 承担 regulatory / announcement_positive /
> announcement_negative / index_rebalance 四类精判，正负情感与风险方向通过同一 score 的符号 + `risk_flag` 配合表达。

---

## 8. 信号聚合逻辑

策略组运行时，信号聚合分两阶段：

### 第一阶段：Avoid 硬过滤

```
对每只候选股票:
  for avoid_strategy in group.avoid_strategies:
    if avoid_strategy.evaluate(ctx, symbol).status == TRIGGERED:
      if avoid_policy == "force_exit" and has_position:
        → 标记为 EXIT
      else:
        → 标记为 BLOCK_NEW_ENTRY，跳过 hunt 评分
```

### 第二阶段：Hunt 加权评分

支持两种归一化模式（由 `weight_mode` 决定）：

- `triggered_relative`：`norm_score = Σ(score_i × weight_i) / Σ(triggered_weight_i)`
  —— 仅用已触发策略的权重归一化，适合核心策略驱动型组合
- `absolute_contribution`：`norm_score = Σ(score_i × weight_i) / Σ(evaluable_weight_i)`
  —— 用所有可评估策略的权重归一化，适合多信号共振型组合

### 第三阶段：阈值判定

```
if not has_position:
  norm_score >= open_threshold  且 triggered_hunt_count >= min_triggered_hunts_for_open  → OPEN
else:
  norm_score >= add_threshold   且 triggered_hunt_count >= min_triggered_hunts_for_add   → ADD
  norm_score <= exit_threshold  → EXIT    (需 exit_threshold >= 0)
  norm_score <= reduce_threshold → REDUCE (需 reduce_threshold >= 0)
  otherwise                     → HOLD
```

**默认阈值**：`exit_threshold` 和 `reduce_threshold` 默认 -1.0（不启用），需在 `action_policy` 中显式配置 >= 0 的值才会生效。

**最小触发数门槛（Phase B-13，止血差距报告 2.3 "单 hunt 触发陷阱"）**：`action_policy.min_triggered_hunts_for_open` /
`min_triggered_hunts_for_add` 默认均为 1（保持向后兼容，单 hunt 触发即可 OPEN / ADD）。配置为 >= 2 时，即使 `norm_score`
已跨过阈值，若当前 `triggered_hunt_count` 不足也会降级为 HOLD，强制要求多信号共振才允许激进动作。`REDUCE` / `EXIT` / 无
hunt 触发的弱信号退出路径不受此门槛约束（风控动作不可反向阻塞）。aggregator 的 `detail` 中暴露 `triggered_hunt_count` /
`open_ensemble_blocked` / `add_ensemble_blocked` 便于审计。`StrategyGroupService._validate_action_policy` 在创建 /
更新策略组时拒绝非整数或 <1 的配置。

**分批入场（Phase B-15，止血差距报告 2.5 "执行时序未覆盖 PRD 分批入场"）**：`action_policy.initial_size_fraction` 范围
`(0, 1]`，默认 `1.0`（等价 Phase B-15 前的"一次性建满仓"行为）。

- 仅在**首次 OPEN**（`current_position_value == 0`）时生效：实际下单金额 =
  `initial_size_fraction × max_position_pct × portfolio_value`；
- **ADD** 仍按 `max_position_pct - current_position_value` 补足到满仓，不受 fraction 影响（与 PRD"先 1/3 仓 → 30
  分钟承接确认后加仓"语义对齐）；
- daily 与 intraday 两条执行链路共享 `paper_trading_helpers.compute_buy_quantity` 统一计算口径，避免仓位计算漂移；
- `StrategyGroupService._validate_action_policy` 拒绝非数字 / <=0 / >1.0 的配置。

### 第四阶段：time_stop_days 超时退出（2026-04-10 新增，Phase B-15 策略级覆盖）

在信号聚合完成后、执行卖出前，检查每个持仓标的的最早买入时间。若持仓天数 >= `time_stop_days`，强制注入 EXIT
信号，作为兜底退出机制。

```
for symbol in current_positions:
  entry_time, trigger_code = fifo_resolve(filled_trades[symbol])
  effective_days = meta(trigger_code).time_stop_days or group.action_policy.time_stop_days
  if (trade_date - entry_time.date()).days >= effective_days:
    → 强制注入 EXIT (trigger_code = "time_stop")
```

**Phase B-15 策略级覆盖（差距报告 2.6 止血）**：`StrategyMeta.time_stop_days: int = 0`（默认 0 = 不覆盖）。每个持仓按 FIFO
最早剩余 buy lot 的 `trigger_strategy_code` 路由到对应 strategy meta，若其 `time_stop_days > 0` 即作为该持仓的个性化阈值，覆盖组级
`action_policy.time_stop_days`。

- 当前 enabled hunt 策略映射参考 PRD 持仓周期：
    - `opening_auction_continuation` = 1（intraday → T+1 必退）
    - `northbound_flow` / `sector_leader_diffusion` = 3（2-3d）
    - `tail_execution_continuation` / `announcement_event` / `dragon_tiger` = 5（2-5d / 事件型 3-5d / 龙虎榜 3-10d 中位）
    - `hidden_accumulation` / `index_rebalance` = 10（PRD 5-20d 中线 / 指数调仓生效日前后）
- FIFO 通过 `paper_trading_helpers.resolve_remaining_position_entry_info` 回放买卖流水，返回
  `(entry_time, trigger_strategy_code)`；历史 trade 未填写 `trigger_strategy_code` 时沿用组级 `time_stop_days`；
- 组级 `time_stop_days=0` 时仍需评估：只要有任一策略 meta `time_stop_days > 0`，`detect_time_stop_exits` 就会进入计算，不再提前
  return 空 dict；
- 组级 0 且所有策略 meta 为 0 时 → 快速 return 空 dict，保持旧路径零开销。

### 8.3 动作契约（Action Contract）

策略组不能只定义“是否触发买入”，还必须定义统一的交易动作语义，避免不同入口（daily / intraday）各自实现一套逻辑。

统一动作枚举：

- `block_new_entry`：禁止新开仓
- `open`：开仓
- `add`：加仓
- `reduce`：减仓
- `exit`：平仓
- `hold`：保持不动

#### 优先级规则

```
avoid.force_exit        > hunt.exit
avoid.block_new_entry   > hunt.open / hunt.add
hunt.exit               > hunt.add
hunt.open               > hold
```

#### A 股交易约束

动作契约还需要统一封装以下市场规则：

- `T+1`：当日买入的仓位不能当日卖出（盘中通过 `_estimate_sellable_quantity` 扣减当日买入量）
- 涨跌停：涨停难以买入，跌停难以卖出（`_validate_price_limit` 预校验，超限则 `price_rejected`）
- 成交失败：保留未成交/部分成交状态，不能假设所有信号都能成交
- 重复信号冷却：同一策略、同一标的、同一方向在冷却期内不重复下单（通过 `idempotency_key` 幂等控制）
- `time_stop_days`：持仓超过 N 天强制退出（`_detect_time_stop_exits`）
- 卖出价格兜底：日线路径收盘价获取失败时，依次使用持仓 avg_cost → prev_close → market_value/quantity（
  `_get_sell_fallback_price`）

#### Avoid 对已持仓的影响

`avoid_policy` 至少支持以下两种模式：

- `block_only`：仅禁止新开仓，不影响已持仓
- `force_exit`：avoid 触发时允许对已持仓升级为减仓/平仓动作

Phase 1 推荐默认使用 `block_only`，仅对明确的监管/风险类信号开放 `force_exit`。

##### Avoid 策略级严重度分级（Phase B-14，差距报告 2.4 止血）

组级 `avoid_policy` 之上，`StrategyMeta` 新增 `avoid_severity: "hard_exit" | "block_only"`（默认 `"block_only"`），允许"
监管风险"这类硬风控策略无论组级是什么策略，命中就强制清仓：

| group avoid_policy \ strategy severity | `block_only`      | `hard_exit`                            |
|----------------------------------------|-------------------|----------------------------------------|
| `block_only`                           | `BLOCK_NEW_ENTRY` | **`EXIT`**（升级，仅 has_position=True 时生效） |
| `force_exit`                           | `EXIT`            | `EXIT`                                 |

当前 5 个 enabled avoid 的标注（单一真源在 `app/domain/strategies/registry.py`）：

- `regulatory_risk_suppression` → `hard_exit`（对应 PRD "hard avoid 第一闸"；监管/处罚命中立刻全清）
- `false_breakout_trap` / `high_distribution_divergence` / `crowded_momentum_terminal` / `machine_oscillation_harvest` →
  `block_only`（价格结构/震荡收割类；仅阻断新开仓）

实现要点：

- `aggregate_signals` 新增 `hard_exit_avoid_codes: set[str] | None` 入参；由
  `strategy_runtime.evaluate_symbol_strategies` 通过 `_collect_hard_exit_avoid_codes(registry, avoid_results)`
  从注册表派生，上层调用方无需感知白名单。
- 升级仅在 `has_position=True` 时生效，避免"无持仓还 EXIT"扰乱 DecisionSnapshot 语义。
- `MISSING_DATA` 的 hard_exit 策略不视为触发，保守不升级。
- `AggregatedSignal.detail` 暴露两个诊断字段：
    - `avoid_severity_resolved`: `"hard_exit"` | `"group_force_exit"` | `"block_only"`，精确归因裁决来源；
    - `hard_exit_avoids`: 本次命中且被标记为 `hard_exit` 的策略 code 列表。
- `hard_exit_avoid_codes=None` / 空集时 aggregator 完全退回 Phase B-14 前的历史行为（默认向后兼容）。

##### MISSING_DATA 处理策略（Phase B-17，差距报告 3.6 止血）

原聚合器对 `MISSING_DATA` 采用单一对称保守口径（avoid 不触发 / hunt 不计分），在数据源不稳定或
`weight_mode="absolute_contribution"` 模式下会出现"风控空白"或"既不分母也不分子"的副作用。Phase B-17 在 `action_policy`
增加字符串字段 `missing_data_policy`，三档：

| missing_data_policy | avoid MISSING_DATA                                        | hunt MISSING_DATA                                                                                                                         | 适用场景                                                         |
|---------------------|-----------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------|--------------------------------------------------------------|
| `tolerant`（默认）      | 不视为触发（原行为）                                                | 不计分、不计分母（原行为）                                                                                                                             | 数据源相对稳定、希望最大化参与度                                             |
| `strict`            | **视为 TRIGGERED**，参与 `avoid_severity` 分级与组级 `avoid_policy` | 仅在 `absolute_contribution` 下加入分母（"可评估但未贡献"）；`triggered_relative` 下保持原行为以保住该模式语义                                                           | 数据源不稳时避免盲目开仓；对监管类 hard_exit 结合 has_position=True 时直接升级为 EXIT |
| `weighted_penalty`  | 不阻断（同 tolerant）                                           | 按缺失权重比例线性下调：`penalty = missing_hunt_weight / (available_hunt_weight + missing_hunt_weight)`，`norm_score = raw_norm_score × (1 - penalty)` | 希望继续运行但按数据完整度折价；单个 missing 等效降权一档                            |

实现要点：

- 单一真源在 `app/domain/strategies/signal_aggregator.py`，新增三档常量
  `MISSING_DATA_POLICY_{TOLERANT,STRICT,WEIGHTED_PENALTY}` 与 `SUPPORTED_MISSING_DATA_POLICIES` 集合；
  `_coerce_missing_data_policy` 对非字符串 / 未知字符串 / 空白静默 fallback 到 `tolerant`（向后兼容）。
- `_validate_action_policy` 在 service 层两级互补：非字符串拒绝、未知字符串拒绝、缺省 / `None` 通过（由 aggregator 兜底）。
- `AggregatedSignal.detail` 新增 `missing_data_policy` / `raw_norm_score` / `missing_hunt_weight` /
  `missing_hunt_weight_ratio` / `avoid_missing_data_escalated` 五个诊断字段，覆盖所有三条返回路径（avoid 短路 / 无 hunt 触发
  HOLD / 正常 hunt 评分）。
- `strict` 与 B-14 hard_exit 正交叠加：avoid MISSING_DATA 升级后仍需命中 `hard_exit_avoid_codes` × `has_position=True`
  才会升级到 EXIT，否则按 group 级 `avoid_policy` 裁决。
- `weighted_penalty` 与 B-13 `min_triggered_hunts_for_open` 正交叠加：penalty 调整后的 `norm_score`
  仍需通过最小触发数门槛；若触发数不足，aggregator 会优先按 B-13 降级为 HOLD。

---

## 9. 数据流

### 9.0 查询预算与候选池粗筛 Contract

Phase 1 不做全量本地行情同步，按需向外部 provider 查询。为支撑主板扫描而不超预算，候选池采用**两段式查询**：

1. **粗筛阶段**：基于低成本日线/基础列表数据，对主板 universe 做预筛选
2. **细筛阶段**：仅对候选池拉取分钟线、事件、北向、龙虎榜等高成本数据

Phase 1 默认预算：

- 单次调度最大候选股票数：`10000`（由 `_PAPER_TRADING_FULL_UNIVERSE_LIMIT` 控制）
    - 主板 ~3000 只标的**不会触发截断**，实际进入评分的是 `selection_filters` + Phase A 流动性预筛之后的全量结果
    - 历史版本曾使用 `_DEFAULT_COARSE_CANDIDATE_LIMIT=300` 作硬截断，2026-05-08 已将常量拆分为：
        - `_PAPER_TRADING_FULL_UNIVERSE_LIMIT=10000`（主链唯一生效上限）
        - `_XUEQIU_SCORE_FETCH_DEFAULT=300`（仅决定雪球 screener 拉取 size，不影响候选池）
    - 仅当 `selection_filters.candidate_limit` / `limit` 被策略组显式设置时，该值会覆盖 10000 默认上限
- 单只股票分钟线最大回看窗口：`20` 个交易日
- 单次 run 内允许轻量内存缓存；跨进程/重启共享依赖 Redis + 磁盘降级缓存

当粗筛结果超过预算时，按“最近成交额、换手、策略粗触发分”排序截断到上限。

#### 候选池粗筛 Contract（Phase 1 冻结）

为了避免实现时各自发明“先筛谁、怎么入池”，Phase 1 固定采用以下粗筛规则：

1. **基础可交易过滤（全策略共享）**
    - 仅保留 `main_board_a_share`
    - 当前已实现排除：创业板、科创板、北交所、ST
    - 停牌、退市整理过滤尚未在当前候选池实现中落地
2. **当前实现：统一候选池粗筛**
    - 直接加载 A 股股票列表
    - 仅保留主板 A 股
    - 排除：创业板、科创板、北交所、ST
3. **排序与截断**
    - 当前实现按代码去重并排序后，默认上限 `_PAPER_TRADING_FULL_UNIVERSE_LIMIT=10000`（主板 ~3000 只不截断）
    - 排序键：`xueqiu screener candidate_scores` 优先，其次按代码字典序
    - 仅当 `selection_filters.candidate_limit` / `limit` 被显式设置时才会覆盖该默认上限
    - 尚未实现按 enabled 策略类型补充候选，也未落地 `strategy_coarse_score`
    - Paper trading 仅支持统一主板候选池粗筛；如需扩大或定制 universe，需在 selection_filters 层显式声明

> 如需恢复“策略驱动入池 / `strategy_coarse_score`”方案，应视为后续功能补充，而不是当前已实现行为。

#### Phase 1 Provider Contract 补充

Phase 1 provider contract 必须显式覆盖以下数据类型：

- 股票基础列表 / 交易日历
- 日线 / 分钟线
- 日线非价格字段补源：StockDB 仅补 `turnover_rate` / `amplitude` / `pct_change`，不作为完整 OHLCV 价格 fallback
- 股本/估值补源：StockDB 可补 `total_shares` / `float_shares` / `pe_ttm` / `pb`，但不补 `listed_date`
- 北向资金
- 龙虎榜
- 公告 / 新闻事件
- **板块/行业归属与板块热度基础数据**（至少满足 `crowded_momentum_terminal` 的输入需求）

### 9.1 模拟交易数据流

模拟交易分两条执行链路：**每日收盘决策** 和 **盘中实时执行**。

#### 9.1.1 每日收盘决策（Daily Execution）

```
PaperTradingScheduler 守护线程 → 每个交易日 15:00 后触发
    ↓
  ┌─ AkShare API → 日线 + 北向标的级(短熔断) + 龙虎榜(短熔断) ────────┐
  │  GM Provider → [fallback] pytdx / BaoStock → 分钟线（TimescaleDB minute_bars 缓存）│
  │  EventProvider → 公告事件 + LLM 评分               │
  └────────────────────┬───────────────────────────────┘
                       ↓
              Factor Engine 计算因子值
                       ↓
              Strategy 评估信号
                       ↓
              Signal Aggregator 聚合决策
                       ↓
              ┌─ 有交易信号? ─┐
              │ Yes           │ No
              ↓               ↓
     bridge_adapter      记录快照
     发送模拟订单         继续等待
               ↓
     记录本地交易投影
     通过 bridge 账户状态回填持仓投影
```

#### 9.1.2 盘中实时执行（Intraday Execution）

```
PaperTradingScheduler → GMT+8 交易时段按 60s 触发；盘中交易强制常开，不提供关闭配置
    ↓
  持仓同步 + 未终态订单对账 + 本地持仓加载
    ↓
  IntradayLoadGuard.begin_tick()
    ├─ Closed：正常评估，按动态预算裁剪候选
    ├─ Half-Open：小预算探测，轻策略 + 缓存优先
    └─ Open：保护模式，只做退出/止损/订单对账/持仓同步，不开新仓
    ↓
  读取当日 strategy_group_candidate_snapshot（snapshot-only）
    └─ execution candidates ∪ 当前持仓；缺当日快照时只保留持仓做保护性处理
    ↓
  按 candidate_budget 裁剪候选（持仓标的永远优先）
    ↓
  RealtimeMarketDataProvider 批量预取快照
    └─ bridge `/quotes/snapshot` → PyTDX 批量快照
    ↓
  按剩余 deadline 分级启用数据层
    ├─ 基础层：实时快照 + 日线缓存
    ├─ 分钟线层：minute_bars
    ├─ 板块层：sector_data
    ├─ 低频资金/席位层：northbound / dragon_tiger
    └─ 外部重数据与开仓层：events / xueqiu_hot_stock / new_entries
    ↓
  逐候选评估：因子计算 → Strategy 评估 → Signal Aggregator 聚合
    └─ 候选循环持续检查 deadline，必须为订单、同步和收尾预留时间
    ↓
  _is_now_in_market_session() 二次校验（GMT+8）
    ↓
  ┌─ entry/exit 信号? ─┐
  │ Yes                │ No
  ↓                    ↓
  bridge_adapter       跳过
  发送模拟订单
    ↓
  清理 prefetch cache
```

盘中过载只由周期执行健康度判定，不由候选数量直接触发：

- `cycle_duration_seconds / interval_seconds` 超过阈值、`cycle_lag_seconds` 超过一个调度周期、周期耗时 EWMA 连续偏高、关键
  provider 超时、或候选循环因 deadline 预留而提前中止，才计入负载失败。
- `candidate_budget` 是按时间预算和单标的评估耗时推导出的结果；候选数超过预算只记录为预算裁剪，不记录为 overload。
- `paper_trading_intraday_runtime_candidate_limit` 保留，但语义是动态候选预算上限，不再是 overload 触发阈值。
- Open 不是停止盘中交易，而是暂停新增风险暴露；持仓同步、订单对账、退出、止损和已有卖单保护必须继续执行。

盘中负载状态机：

| 状态          | 运行模式                   | 行为                                        |
|-------------|------------------------|-------------------------------------------|
| `closed`    | `normal`               | 正常执行；按动态预算裁剪候选；数据层按 deadline 剩余逐级启用       |
| `half_open` | `probe`                | 小预算探测；轻策略和缓存优先；连续健康后恢复 `closed`           |
| `open`      | `protective_exit_only` | 保护模式；只处理持仓、退出/止损、订单对账和持仓同步；禁用新开仓与外部重数据冷启动 |

盘中数据层降载顺序：

1. 必须保留：持仓同步、订单对账、退出/止损、已有卖单保护。
2. 基础评估层：实时快照、日线缓存、轻量价量策略。
3. `minute_bars`：仅在 deadline 充足时启用；不足时禁用依赖分钟线的策略。
4. `sector_data`：优先读取缓存；时间不足时跳过新拉取。
5. `dragon_tiger` / `northbound`：只用 T-1、短 TTL 或既有缓存；不足时禁用相关策略。
6. `events` / `xueqiu_hot_stock`：盘中优先消费缓存；时间紧张时禁止批量冷启动抓取或 LLM 评分。
7. `new_entries`：Open 保护模式下关闭；Closed / Half-Open 也必须受剩余 deadline 约束。

### 9.2 Run Input Manifest / Query Manifest

系统不做全量本地行情同步，但每次运行必须记录“这次模拟盘到底用了什么输入”。

#### Input Manifest

每个 `paper_trading_session` 至少记录：

- 数据源：AkShare / iTick / event provider / LLM provider
- 查询窗口：日期区间、K 线粒度、事件窗口
- 运行时刻：发起时间、时区、交易日历版本
- 标的池过滤条件：是否排除创业板、ST、停牌等
- 降级策略：缺 1m 数据时是否降级日线、缺事件时是否跳过策略
- LLM 配置：模型名、提示词版本、评分阈值

盘中模拟交易还必须在 `PaperTradingSession.input_manifest` 中记录负载摘要，作为不新增迁移表的运行审计落位：

- 状态与原因：`intraday_load_state`、`intraday_load_mode`、`intraday_load_reason`
- 周期耗时：`cycle_duration_seconds`、`cycle_lag_seconds`、`deadline_ratio`、`ewma_duration_seconds`
- 单标的评估耗时：`per_symbol_eval_ms`、`ewma_per_symbol_eval_ms`
- 候选预算：`candidate_budget`、`next_candidate_budget`、`candidate_count_before_budget`、`candidate_count_after_budget`
- 降载结果：`load_shed_applied`、`disabled_data_lanes`、`partial_evaluation`、`partial_evaluation_reason`

兼容字段 `runtime_candidate_count_before_overload` 与 `runtime_overload_pruned` 可继续保留一版供旧展示读取，但新逻辑不得再依赖“候选数超限即
overload”的语义；新代码优先读取 `candidate_count_before_budget`、`candidate_count_after_budget` 与 `load_shed_applied`。

#### Query Manifest

对每一次关键外部查询记录：

- 请求的 provider / endpoint
- 请求参数
- 请求时间
- 返回状态（成功 / 限流 / 空数据 / 异常）
- 是否命中缓存（如果后续引入轻量缓存）
- 是否触发降级路径

#### 事件评分冻结

同一 `run` 内，事件类因子（如 `event_score`、`risk_flag`、`dragon_tiger_strength`、`index_rebalance_score`
）必须在第一次生成后冻结到运行快照中，避免因 LLM
模型更新或外部文本变化导致同一 session 重复评估同一交易日得到不同结论。

#### Phase c：生产环境 LLM 强制 + score_method 审计 + 关键词字典 v2 落地（差距报告 §2.1 c）

- **`env=prod` 强制 LLM**：`Settings.require_llm_in_prod` 在 `env=prod` 时返回 True，
  `app/main.py::_enforce_prod_llm_requirement` 在 `init_db()` 之后、调度器启动之前校验 `settings.llm_enabled`，未配置则抛
  `RuntimeError` 阻断启动。`dev` / `staging` 保持允许未配（便于 CI 与本地）。
- **`score_method` 审计字段**：`event_provider.score_events` 为每条 `EventScoreResult.llm_response` 写入
  `score_method ∈ {llm, llm_disabled_keyword, llm_budget_exceeded_keyword, llm_call_failed_keyword, keyword_neutral}`；
  `announcement_event` / `regulatory_risk_suppression` 策略从 `ctx.factor_ctx.event_scores` 动态透传到
  `StrategyResult.detail.score_method`（读不到时 fallback 到历史写死值保持兼容）。
  `signal_aggregator._SCORE_METHOD_CLASS_MAP` 把 `llm_disabled` / `budget_exceeded` / `call_failed` 三档归
  `legacy_fallback`，`llm` / `keyword_neutral` 归 `rule_based`，使决策快照 `score_method_legacy_fallback_ratio` 对 event
  类策略能真实反映 LLM 链路健康度。
- **关键词字典 v2**：`app/services/data/event_keywords.json` 接管 regulatory（40+ 词，4 档分级：立案 / 处罚 / 警示 /
  问询）、announcement_positive（30+ 词）、announcement_negative（30+ 词）、index_rebalance（10+ 词）。`_load_keywords_v2()` 模块
  import 时加载，JSON 缺失 / 解析失败自动降级到现有 v1 硬编码列表并打 WARN，不阻断启动。`_classify_event_v2`
  实现最长命中词优先（解决"终止收购"被粗分到正向的陷阱）与多词增益，旧 `_classify_event` 签名保持不变作为 v2 兜底。

#### 稳定存储规则

Phase 1 统一采用以下落位：

- `paper_trading_session`：存放聚合级 JSON 快照（`group_snapshot`、`strategy_fingerprints`、
  `provider_manifest`、`action_policy_snapshot`、`input_manifest`）
- `run_query_record`：一条关键查询一条记录
- `event_score_snapshot`：一条事件评分结果一条记录

不允许在实现阶段再把这批对象改成“有的放 JSON、有的放日志文件、有的根本不持久化”的混合方案。

### 9.3 `gmtrade_bridge` 边界与账务真相源

本阶段 `gmtrade_bridge` **不是可选适配器，而是模拟交易执行与账户状态的唯一事实源**。

因此：

- 本系统负责：策略评估、信号生成、交易意图、分析快照、收益归因
- `gmtrade_bridge` 负责：订单提交、成交状态、账户资产、真实模拟持仓
- `paper_trade` / `paper_position` / `paper_daily_snapshot` 在本系统中是 **tracking projection（分析投影）**，不是事实账本

统一对账点：

1. 下单后：记录请求与 bridge 返回的订单 ID
2. 成交后：以 bridge 回报更新本地交易投影
3. 收盘后：以 bridge 资产/持仓快照更新本地 `paper_position` / `paper_daily_snapshot`

禁止在本系统中脱离 bridge 独立维护另一套“更权威”的现金/持仓账本。

#### 9.3.1 当前访问链路（2026-04-18 校准）

当前线上访问链路固定为：

```
q_hunter_app (Docker, qh)
  → bridge_adapter / HTTP
  → host.docker.internal:47001
  → qh 宿主机 FRP 映射
  → frps / frpc 转发
  → Windows:4400 gmtrade_bridge
  ├→ gm.api / gmtrade SDK
  │  → 掘金终端本地行情/交易服务 (当前 serv_addr=127.0.0.1:7001)
  └→ StockDB 代理路由 /stockdb/*
     → Windows 本机 stockdb.exe (127.0.0.1:7899)
```

其中：

- `q_hunter_app` 容器内通过 `GMTRADE_BRIDGE_BASE_URL=http://host.docker.internal:47001` 访问宿主机映射端口。
- Windows 侧 `gmtrade_bridge` 是 **唯一 bridge 边界**；FRP 只负责端口转发，不承载业务逻辑。
- `gmtrade_bridge` 内部同时承接三类能力：
    - `gmtrade`：订单、资产、持仓
    - `gm.api`：终端行情、交易日历、只读查询
    - `stockdb.exe`：本地历史日线与股本/估值字段代理，仅用于数据质量补源，不参与实时快照主链路和交易事实源

#### 9.3.2 本次排障沉淀的有效判断

2026-04-18 针对 bridge 异常链路的排查，确认了以下可复用结论：

- `/health` 成功仅代表 bridge 进程在线，**不能**证明 `gm.api` 只读查询链路可用。
- `/terminal/health` 与 `/quotes/snapshot` 成功，仅能证明“终端行情探活链路”可用，**不能**覆盖 `query_executor`
  所走的只读查询导入路径。
- 若同时出现以下特征：
    - `/health` 正常
    - `/terminal/health` 正常
    - `/quotes/snapshot` 正常
    - `/account` 正常
    - 但 `/market/current`、`/instruments/trading-dates` 返回 500

  则应优先怀疑 **Windows 侧 bridge 启动上下文/包导入路径**，而不是优先怀疑 qh→Windows 的网络链路、FRP、token 或掘金终端本身。
- 本次实际 traceback 已确认过一类高频故障特征：

  ```
  ModuleNotFoundError: No module named 'gmtrade_bridge'
  ```

  该错误发生在 `main.py` 的 `_execute_readonly_query_with_http_mapping()` 导入
  `from gmtrade_bridge.query_executor import execute_query` 时，说明 bridge 进程是以“脚本模块”而非“包上下文”启动，导致只读查询链路独占性报错。

### 9.4 Bridge Adapter Contract

为了让 `gmtrade_bridge` 真正成为可对接边界，而不是口头上的“事实源”，本系统侧必须冻结桥接契约。

#### 写接口

- `place_order(intent)`：提交订单
    - 必须包含 `idempotency_key`
    - `intent` 最少包含：`session_id`、`symbol`、`side`、`quantity`、`price_mode`、`limit_price(optional)`、
      `source_decision_id`
    - 返回 `bridge_order_id`、接单状态、错误信息

#### 读接口

- `get_order(bridge_order_id)`：查询订单状态
- `list_positions(session/account)`：查询持仓
- `get_account_snapshot(session/account)`：查询现金与总资产
- `get_stockdb_health()`：查询 Windows 本机 `stockdb.exe` 可用性与数据新鲜度（`data_asof_date` / `trade_day_lag` / `freshness_status`）
- `get_stockdb_daily_bars(symbol, start_date, end_date)`：读取 StockDB **原始未复权**日线（`actual_adjust=none`）；q-hunter 当前仅用于补 GM 日线缺失的 `turnover_rate` / `amplitude` / `pct_change`
- `get_stockdb_share_info(symbol, trade_date)` / `batch_get_stockdb_share_info(symbols, trade_date)`：单票诊断 + 批量（≤200）读取股本/估值/市值，用于 `security_instruments` 与 `daily_basic_snapshots` 补源
- `get_stockdb_minute_bars(symbol, start_date, end_date)`：原始 1m experimental/shadow，默认启用读、写库关；**仅手动** observe skill/API 采样，warmup 不自动跑；`ready_for_minute_write` 在覆盖率/5 日 blockers 清空前强制 false

#### 9.4.1 运行探针与最小验活集合

为了区分“bridge 在线”和“bridge 全链路可用”，Windows 本机与 qh 容器侧的最小验活集合应固定为：

1. `GET /health`
2. `GET /terminal/health`
3. `GET /quotes/snapshot?symbol=SHSE.600000`
4. `GET /market/current?symbol=SHSE.600000`
5. `GET /instruments/trading-dates?exchange=SHSE&start_date=YYYY-01-01&end_date=YYYY-12-31`
6. `GET /account?account_id=...`
7. `GET /stockdb/health`（仅用于数据质量补源验活；失败不应影响交易健康判断）

解释：

- 1/2 用于确认 bridge 进程在线、终端行情探活可达；
- 3 用于确认快照主链路可用；
- 4/5 用于覆盖 `query_executor` 的只读查询路径；
- 6 用于确认 `gmtrade` 账户/持仓链路可用。
- 7 用于确认 StockDB 本地补源可用；该探针只影响数据质量观察，不影响交易事实源判断。

若 1/2/3/6 正常而 4/5 失败，优先检查 bridge 启动方式与 Python 包导入上下文。若仅 7 失败，优先检查 Windows `stockdb.exe` 与 `数据更新.exe`，不得直接判定 gmtrade bridge 交易链路不可用。

#### 9.4.2 Windows 启动约束（2026-04-18 校准）

Windows 侧 `gmtrade_bridge` 当前采用 `uvicorn main:app` 启动，但由于 `main.py` 内部存在绝对导入：

```python
from gmtrade_bridge.query_executor import execute_query
```

因此启动时必须同时满足两点：

1. 工作目录位于 `C:\Users\Administrator\Downloads\gmtrade_bridge`（保证 `uv run` 使用项目自己的 `.venv`）
2. `PYTHONPATH` 包含其父目录 `C:\Users\Administrator\Downloads`（保证 `gmtrade_bridge` 包名可见）

当前已验证可用的启动脚本形态为：

```bat
@echo off
cd /d "C:\Users\Administrator\Downloads\gmtrade_bridge"
set PYTHONPATH=C:\Users\Administrator\Downloads
uv run python -m uvicorn main:app --host 0.0.0.0 --port 4400
```

若改为直接在父目录执行 `uv run python -m uvicorn gmtrade_bridge.main:app ...`，则需要额外保证该目录下存在可解析到
`uvicorn` 的项目环境；否则会退化为使用全局 Python 并触发 `No module named uvicorn`。

#### 订单状态归一化

bridge 返回状态统一映射为：

- `pending`
- `partially_filled`
- `filled`
- `cancelled`
- `rejected`
- `expired`

#### 重试与幂等规则

- 读接口允许自动重试
- 写接口默认**不自动重放**
- 只有当 `idempotency_key` 相同且 bridge 明确确认“上一笔未受理”时，才允许安全重试
- session 失效导致的写失败，默认在本地记为 **submission result = `submission_unknown`**，进入人工/后续对账，而不是自动再次发单

> `submission_unknown` 不是订单终态，而是本地桥接层的提交结果状态；订单终态仍只允许 `pending` / `partially_filled` /
`filled` / `cancelled` / `rejected` / `expired`。

#### 对账节奏

至少在以下节点进行对账：

1. 下单后立即记录 ack
2. 当日盘中按固定轮询频率查询未终态订单
3. 收盘后执行账户与持仓快照对账

---

## 10. 技术栈

| 层级     | 技术选型                                         | 说明                                                                    |
|--------|----------------------------------------------|-----------------------------------------------------------------------|
| Web框架  | FastAPI                                      | 保持不变                                                                  |
| ORM    | SQLAlchemy 2.0                               | 保持不变，使用 Mapped 风格                                                     |
| 数据库    | TimescaleDB（PostgreSQL 协议兼容）                 | psycopg 驱动；日快照与 `minute_bars` 已 hypertable 化                          |
| 行情数据   | AkShare                                      | 日线、交易日历、北向标的级、龙虎榜、A股列表；北向/龙虎榜带短熔断                                     |
| 历史分钟线  | GM Provider + pytdx + BaoStock + TimescaleDB | GM 前置，pytdx/BaoStock 回退；TimescaleDB `minute_bars` 持久化 + 预下载           |
| 实时行情   | bridge `/quotes/snapshot` + pytdx            | 盘中实时快照主链路；Eastmoney 实时源已从主链路移除                                        |
| 行业分类   | BaoStock                                     | 证监会行业分类主路径；东财行业板块接口已移除                                                |
| 缓存层    | 内存 dict + Redis + 磁盘降级                       | 日线/静态数据跨进程共享，Redis 不可用时回退本地缓存                                         |
| 公告数据   | 巨潮资讯网 HTTP API + AkShare                     | 巨潮首选，AkShare 降级                                                       |
| L2数据   | iTick API                                    | 预留接口，初期可选                                                             |
| 事件分类   | 关键词规则引擎 + LLM 精判                             | 公告标题关键词分类 + OpenAI 兼容 LLM 情感评分 + 评分冻结                                 |
| LLM集成  | OpenAI 兼容协议                                  | 事件精判评分，支持 OpenRouter/DeepSeek/通义千问等兼容 API                             |
| 盘中负载保护 | circuitbreaker + 内部适配层                       | `IntradayLoadGuard` 封装 Closed / Open / Half-Open 状态机，业务代码不直接依赖第三方 API |
| 数值计算   | pandas + numpy                               | 因子计算                                                                  |
| 定时任务   | 自定义 daemon thread scheduler                  | 模拟交易定时执行（每日调度 + 盘中轮询 + 恢复补执行）                                         |
| 模拟交易执行 | gmtrade_bridge                               | 保持现有实现，通过 HTTP 接口对接                                                   |

---

## 11. 与旧系统的对比

| 维度   | 旧系统                 | 新系统                                    |
|------|---------------------|----------------------------------------|
| 数据模型 | 1400+ 行，20+ 表       | 精简核心表 + 审计/快照表                         |
| 策略定义 | JSON配置 + 编译器 + 版本控制 | Python类 + 注册表                          |
| 服务层  | 18个服务文件             | 5个服务文件                                 |
| API  | 8个路由模块              | 4个路由模块                                 |
| 执行流  | 状态机 + 编排器 + 人工审核    | 简单的信号聚合 + 直接执行                         |
| 数据存储 | 本地缓存所有交易数据          | 按需 API 查询 + Redis/TimescaleDB 持久缓存核心数据 |
| 策略创建 | 用户可自定义              | 仅内置策略组合                                |

---

## 12. Delete List（必须删除，不做兼容）

以下能力与本次重构目标不符，Phase 1 直接删除，不保留兼容层：

### 12.1 旧 API 面

- `app/api/event_sources.py`
- `app/api/events.py`
- `app/api/execution.py`
- `app/api/orchestration.py`
- `app/api/realtime.py`
- `app/api/historical_eval.py`
- `app/api/signals.py`
- `app/api/dashboard.py`
- `app/api/mvp.py`
- `app/api/simulator.py`
- 旧 `app/api/strategy.py`（以新的内置策略查询 API 替代）

### 12.2 旧服务面

以下类型整体退出：

- 策略编译与版本控制：`strategy_compiler_service.py`、`strategy_registry_service.py`、`strategy_service.py`、
  `strategy_seed_service.py`
- 编排/状态机/人工审核：`orchestration_service.py`、`execution_orchestrator_service.py`、`manual_review_service.py`、
  `guard_engine_service.py`、`income_engine_service.py`、`decision_engine_service.py`
- 本地实时循环与同步：`realtime_loop_service.py`、`data_ingest.py`、`pipeline_runner.py`、`myquant_status_poller.py`
- 旧执行控制：`execution_intent_service.py`、`execution_sync_service.py`、`execution_control_service.py`、
  `order_plan_service.py`、`auto_trade_dispatcher.py`
- 历史评估桥接层：`historical_strategy_adapter.py`、`event_backtest_bridge.py`、`historical_replay_service.py`、
  `historical_eval_view_service.py`

### 12.3 旧数据模型

以下模型类型整体退出：

- StrategySpec / StrategyVersion / StrategyParameterSet / StrategyDataRequirement / StrategyExtensionBinding
- OrchestrationRun / StrategyRunInstance / StrategyStateTransition
- GuardDecision / GuardEnvelope / IncomeDecision / FinalDecision
- ManualReviewTask / ManualReviewTaskAction
- 与旧纸面交易体系强耦合、且无法与新策略组语义对齐的表结构

### 12.4 暂不删除但不重构

- `gmtrade_bridge/`：保留现状，仅作为 Phase 1 的外部边界
- `docs/q_hunter/`：作为策略来源参考，不参与运行

---

## 13. Phase 1 Enable Matrix（冻结基线）

为同时满足"覆盖文档中的策略实现思路"和"Phase 1 可落地"，当前冻结基线采用 **17 个全量注册，其中 11 个 enabled、6 个
experimental** 的方案（2026-05-08 起从 13 enabled / 4 experimental 调整为 11 enabled / 6 experimental）。

> **2026-04-04 更新**：Wave 1~5 + 板块龙头扩散链路全部打通，8 个策略从 experimental 升级为 enabled。详见
> `strategy-enablement-analysis.md`。
>
> **2026-05-08 整改**：`northbound_flow` 与 `index_rebalance` 因数据源长期不可用（详见顶部说明），从 enabled 降级为
> experimental，避免它们继续以 enabled 占用组合权重；hunt enabled 数量从 8 退为 6，全表从 13 退为 11。

### 13.1 全量注册（17 个都在注册表中可见）

- 所有 11 个 hunt + 6 个 avoid 都有元信息、依赖因子和启用状态
- API 可查询完整策略目录
- Phase 1 仅允许 `enabled=true` 的策略加入任何可保存的策略组；`experimental` 只在策略目录中可见，不允许入组

### 13.2 当前启用状态（11 个 enabled / 6 个 experimental）

> **"事实信号贡献"列说明**：来源 `docs/datasource/data-source-registry.md` §二"运行期隐形缺失 / 近零贡献清单"（session 2
> 样本 144 条，窗口 2026-04-10 ~ 2026-04-24）+ `strategy-enablement-analysis.md` 统计。
> 目的是把"**启用 ≠ 有效**"明示出来，避免 `group-recommendations.md` 推荐组以这张表为 contract 却忽略运行事实。
> 取值：✅（近期样本有贡献）/ ⚠️（部分样本 missing_data 或局部缺口）/ ❌（近零贡献：100% missing_data 或 100% not_triggered 0 分）/
> —（新上线、样本不足）。

| 策略编码                           | 类别    | 主要依赖                                   | 当前状态                                                                                                                                                                                                                                                                               | 事实信号贡献（样本口径）                                                                                                              |
|--------------------------------|-------|----------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------|
| `opening_auction_continuation` | hunt  | 日线                                     | enabled                                                                                                                                                                                                                                                                            | ✅ 有贡献（得分集中在 0.53 附近，详见 §14.1 已记录的优化点）                                                                                     |
| `hidden_accumulation`          | hunt  | 日线（分钟线降级可运行）                           | enabled                                                                                                                                                                                                                                                                            | ⚠️ 局部 4 次 `missing_data`（快照/股本字段局部缺失），其余样本有贡献                                                                             |
| `tail_execution_continuation`  | hunt  | GM Provider / pytdx / BaoStock 5 分钟线   | enabled                                                                                                                                                                                                                                                                            | ⚠️ 分钟线尾盘量比 5 次 `missing_data`（"minute_bars 为 None"），其余样本有贡献；2026-05-08 起仅 14:50~14:55 窗口内派发 OPEN/ADD                      |
| `announcement_event`           | hunt  | 巨潮公告 + LLM 评分                          | enabled（依赖 LLM；`LLM_PROVIDER_TYPE=disabled` 时退化关键词粗分；`llm_call_budget_per_run=200` 语义为事件条数（非 batch 数），超预算时按 `_LLM_PRIORITY_ORDER = (regulatory, announcement_negative, announcement_positive, index_rebalance)` 稳定排序截断；需通过 `target_symbols = execution_candidates ∪ positions` 过滤） | ❌ 100/100 `missing_data`（事件 provider 返回空或仍是骨架占位；公告源本身 qh 可用，但事件抽取/评分链路未形成有效策略输入）                                          |
| `dragon_tiger`                 | hunt  | 龙虎榜（短熔断；分钟线可降级）                        | enabled；2026-05-09 阈值改造：`default_params={"min_net_buy_m":3000, "min_cross_section_pct":0.85}`，TRIGGERED 判定由同日横向分位主导（只保留当日龙虎榜净买入前 15%），冷启动回退绝对阈值；`detail.score_method ∈ {cross_section_pct, legacy_no_cross_section}`                                                               | ❌ 改造前 100/100 `not_triggered`（2026-05-08 样本），样本强度 0；改造后需在 session 3 抽样验证"TRIGGERED 率从 ≈ 0 回到每日 top 5 ~ 15 只稀缺触发"          |
| `sector_leader_diffusion`      | hunt  | BaoStock 行业映射 + 龙虎榜 + 北向 + 板块统计        | enabled                                                                                                                                                                                                                                                                            | ❌ 近零贡献：36 次 `missing_data`（"无板块归属数据"）+ 64 次 `not_triggered` + 非零贡献为 0（板块归属/题材语义覆盖不足）                                      |
| `false_breakout_trap`          | avoid | 日线                                     | enabled                                                                                                                                                                                                                                                                            | — 新 HHV20 结构过滤，样本维度未单独统计                                                                                                  |
| `high_distribution_divergence` | avoid | GM Provider / pytdx / BaoStock 5 分钟线   | enabled                                                                                                                                                                                                                                                                            | — 同上                                                                                                                      |
| `crowded_momentum_terminal`    | avoid | 日线/板块热度                                | enabled                                                                                                                                                                                                                                                                            | — 同上；`intraday_executable=False`，仅 daily 结盘后运行                                                                            |
| `machine_oscillation_harvest`  | avoid | 日线（分钟线降级可运行）                           | enabled                                                                                                                                                                                                                                                                            | — 同上                                                                                                                      |
| `regulatory_risk_suppression`  | avoid | 巨潮公告 + LLM 评分                          | enabled；2026-05-08 Phase B-14 起 `avoid_severity="hard_exit"` 覆盖组级 `avoid_policy=block_only`                                                                                                                                                                                        | ❌ 与 `announcement_event` 同源（事件评分链路），运行期 100% `missing_data` 同步传导；恢复依赖 `event_provider` 可用性                                |
| `northbound_flow`              | hunt  | 北向标的级（AkShare 长期 stale，2026-05-08 起降级） | experimental（data_source_unavailable，2026-05-08）                                                                                                                                                                                                                                   | ❌ 降级前 100/100 `missing_data`（AkShare `stock_hsgt_hold_stock_em` 长期返回 2024-08-16 历史快照，provider 7 天 lag 阈值降级为 MISSING_DATA） |
| `index_rebalance`              | hunt  | 巨潮事件 + 北向（缺稳定调仓事件源，2026-05-08 起降级）     | experimental（data_source_unavailable，2026-05-08）                                                                                                                                                                                                                                   | ❌ 降级前 100/100 `not_triggered` 且 0 分（只有指数成分快照，没有稳定调仓事件输入）                                                                  |
| `impact_sweep_recovery`        | hunt  | 逐笔 / OFI                               | experimental（依赖 tick_data）                                                                                                                                                                                                                                                         | — 未实现（`UnimplementedStrategy` 占位）                                                                                         |
| `liquidity_crash_recovery`     | hunt  | 盘口/分钟线/事件                              | experimental（依赖 tick_data）                                                                                                                                                                                                                                                         | — 未实现（`UnimplementedStrategy` 占位）                                                                                         |
| `intraday_execution_follow`    | hunt  | 连续 ABR / 分钟线                           | experimental（依赖 tick_data）                                                                                                                                                                                                                                                         | — 未实现（`UnimplementedStrategy` 占位）                                                                                         |
| `liquidity_toxicity_alert`     | avoid | L2 / VPIN / Spread                     | experimental（依赖 L2）                                                                                                                                                                                                                                                                | — 未实现（`UnimplementedStrategy` 占位）                                                                                         |

> **关键观察（"启用 ≠ 有效"的落地呈现）**：当前 11 个 enabled 策略中，`announcement_event` / `dragon_tiger` /
`sector_leader_diffusion` / `regulatory_risk_suppression` 在 qh 样本上事实贡献 ≈ 0；真正稳定贡献信号的 enabled hunt 收敛到
`tail_execution_continuation` / `opening_auction_continuation` / `hidden_accumulation`（共 3 个）。
`group-recommendations.md` 三组 JSON 入参已在 2026-05-08 止血公告里把 `northbound_flow` / `index_rebalance` 的 `enabled`
> 置为 `false`，但 `announcement_event` / `dragon_tiger` / `sector_leader_diffusion` 保留为权重成员；它们的"事实贡献 ≈ 0"
> 属于需持续治理的 P0 运行期问题（见差距报告 §2.1）。
>
> **与 `docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md` §3.2 的关系**：§3.2 建议"在 §13.2
> 下方加一列'事实信号贡献'，记录 data-source-registry.md 近零贡献表"已在本节落地。`docs/q_hunter/*.md` 5 份 LLM 报告 +
> architecture.md + 实现状况的三层失同步，由 `docs/q_hunter/README.md` 表 1（PRD 概念 → registry code → 实现状态）统一收敛。

> `experimental` 表示：完成注册与契约建模，但默认不进入模拟盘正式可选列表。当前 6 个 experimental 中：
> - 4 个依赖 `tick_data` / L2（Phase 3，外部数据源未接入）；
> - 2 个为 2026-05-08 整改降级（数据源在 qh 环境长期不可用，等待替代源接入或主链恢复）。

### 13.3 后续进入条件

#### 13.3.1 tick / L2 类（4 个）

以下条件满足后，推进 `impact_sweep_recovery` / `liquidity_crash_recovery` / `intraday_execution_follow` /
`liquidity_toxicity_alert` 转正：

- 免费或低成本逐笔/L2 数据源接入稳定（如 iTick / QMT）
- 实现 `abr`（主动买入比）因子
- 编写 4 个策略评估逻辑

> 2026-07-30 更新：StockDB 在线 MCP `get_ticks`/`get_call_auction` 复测可用（盘后更新的历史 tick + 五档竞价，非实时流），可先行支撑 `abr` 因子的**离线可行性研究**；盘中实时逐笔仍缺源，转正条件不变。见 `docs/harness/stockdb-mcp-integration-plan-20260730.md` P2。
> 2026-07-31 更新：研究通道已落地为 `scripts/stockdb_mcp_tick_research.py`（样本只落 `data/research/stockdb_mcp/`，不写生产表），输出 `abr` 离线可计算性判定；**实时源缺口仍是硬阻塞**，4 个策略维持 EXPERIMENTAL。

#### 13.3.2 数据源不可用类（2 个，2026-05-08 整改）

- `northbound_flow`：AkShare `stock_hsgt_hold_stock_em` 主链恢复实时快照（不再返回 2024-08-16 历史值），**或** 接入雪球 /
  东财 / 港交所替代源；满足后通过 7 天 lag 阈值即可在 registry.py 中改回 ENABLED；
- `index_rebalance`：接入指数调仓事件源（成分 diff 公告解析或交易所定期发布事件流），并能产出 `index_rebalance_score > 0`
  的非零分布；满足后改回 ENABLED。
  > 2026-07-31 更新：调仓事件源已具备——StockDB 在线 MCP `get_index_stocks(index, date)` 月末成分 diff 落
  > `index_constituent_events` 表（`stockdb_mcp_mirror_service.mirror_index`）。**尚未解冻**：策略当前只消费公告事件
  > 链路中的 `event_type=index_rebalance`，需先把镜像事件接入事件链路或改写策略输入，并验证
  > `index_rebalance_score` 非零分布。

### 13.4 StockDB 在线 MCP 镜像消费模式（2026-07-31 接入）

在线 MCP 无 SLA（实测出现 23 分钟全工具 500 后自愈），因此**架构上不允许任何消费方直连**：

```
盘后 19:30–次日 08:30 宽窗重试
  StockDBMcpMirrorScheduler → StockDBMcpMirrorService → StockDBMcpProvider → 在线 MCP
                                        ↓ 写入
     镜像表（money_flow_daily / billboard_daily / index_weight_snapshots /
             index_constituent_events / daily_basic_snapshots / security_instruments）
                                        ↓ 只读（带 data_asof_date 新鲜度门控）
     因子 / 策略 / 选股过滤（盘中链路完全不触达 MCP）
```

三条不可让渡的约束：

1. **消费方只读镜像**：MCP 中断只会表现为"镜像更新延迟"，不会成为链路故障；
2. **陈旧即缺失**：`data_asof_date` 交易日 lag 超阈值（资金流 >2、估值 >3）一律按 MISSING_DATA 处理，
   不用陈旧值冒充新值——降级后的行为与关闭 `STOCKDB_MCP_ENABLED` 完全一致；
3. **不与本地 StockDB 混线**：MCP provider 独立于 `StockDBProvider`，不经 gmtrade_bridge，
   不修改任何既有 base_url（bridge 只服务本地 stockdb.exe）。

维度角色定位、护栏参数与验收判定见 `docs/datasource/data-source-registry.md` §17 与
`docs/harness/stockdb-mcp-integration-plan-20260730.md` §8。

---

## 14. 核心故事线优化点清单（2026-04-10）

基于对代码实现的全面审查，距离核心故事线 **内置策略库 → 策略组合编排 → 模拟交易实测 → 收益追踪**
的完整闭环，各环节仍有以下优化空间：

### 14.1 内置策略库

| 优化点                                | 现状                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | 影响              | 优先级        |
|------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------|------------|
| 策略评分区间分布不均                         | `opening_auction_continuation` 得分固定在 0.53 附近，几乎永远处于 HOLD 区间                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | 策略组实际只有少数策略驱动决策 | 高          |
| 策略 MISSING_DATA 无区分                | 策略因无数据返回 MISSING_DATA 与策略因逻辑未触发返回 NOT_TRIGGERED 在聚合器中处理不同，但前端/日志缺乏区分                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | 难以判断是数据问题还是策略问题 | 中          |
| ~~aggregator 的 MISSING_DATA 行为单一~~ | ✅ 已落地（2026-05-08，Phase B-17，差距报告 3.6）：`action_policy` 新增 `missing_data_policy ∈ {tolerant, strict, weighted_penalty}`（默认 `tolerant` 等价历史行为）。`strict` 把 avoid MISSING_DATA 视为 TRIGGERED 并参与 `avoid_severity` / 组级 `avoid_policy` 分级（hunt MISSING_DATA 仅在 `absolute_contribution` 下进入分母，保持 `triggered_relative` 语义）；`weighted_penalty` 按缺失权重比例线性下调 hunt `norm_score`（`penalty = missing_weight / total_weight(incl. missing)`，`norm = raw_norm × (1 - penalty)`）。aggregator 的 `detail` 新增 `missing_data_policy` / `raw_norm_score` / `missing_hunt_weight_ratio` / `avoid_missing_data_escalated` 诊断字段；service 层 `_validate_action_policy` 拒绝非字符串 / 未知值，两级互补                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    | -               | -          |
| ~~legacy_score 与横向分位混用缺乏统一口径~~     | ✅ 已落地（2026-05-08，Phase B-16，差距报告 3.5）：`StrategyMeta` 新增 `score_normalization: "percentile_preferred" \| "rule_based_0_1"`（默认 `percentile_preferred`）。4 个 rule_based 策略精确标注：`announcement_event` → `event_score_0_1` / `index_rebalance` → `rebalance_score_0_1` / `regulatory_risk_suppression` → `rule_based_0_1` / `tail_execution_continuation` → `legacy_no_history`；其余 9 个 enabled 策略保持 `percentile_preferred`（优先 rolling_pct_60d / cross_section_pct，冷启动样本 <30 退化为 legacy_fallback / legacy_no_cross_section）。`signal_aggregator.classify_score_method` 把 8 个已知 `score_method` 字符串归并到 3 个审计类目 `percentile_dynamic` / `rule_based` / `legacy_fallback`（加上 `unknown` 兜底）；`_collect_score_method_diagnostics` 在 hunt-triggered 分支为 `detail` 增补 5 个字段：`score_methods` / `score_method_classes` / `score_method_class_counts` / `score_method_mixed` / `score_method_legacy_fallback_ratio`。`score_method_mixed=True` 表示本次加权同时混合 >=2 个 known class（例如 percentile_dynamic + rule_based 或 percentile_dynamic + legacy_fallback），下游决策快照 / 归因层可据此打审计标签；`unknown` 类目不参与 mixed 判定，避免新增 score_method 时误告警。诊断字段不改变 `verdict` / `hunt_score` 数值（`score_method_legacy_fallback_ratio` 纯诊断，不做惩罚，避免隐式双重加权）。legacy 分支保留为冷启动兜底（`percentile_preferred` 策略在样本 <30 时仍可产出信号），后续若再观察到 legacy 长期占比过高，可在不变聚合器合约的前提下加 z-score 归一化层 | -               | -          |
| 4 个 experimental 策略无实现             | `impact_sweep_recovery` 等依赖 tick_data，仅有注册无代码                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | 策略库覆盖度受限        | 低（依赖外部数据源） |

### 14.2 策略组合编排

| 优化点                                      | 现状                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | 影响           | 优先级 |
|------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|--------------|-----|
| ~~`triggered_relative` 单策略触发陷阱~~         | ✅ 已落地（2026-05-08，Phase B-13）：`action_policy` 新增 `min_triggered_hunts_for_open` / `min_triggered_hunts_for_add` 两个最小触发数门槛。默认 1 保持向后兼容；设置 >=2 后，即使 `norm_score ≥ open_threshold / add_threshold`，若 `triggered_hunt_count` 不足也会降级为 HOLD，强制多信号共振才允许 OPEN / ADD。聚合器 detail 暴露 `triggered_hunt_count` / `open_ensemble_blocked` / `add_ensemble_blocked` 诊断字段；service 层 `_validate_action_policy` 拒绝非整数 / <1 的配置。门槛不影响 REDUCE / EXIT，避免反向阻塞退出                                                                                                                                                      | -            | -   |
| ~~avoid 强度与 force_exit 缺乏分级~~            | ✅ 已落地（2026-05-08，Phase B-14，差距报告 2.4）：`StrategyMeta` 新增 `avoid_severity: hard_exit \| block_only`（默认 block_only）；`regulatory_risk_suppression` 单独标记为 `hard_exit`，其余 4 个 enabled avoid 保持 `block_only`。`aggregate_signals` 新增 `hard_exit_avoid_codes` 入参，由 `strategy_runtime._collect_hard_exit_avoid_codes` 从注册表派生；hard_exit 命中且 has_position=True 时强制 EXIT，覆盖组级 `avoid_policy=block_only`；force_exit 组历史行为不变。聚合器 detail 暴露 `avoid_severity_resolved` / `hard_exit_avoids` 诊断字段。MISSING_DATA 的 hard_exit 不视为触发；无持仓的 hard_exit 退化为 BLOCK_NEW_ENTRY，避免"无持仓还 EXIT"扰乱语义                          | -            | -   |
| ~~缺乏分批入场 / 时间确认补仓~~                      | ✅ 已落地（2026-05-08，Phase B-15，差距报告 2.5）：`action_policy` 新增 `initial_size_fraction ∈ (0, 1]`（默认 1.0 一次性满仓）。`paper_trading_helpers.compute_buy_quantity` 统一 daily / intraday 的 qty 计算：OPEN（`current_position_value=0`）时按 `initial_size_fraction × max_position_pct × portfolio_value` 缩放首批；ADD 仍按 `max_position_pct` 上限补足到满仓，与 PRD"先 1/3 仓 → 承接确认后加仓"语义对齐。`_validate_action_policy` 拒绝非数字 / <=0 / >1.0 的配置；`_coerce_initial_size_fraction` 非法输入 silent fallback 到 1.0，保持向后兼容。daily 的 `_calc_buy_qty`、intraday 的 `_calc_intraday_buy_qty` 都改为 helper 代理，消除计算口径漂移                                  | -            | -   |
| ~~time_stop_days 未按 holding_period 个性化~~ | ✅ 已落地（2026-05-08，Phase B-15，差距报告 2.6）：`StrategyMeta` 新增 `time_stop_days: int = 0`（默认 0 沿用组级）；8 个 enabled hunt 策略按 PRD 持仓周期标注（intraday→1 / 2-3d→3 / 2-5d→5 / 5-10d→10 等）。`paper_trading_helpers.resolve_remaining_position_entry_info` 返回 FIFO 最早剩余 buy lot 的 `(entry_time, trigger_strategy_code)` 二元组（与 `resolve_remaining_position_entry_time` 共享回放逻辑）；`detect_time_stop_exits` 按 `trigger_code → meta.time_stop_days` 路由到策略级阈值，> 0 覆盖组级、0 / 未知 trigger 沿用组级。组级 0 + 任一策略级 > 0 时也会进入评估路径，关键分支。daily / intraday 的 `_step_apply_time_stop` / intraday lane 都补上 `has_any_strategy_override` 门控 | -            | -   |
| 策略组间无对比评估                                | 三套策略组（均衡/激进/保守）无统一评估面板                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       | 用户难以量化选择哪套组合 | 中   |
| ~~cooldown_days 未实现~~                    | ✅ 已实现：`PaperTradingCandidatesService.is_symbol_in_entry_cooldown` 在 daily / intraday 两条流程的 OPEN / ADD 派发前统一消费 `group.cooldown_days`                                                                                                                                                                                                                                                                                                                                                                                                                                                          | -            | -   |
| ~~尾盘策略与 PRD 14:50 语义脱节~~                 | ✅ 已落地（2026-05-08，Phase B-12）：`tail_execution_continuation` 注解 `intraday_executable=True` + `intraday_windows=(("14:50","14:55"),)` + `execute_in_daily_flow=False`；`StrategyMeta` 新增 `intraday_windows` / `execute_in_daily_flow` 双字段；`FactorContext.now` 透传 wall-clock；`paper_trading_intraday._is_strategy_open_dispatch_allowed` 在派发 OPEN/ADD 前按 meta.intraday_windows 覆盖 group.entry_time_window；daily 流程跳过 `execute_in_daily_flow=False` 的策略避免重复下单                                                                                                                                      | -            | -   |

### 14.3 模拟交易实测

| 优化点                            | 现状                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | 影响                           | 优先级 |
|--------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|------------------------------|-----|
| 每日执行与盘中执行的 action_policy 传递不一致 | `execute_daily` 使用 session 冻结的 `action_policy_snapshot`，`execute_intraday` 直接从 `group` 实体读取 `action_policy`                                                                                                                                                                                                                                                                                                                                                                                                                                                                | 运行时修改策略组配置会导致盘中行为变化但日线路径不受影响 | 高   |
| ~~卖出拒单后无重试机制~~                 | ✅ 已落地（2026-05-07）：`OrderReconcilerService.retry_rejected_orders` 在 intraday tick 内按 60s/180s/540s 指数退避自动重试 broker_rejected (retry_later) / submission_unknown trade，最多 3 次；buy / sell 双方向均覆盖。零新增表 / 零新增字段：复用 `PaperTrade.extra` JSON 字段承载 retry 元数据（attempt / parent / root / terminated_by_child / final_failed），新增 idempotency_key 走 `parent_key + _retry{N}` 后缀绕过 UNIQUE 约束；父 trade 保留原 `order_status`，通过 `retry_terminated_by_child_trade_id` 让 effective order 统计 / blocking sell 检测把它"软排除"；`submission_unknown` 必须先经 `reconcile_orders` 反查 broker 确认无单才允许重试，避免重复下单竞态 | -                            | -   |
| 订单超时未终态清理                      | `reconcile_orders` 仅在执行周期末尾调用，对长期 pending 订单无超时清理                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | 极端情况下订单状态可能永远卡在 submitted    | 中   |
| ~~拒单分类与处置不够自动化~~               | ✅ 已落地（2026-05-07）：`recommended_action == retry_later` 与 `submission_unknown`（经 `reconcile_orders` 反查 broker 确认无单后）由 `retry_rejected_orders` 自动消费；`block_symbol_today` 仍由 `_should_skip_symbol_for_recommended_action` 消费                                                                                                                                                                                                                                                                                                                                                   | -                            | -   |

### 14.4 收益追踪

| 优化点                | 现状                                                                        | 影响                | 优先级 |
|--------------------|---------------------------------------------------------------------------|-------------------|-----|
| 无策略级收益归因           | `paper_daily_snapshot` 只有组合级 portfolio_value / daily_return，无法拆分到策略       | 难以评估哪个策略在赚钱、哪个在亏钱 | 高   |
| 累计收益计算依赖 bridge 快照 | `close_session` 时从最新 `PaperDailySnapshot` 计算 total_return，bridge 不可用时可能缺失 | 会话关闭时可能得到不准确的总收益率 | 中   |
| 无风险调整指标            | 模拟盘仅有 total_return 和 max_drawdown，无 Sharpe、Sortino、胜率等                    | 收益质量无法量化          | 中   |
| 无与基准的对比            | 无沪深 300 / 中证 500 等基准收益对照                                                  | 无法判断策略组是否跑赢市场     | 低   |

### 历史 ops 操作记录

1. 历史快照清理记录（candidate_snapshot v1→v2 删 25 行）—— 4-5 行精简版即可，保留日期 + SQL + 行数 + 不变量。
2. hs300 候选源已移除原因 —— 3-4 行 ADR 注释，列出已清理符号 + 升级 fingerprint v1→v2 的动因。
