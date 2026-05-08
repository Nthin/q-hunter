# Q Hunter 系统重构 - 架构设计

> 本文档定义重构后系统的整体架构、核心概念和数据模型。
>
> 最后更新：2026-05-07（含 Phase B-9 execution_prefilter 解耦 / B-10 IntradayCache 统一 / B-11 决策快照 retention；同日后续整改：B-10 4 处 fetch 直改为 `intraday_lane_call(...)` 删除 4 个 compat wrapper；B-11 在 qh 远端容器一次性提前完成首次 retention 清理）

## 1. 系统定位

一句话描述：**基于 A 股量化交易微观特征的反向策略评估与模拟交易系统**。

系统不是一个通用量化交易平台，而是围绕以下核心故事线运行：

```
内置策略库 → 策略组合编排 → 历史回测评估 → 模拟交易实测 → 收益追踪
```

- **不支持**用户自定义策略（初期），仅提供内置策略
- **不支持**实盘交易，仅支持模拟交易（通过 gmtrade_bridge）
- **不做全量行情同步**，回测时按需从外部 API 查询；分钟线由 GM Provider 前置获取，失败后回退 pytdx / BaoStock，并落到
  TimescaleDB `minute_bars`，由 scheduler
  预下载热点数据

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
| **回测 (Backtest)**        | Historical Backtesting            | 用历史数据模拟策略组的表现，评估收益和风险                  |
| **模拟交易 (Paper Trading)** | Paper Trading / Simulated Trading | 在模拟环境中实时运行策略组，追踪虚拟持仓和盈亏                |
| **标的池 (Universe)**       | Stock Universe                    | 策略扫描的股票范围，默认沪深主板（排除创业板等）               |
| **持仓周期 (Horizon)**       | Holding Period                    | 策略预期的持仓时间范围                            |

---

## 3. 核心架构

```
┌─────────────────────────────────────────────────────────────┐
│                        REST API Layer                        │
│  策略查询 │ 策略组管理 │ 回测运行/查询 │ 模拟交易管理        │
└─────────┬───────────┬──────────────┬──────────────────┬──────┘
          │           │              │                  │
┌─────────▼───────────▼──────────────▼──────────────────▼──────┐
│                      Service Layer                            │
│  StrategyGroupService │ BacktestService │ PaperTradingService │
└─────────┬─────────────┬────────────────┬─────────────────────┘
          │             │                │
┌─────────▼─────────────▼────────────────▼─────────────────────┐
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

- **回测入口已收紧**：`app/schemas/backtest.py` 与 `app/services/backtest_service.py` 双层校验，`universe` 必填且仅接受
  `scope="custom" + stocks`；单次回测最多 5 只股票，且必须全部属于沪深主板；时间区间必须完整落在最近 3 个月内，实际交易日最多
  15 天；不再允许 `scope=all` / `boards` 扩大回测范围。
- **模拟盘采用两层候选池**：业务 universe 为沪深主板全量；盘中执行只消费 `execution candidates ∪ 当前持仓`。Phase A 的
  `execution_prefilter` 已落地：按组使用最近 10 个交易日的换手率 / 成交额做流动性预筛，`execution_candidate_count` 不再固定等于
  `base_coarse_count`；仅当 `daily_bars` 缺表、空表或查询异常时，才自动降级为 `selection_filters_only`。
- **候选池统计接口已上线**：
    - `GET /market-universe/base-snapshot`
    - `GET /strategy-groups/candidate-summary`
    - `GET /strategy-groups/{group_id}/execution-candidates/preview`
- **前端已同步接线**：回测弹窗增加前端预校验（1~5 只、最近 3 个月、最多 15 个交易日）；策略组页展示
  `base_coarse_count / execution_candidate_count / runtime_candidate_count`；策略组详情抽屉展示执行候选与持仓补入明细；模拟盘详情展示
  runtime candidate 摘要。
- **Phase A 性能保护**：`StrategyGroupService` 对股票列表 provider 结果增加 300 秒进程内缓存，减少候选统计与前端重复查询时的外部源压力；持仓相关
  `runtime_candidate_count` 仍按请求实时合成，避免缓存造成盘中持仓口径滞后。
- **THS / AkShare 低频增强已接入**：`AkshareProvider` facade 下 `provider.security_master` 提供主营业务 / 股东高管变动 / 盈利预测能力，`provider.sector` 提供 THS 概念板块映射；`EventDataProvider`
  会把主营业务上下文拼入评分文本，并把股东/高管/盈利预测转成 symbol 级事件进入 `build_symbol_event_view()`；`resolve_symbol_sector_data()`
  以 THS 概念板块优先、BaoStock 行业分类兜底生成 `sector_data`。本轮未接入全球资讯。
- **日线持久化链路已补齐**：`app/db/engine.py:init_db()` 会自动创建 `daily_bars`；`AkshareProvider().bars.get_daily_bars()`（`BarsProvider.get_daily_bars`）
  在命中内存缓存、Redis 缓存、Sina 源或 GM fallback 成功返回日线后，都会将同一份 DataFrame upsert 到 Postgres。Redis
  继续承担缓存职责，`execution_prefilter` 与候选摘要统一读取 `daily_bars` 作为持久化数据源。
- **AkShare provider 拆分完成（2026-05-06）**：原 3586 行 “上帝类” `AkshareProvider` 拆为 1 base + 4 sub-provider 联合 facade。调用方仍以 `AkshareProvider()` 实例化，但访问路径改走子属性 `provider.bars` / `provider.market_flow` / `provider.security_master` / `provider.sector`；facade 内 4 个 sub-provider 共享 `_ProviderCache`、熔断器与 HTTP helper。所有方法签名 / 返回结构 / 缓存 key / TTL 与拆分前一致，provider 能力范围未变。
- **PaperTradingService 拆分完成（2026-05-07）**：原 ~3670 行 `PaperTradingService` 上帝类按职责域拆为 1 base + 6 sub-service（`lifecycle` / `candidates` / `reconciler` / `orders` / `snapshot` / `daily`）+ `paper_trading_helpers` 模块；facade 重写为 ~130 行。调用方实例化方式不变（`PaperTradingService(db)`），所有方法访问改走子属性：`svc.lifecycle.create_session(...)` / `svc.daily.execute_daily(...)` / `svc.daily.execute_intraday(...)` / `svc.reconciler.sync_positions(...)` / `svc.reconciler.reconcile_orders(...)` / `svc.candidates.warmup_enabled_group_candidate_snapshots(...)` / `svc.orders.place_buy_order(...)` 等。Sub-service 通过 `self._service` back-ref 共享 `db / bridge / provider / registry` 与跨域调用；`_execute_daily_impl` 顺手拆为 7 个 `_step_xxx` 子方法（止损检查 / 候选载入 / 市场预加载 / 信号评估 / time_stop / 卖出 / 买入 / 收尾）。所有方法签名 / 返回结构 / 缓存 key / 熔断器与拆分前一致；4 个调用方（`api/paper_trading.py` / `paper_trading_scheduler.py` / `paper_trading_intraday.py` / `cache_warmup_service.py`）共 ~70 处零兼容 shim 全量迁移。
- **任务 #6 模拟盘策略级收益归因 + 多策略组对比（2026-05-07）已落地**：facade 新增 `svc.comparison`（`paper_trading_comparison.py`，~530 行）与 `svc.attribution`（`paper_trading_attribution.py`，~440 行）两个 sub-service。`svc.comparison.compare_sessions(session_ids, normalize='relative', include_closed=False)` 与 `compare_groups(...)` 在共同期窗口对齐后输出 7 个 KPI（cumulative_return / annualized_return / max_drawdown / current_drawdown / sharpe / win_day_rate / calmar），默认 `relative` 归一化（`portfolio_value / baseline_equity`，`baseline_equity<=0` fallback `initial_cash`，再为 0 → warnings + 绝对值），closed session 默认排除并写入 `excluded_session_ids`。归因方法学 = score_weighted：从 `DecisionSnapshot.hunt_signals` 取 `status='ok' && score>0` 的策略按 score 占比加权分摊到新表 `paper_trade_attribution`（trade_id × strategy_code 唯一约束）；buy 路径直接读 hunt_signals，sell 路径 FIFO 沿用同 symbol 上一笔 buy 的权重；任何分支拿不到信号 → 单条 `strategy_code='unattributed'` weight=1.0。归因写入接在 `OrderPlacementService.place_buy_order` / `place_sell_order` commit 之后与 `OrderReconcilerService.apply_trade_pnl_if_possible` 之内，service 内部 try/except + logger.warning，**不**阻塞主交易链路。新增 5 个 API 端点：`GET /comparison/sessions`、`GET /comparison/groups`、`GET /sessions/{id}/strategy-attribution`、`GET /sessions/{id}/strategy-attribution/daily`、`GET /sessions/{id}/trades?strategy_code=`；前端新增顶级「多组对比」页 + session 详情抽屉「策略归因」tab，B → A 形成下钻闭环。
- **任务 #8 盘中可执行性下沉到 StrategyMeta（2026-05-07）已落地**：`StrategyMeta` 新增 `intraday_executable: bool` 与 `intraday_required_lanes: tuple[str, ...]` 字段（合法 lane：`minute_bars` / `events` / `northbound` / `dragon_tiger` / `sector_data`）；17 个内置策略元数据全部显式标注。`paper_trading_intraday.py` 删除 6 个 module-level set（`_BASE_INTRADAY_STRATEGIES` / `_EXTENDED` / `_EVENT` / `_NORTHBOUND` / `_DRAGON_TIGER` / `_SECTOR`），`_load_intraday_strategies` 改由 `meta.intraday_executable` + `intraday_required_lanes` + `pytdx_enabled` 驱动，`_drop_strategies_for_disabled_lanes` 与 4 处 `need_xxx` 数据加载判定改用 `strategy_runtime` 新增的 `intraday_strategies_need_lane(...)` / `collect_intraday_strategies_blocked_by_disabled_lanes(...)` / `filter_intraday_executable_strategy_codes(...)` 三个 helper。daily 主流程 / `paper_trading_lifecycle.create_session` / IntradayLoadGuard 语义全部不变；新增策略未来仅需在 `registry.py` 标注 2 个字段即可参与盘中执行。`index_rebalance` 从「按 northbound drop + 顺带拉 events」统一为 `intraday_required_lanes=("northbound","events")`，事实更严格但功能等价。
- **任务 #9 execution_prefilter 规则脱离 group_id 硬编码（2026-05-07）已落地**：`app/services/execution_prefilter.py` 删除 `_GROUP_RULES` 字典；新增 `DEFAULT_EXECUTION_PREFILTER_RULES`（≈ 旧 group_id=2 阈值）+ `EXECUTION_PREFILTER_RULES_KEY` + `resolve_execution_prefilter_rules(selection_filters)`；`build_phase_a_execution_candidates` 增加 `selection_filters: dict | None` 与 `rules: dict | None` 两个 keyword 参数（优先级 `rules > selection_filters > DEFAULT`），`group_id` 仅作 diagnostic。规则源切到策略组的 `selection_filters.execution_prefilter`（推荐子键写法 + 顶层兼容写法）；越界 / 类型不合法静默回退默认。`build_selection_filter_hash` 把生效阈值显式写入 `execution_prefilter.thresholds` 子节，`_CANDIDATE_FINGERPRINT_VERSION` 升级 v2 → v3（`phase_a_v3_rule_aware_10d_liquidity`），保证不同阈值的策略组拿到独立快照。`daily_bars` 表缺失错误匹配兼容 PostgreSQL / SQLite / MySQL 三种 backend。
- **任务 #10 统一 IntradayCache + 短熔断 / 降级装饰链（2026-05-07）已落地**：新增 `app/services/intraday_cache.py`（340 行）提供 `IntradayLaneCache[T]`（单 lane 单 trade_date TTL cache，支持 `ttl_seconds=None` 一日有效）+ `IntradayLaneShortCircuit`（lane 级短熔断，默认 3 fail 触发 / 60s 冷却 / 单次 record_success 复位）+ `intraday_lane_call(...)`（cache → lane_enabled → short_circuit → fetch → exception / timeout / empty fallback 装饰链，统一返回 `IntradayLaneResult(value, source, provider_timed_out)`）+ `IntradayLaneRegistry`（lane 名 → cache + short-circuit 单例 + reset_all）。`paper_trading_intraday.py` **4 处 fetch 业务路径直改为 `intraday_lane_call(...)`** 调用，每处 fetch 闭包仅返回成功值或 `None`（None = 触发 record_failure + stale fallback）；4 个 module-level dict cache（`_event_cache` / `_northbound_cache` / `_dragon_tiger_cache` / `_sector_cache`）与 4 个 compat wrapper 类（`_EventCacheCompat` 等）已彻底删除（同日后续整改）；北向 `ProviderStatus.MISSING_DATA` 由 fetch 闭包显式返回 `{}` 视为成功写空 dict 缓存（不计 short-circuit 失败）。`IntradayLoadGuard` / `_provider_result_timed_out` / `_is_provider_timeout_error` 不变，作为 `intraday_lane_call(lane_enabled=..., is_timeout_result=..., is_timeout_exception=...)` 的输入；`_symbol_event_view_cache`（symbol-level secondary cache）保留，仅在 events lane `source=='fresh'` 时联动清理。
- **任务 #11 决策快照 retention 任务（2026-05-07）已落地**：`DecisionSnapshotService.purge_expired_decision_snapshots(*, retention_days=None, batch_size=None, keep_linked=None, now=None)` 按 `settings.decision_snapshot_retention_days`（默认 90 天）批量分页删除过期 `DecisionSnapshot`，分批以 `settings.decision_snapshot_retention_batch_size`（默认 5000）减少长事务持锁；默认 `keep_linked=True` 保留已 link 到 `PaperTrade` 的快照（attribution 反查链路完整性）。`paper_trading_scheduler` 在每个交易日盘前 09:20 前一次性调度 `_run_decision_snapshot_retention(trade_date)`，独立 SessionLocal + try/except 不阻塞主 tick。`retention_days <= 0 → status=disabled`；mid-flight 失败 → rollback + status=error + partial 计数，下次再跑可继续。`DecisionSnapshot` 表结构 / 索引 / TimescaleDB hypertable 配置不变；retention 仅做 DML（DELETE）。新增 settings：`decision_snapshot_retention_days` / `decision_snapshot_retention_batch_size` / `decision_snapshot_retention_keep_linked`。**首次手工清理（2026-05-07）**：在 qh 远端 `q_hunter_app` 容器内 `docker exec` 调 `purge_expired_decision_snapshots(...)` 两次：默认 90d 路径（deleted=0 / cutoff 2026-02-06 / 0 batches，确认线路 work）+ 演练 30d / batch_size=300（deleted=899 / 3 batches / 154ms，全部为 unlinked stale 决策快照）；线上行数 514470 → 513571，最早 `decision_time` 推进到 2026-04-08，30d / 90d cutoff 之外均为 0；后续 scheduler 每日盘前增量删除即可，无长 DELETE 风险。
- **策略组候选快照已成为执行边界**：`strategy_group_candidate_snapshot` 按 `group_id + trade_date` 保存每组日级候选摘要与
  `candidate_symbols`，`selection_filter_hash` 当前字段名保留，但实际语义是候选集 fingerprint：覆盖 `selection_filters`、
  `universe_scope` 以及 Phase A `execution_prefilter` 规则版本/参数（fingerprint version 当前为
  `phase_a_v3_rule_aware_10d_liquidity`，Phase B-9 升级，把生效阈值显式写入指纹载荷以隔离不同策略组规则；
  v2 / v1 历史快照在下次 warmup 前不会被读取）。当前同一 group/date 仍只有一条快照，不支持多 fingerprint 并存；
  实时执行遇到不同 fingerprint 的既有快照时不得误用或覆盖，避免把旧候选用于新配置开仓。
- **daily 与 intraday 对快照的语义不同**：daily execute 只接受同日匹配快照，缺失时允许实时计算候选并继续执行；intraday execute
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
  `close` 或 `total_shares`，则会跳过该标的的市值比较，意味着在覆盖率不足时实际筛选口径会放宽。严格 hard ready 仍需覆盖率、新鲜度、异常率和缺失处理策略达标，
  不应把当前状态表述为完全硬过滤闭环；雪球 screener 只是 `total_shares` / `float_shares` 的低频批量辅源，quote detail 只是单标的兜底 / 校验源，不能作为盘中实时依赖或静态元数据主源。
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
│   ├── backtest.py                      # 回测 请求/响应模型
│   └── paper_trading.py                 # 模拟交易 请求/响应模型
├── domain/
│   ├── __init__.py
│   ├── strategies/
│   │   ├── __init__.py
│   │   ├── base.py                      # 策略基类、类型定义
│   │   ├── registry.py                  # 内置策略注册表
│   │   ├── signal_aggregator.py         # 信号聚合器(avoid过滤 + hunt评分)
│   │   ├── hunt/                        # Hunt 策略实现 (11个)
│   │   │   ├── __init__.py
│   │   │   ├── tail_execution.py        # 尾盘执行残留延续
│   │   │   ├── opening_auction.py       # 开盘竞价承接延续
│   │   │   ├── hidden_accumulation.py   # 隐性吸筹波段
│   │   │   ├── index_rebalance.py       # 指数/ETF调仓流跟随
│   │   │   ├── announcement_event.py    # 公告事件驱动
│   │   │   ├── northbound_flow.py       # 北向资金追踪
│   │   │   ├── dragon_tiger.py          # 龙虎榜机构席位追踪
│   │   │   └── sector_leader_diffusion.py # 龙头带动板块扩散
│   │   └── avoid/                       # Avoid 策略实现 (6个)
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
│       ├── price_volume.py              # 量价因子: VR, VWAP, CP, UR, LR, Gap, DevVWAP
│       ├── order_flow.py                # 订单流因子: ABR, OFI, VPIN, DepthImb, Spread
│       ├── momentum.py                  # 动量因子: RSI, Ret_x, FactorCrowding, Turnover
│       ├── technical.py                 # 技术因子: MA, VOLMA, Amp, HHV, LLV
│       └── event.py                     # 事件因子: EventScore, SentimentScore, RiskFlag + THS低频增强因子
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
│   ├── backtest_service.py              # 回测引擎
│   ├── backtest_runtime.py              # 回测后台运行时（线程池异步执行）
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
    ├── backtest.py                      # 回测 API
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
                                             # 合法取值：minute_bars / events / northbound /
                                             #         dragon_tiger / sector_data
```

### 5.2 数据库模型

仅存储用户创建的策略组、回测记录和模拟交易数据：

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
┌──────▼──────┐        ┌─────────────────────┐
│ backtest_run │──1:N──│ backtest_trade       │
│─────────────│       │─────────────────────│
│ id (PK)     │       │ id (PK)             │
│ group_id(FK)│       │ run_id (FK)         │
│ start_date  │       │ trigger_strategy_code │
│ end_date    │       │ stock_code          │
│ initial_cap │       │ trade_date          │
│ status      │       │ direction           │
│ config(JSON)│       │ price, quantity, amt│
│ result(JSON)│       │ signal_reason       │
│ created_at  │       └─────────────────────┘
│ completed_at│
└──────┬──────┘        ┌──────────────────────────┐
       ├──1:N─────────│ backtest_daily_snapshot    │
       │              │──────────────────────────│
       │              │ id (PK)                   │
       │              │ run_id (FK)               │
       │              │ date (UNIQUE w/ run_id)   │
       │              │ total_value, cash         │
       │              │ positions (JSON)          │
       │              │ daily_return              │
       │              │ cumulative_return         │
       │              └──────────────────────────┘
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

为了避免“策略组定义变了，历史回测/模拟交易结果随之漂移”，策略组不能只保存名称与成员关系，还必须显式保存**可运行契约**。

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

`backtest_run` 与 `paper_trading_session` 必须冻结当次运行上下文，而不是运行时动态读取“当前策略组配置”。

至少要持久化：

- `group_snapshot`：运行时的完整策略组快照
- `strategy_fingerprints`：内置策略版本指纹（例如策略 code + code hash + 参数版本）
- `provider_manifest`：运行时绑定的数据源清单
- `action_policy_snapshot`：动作优先级与成交约束快照
- `input_manifest`：本次运行的查询窗口、失败处理策略、事件评分冻结配置

这样可以保证：

1. 回测结果可追溯
2. 模拟交易行为可解释
3. 策略代码后续迭代不会污染历史结果

### 5.4 决策快照与运行审计模型

仅靠 `backtest_trade.trigger_strategy_code` / `paper_trade.trigger_strategy_code` 无法表达“多策略聚合后为什么买/为什么没买”。

因此需要引入两类审计对象，并把它们视为 **Phase 1 必选持久化对象**。

#### Decision Snapshot

新增 `decision_snapshot` 表，按“**每个运行上下文 + 每只股票 + 每个调度点一条**”保存聚合决策：

- `context_type`：`backtest` / `paper_trading`
- `context_id`：`run_id` 或 `session_id`
- `symbol`
- `decision_time`
- `hunt_signals`：命中的 hunt 列表、各自得分、权重、动作建议
- `avoid_hits`：命中的 avoid 列表、阻断原因、是否触发 `force_exit`
- `final_action`：最终动作
- `final_score`：最终聚合分数
- `reason_summary`：面向 UI/日志的摘要
- `linked_trade_id`：若产生交易，则关联 `backtest_trade` / `paper_trade`

约束：

- 唯一键建议：`(context_type, context_id, symbol, decision_time)`
- `hunt_signals`、`avoid_hits` Phase 1 采用结构化 JSON 字段存储
- `linked_trade_id` 允许为空，因为“被阻断/被跳过”的决策也必须保留

#### 运行审计对象

新增两个明细表：

- `run_query_record`：记录关键外部查询
- `event_score_snapshot`：冻结事件类评分结果

#### 存储落位

- `backtest_run` / `paper_trading_session`：保存 `group_snapshot`、`strategy_fingerprints`、`provider_manifest`、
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
- 模拟交易会话详情的交易记录清单不展示券商/bridge 委托编号，默认展示“策略快照”摘要：触发策略中文名、策略描述、综合分、动作阈值、关键实时因子值、Avoid 阻断提示。
- 交易记录中的策略组可用性摘要来自 `paper_trading_session.input_manifest`，重点展示 `execution_prefilter_status`、`selection_filter_status`、`runtime_candidate_count`、`held_symbol_count`、字段契约降级、快照缺失、运行池裁剪等用户可判断策略组有效性的信号。
- 前端展示标签必须使用中文映射，例如 `base_coarse_count` 显示为“主板基础池”、`execution_candidate_count` 显示为“执行候选数”、`runtime_candidate_count` 显示为“运行池数量”。
- 空评分统一显示为 `—`，避免将 `null`/缺失值误导成 `0.000`
- `detail` 不再统一视为“因子”；前端按 `factor_snapshot` 与聚合上下文字段拆成“底层因子 / 决策上下文”两组展示
- 对象型 detail 值必须先展开或格式化后再展示，禁止直接输出 `[object Object]`

这意味着后续若继续扩展 `decision_snapshot.extra/detail` 字段，需要同时考虑：

1. 是否属于“底层因子”还是“决策上下文”
2. 是否应补充中文 label / desc
3. 是否会影响快照页的可读性与表格布局

---

## 6. 内置策略清单

### 6.1 Hunt 策略（追踪获利，11 个）

| ID                             | 名称          | 持仓周期       | 核心因子                                 | 来源文档                                |
|--------------------------------|-------------|------------|--------------------------------------|-------------------------------------|
| `tail_execution_continuation`  | 尾盘执行残留延续    | T+1~T+5    | TailVolRatio, DevVWAP, ABR_30m       | claude-3, gemini-5.1, gpt-3         |
| `impact_sweep_recovery`        | 冲击扫单后回补     | T+1~T+3    | OFI, DevVWAP, V_5min                 | claude-2, gemini-5.2, gpt-4(部分)     |
| `liquidity_crash_recovery`     | 流动性踩踏恢复     | T+1~T+10   | MaxDrawdown_30m, LR, VR, Spread      | claude-6, gemini-5.4, gpt-4         |
| `hidden_accumulation`          | 隐性吸筹/派发波段   | 5~20日      | Amp_5, TurnoverRate, MA_20, DevVWAP  | claude-5, grok-5, gpt-5             |
| `index_rebalance`              | 指数/ETF调仓流跟随 | 生效日前后1~10日 | IndexAddProb, TailVolRatio, RelRet   | claude-7, gemini-5.6, gpt-7, grok-3 |
| `announcement_event`           | 公告事件驱动      | T~T+10     | EventScore, SentimentScore, Gap, ABR | claude-11, gemini-5.5(部分), gpt-6    |
| `northbound_flow`              | 北向资金实时追踪    | 日内~5日      | NorthFlow累计, 时段流入速率                  | claude-10                           |
| `dragon_tiger`                 | 龙虎榜机构席位追踪   | 3~10日      | InstitScore, Turnover                | claude-12                           |
| `opening_auction_continuation` | 开盘竞价承接延续    | T~T+2      | Gap, MA_5, MA_20                     | gpt-1                               |
| `intraday_execution_follow`    | 盘中未完成执行跟随   | 当日尾盘~T+3   | ABR_5m连续, DevVWAP, VR                | gpt-2                               |
| `sector_leader_diffusion`      | 龙头带动板块扩散    | T~T+7      | LeaderStrength, Breadth, Ret差异       | gpt-8                               |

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

| 因子ID       | 名称      | 公式                                      | 所需数据               |
|------------|---------|-----------------------------------------|--------------------|
| `ABR`      | 主动买卖比   | `主动买入额 / (主动买入额 + 主动卖出额)`               | 逐笔成交/分钟线           |
| `OFI`      | 订单流失衡   | `(V_buy - V_sell) / (V_buy + V_sell)`   | 逐笔成交               |
| `VPIN`     | 订单流毒性   | `Σ                                      | V_buy_i - V_sell_i | / (n * V_avg)` | 逐笔成交 |
| `DepthImb` | 盘口深度失衡  | `(Σ买1-5量 - Σ卖1-5量) / (Σ买1-5量 + Σ卖1-5量)` | L2盘口               |
| `Spread`   | 买卖价差    | `(卖一 - 买一) / 中间价`                       | L2盘口               |
| `BSR`      | 主动买卖笔数比 | `Σ主动买笔 / Σ主动卖笔`                         | 逐笔成交               |

### 7.3 动量因子 (momentum)

| 因子ID             | 名称     | 公式                  | 所需数据 |
|------------------|--------|---------------------|------|
| `RSI`            | 相对强弱指标 | 标准RSI公式，默认14周期      | 日线   |
| `Ret_x`          | x日收益率  | `P_t / P_{t-x} - 1` | 日线   |
| `FactorCrowding` | 因子拥挤度  | `同向涨跌股数 / N_sector` | 板块数据 |
| `Turnover`       | 换手率    | 来自数据源               | 日线   |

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

| 因子ID             | 名称     | 说明              | 数据来源                |
|------------------|--------|-----------------|---------------------|
| `EventScore`     | 事件评分   | LLM 对公告/新闻的综合评分 | 巨潮/东财公告 + LLM       |
| `SentimentScore` | 情绪评分   | NLP 正负面词频比      | 新闻/股吧 + LLM         |
| `RiskFlag`       | 风险标记   | 监管函/问询/ST/减持等   | 公告解析                |
| `IndexAddProb`   | 指数调入概率 | 基于财务因子的预测       | 中证指数公告              |
| `NorthFlow`      | 北向资金累计 | 沪深港通当日累计净买入     | AkShare实时           |
| `InstitScore`    | 机构席位评分 | 龙虎榜机构净买入占比      | AkShare龙虎榜          |
| `LeaderStrength` | 龙头强度   | 板块龙头涨幅与量能       | AkShare 行业板块+龙虎榜+北向 |
| `Breadth`        | 板块扩散度  | 板块内上涨股票占比       | AkShare 行业板块成分+日线   |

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
  norm_score >= open_threshold  → OPEN
else:
  norm_score >= add_threshold   → ADD
  norm_score <= exit_threshold  → EXIT    (需 exit_threshold >= 0)
  norm_score <= reduce_threshold → REDUCE (需 reduce_threshold >= 0)
  otherwise                     → HOLD
```

**默认阈值**：`exit_threshold` 和 `reduce_threshold` 默认 -1.0（不启用），需在 `action_policy` 中显式配置 >= 0 的值才会生效。

### 第四阶段：time_stop_days 超时退出（2026-04-10 新增）

在信号聚合完成后、执行卖出前，检查每个持仓标的的最早买入时间。若持仓天数 >= `action_policy.time_stop_days`，强制注入 EXIT
信号，作为兜底退出机制。

```
for symbol in current_positions:
  earliest_buy_date = min(filled_buy_trades[symbol].submitted_at)
  if (trade_date - earliest_buy_date).days >= time_stop_days:
    → 强制注入 EXIT (trigger_code = "time_stop")
```

### 8.3 动作契约（Action Contract）

策略组不能只定义“是否触发买入”，还必须定义统一的交易动作语义，否则回测与模拟盘会各自实现一套逻辑。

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

---

## 9. 数据流

### 9.0 回测内核与查询预算

Phase 1 锁定采用 **调度点驱动的 bar-by-bar 回放内核**，而不是“只按日收盘做一次决策”。

#### 回放内核

- 基础时间粒度：`1m`
- 组级调度点：`open_5m`、`intraday_5m`、`close_10m`、`daily_close`
- 日线策略：只在 `daily_close` 调度点执行
- 分钟级策略：仅在分钟调度点执行

#### 缺数处理

- 某策略依赖分钟线但对应股票/日期无分钟数据：该 **策略-股票-调度点** 标记为 `skipped_missing_intraday_data`
- 某策略依赖逐笔/L2 但 provider 不可用：该策略保持 `experimental`，不允许进入正式回测组
- 如果某次 run 的 enabled 策略全部无法执行，则 run 直接失败并给出原因

#### Phase 1 查询预算

为了在“不做全量同步”的前提下支撑主板扫描，Phase 1 采用**候选池两段式查询**：

1. **粗筛阶段**：基于低成本日线/基础列表数据，对主板 universe 做预筛选
2. **细筛阶段**：仅对候选池拉取分钟线、事件、北向、龙虎榜等高成本数据

Phase 1 默认预算：

- 单次调度最大候选股票数：`300`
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

- 当前实现按代码去重并排序后，固定截断为前 300 只
- 尚未实现按 enabled 策略类型补充候选，也未落地 `strategy_coarse_score`
- Backtest 若传入 `universe`，会改走 `_resolve_universe_symbols()`，按范围解析结果返回，不走默认 300 截断；Paper
  目前仍仅支持统一主板候选池粗筛

> 如需恢复“策略驱动入池 / `strategy_coarse_score`”方案，应视为后续功能补充，而不是当前已实现行为。

#### Phase 1 Provider Contract 补充

Phase 1 provider contract 必须显式覆盖以下数据类型：

- 股票基础列表 / 交易日历
- 日线 / 分钟线
- 北向资金
- 龙虎榜
- 公告 / 新闻事件
- **板块/行业归属与板块热度基础数据**（至少满足 `crowded_momentum_terminal` 的输入需求）

### 9.1 回测数据流

```
用户指定: 策略组 + 日期范围
    ↓
按调度点逐步回放:
    ↓
  ┌─ AkShare API → 日线(预拉取) + 北向标的级(短熔断) + 龙虎榜(短熔断) ──┐
  │  GM Provider → [fallback] pytdx / BaoStock → 历史5分钟线(按需, TimescaleDB minute_bars / 预下载缓存) │
  │  巨潮 API → 当日公告 → 关键词分类 → 事件评分        │
  └────────────────────┬───────────────────────────────┘
                       ↓
              Factor Engine 计算因子值
                       ↓
              Strategy 逐个评估信号
                       ↓
              Signal Aggregator 聚合决策
                       ↓
              模拟交易执行(买入/卖出/持有)
                       ↓
              记录交易 + 更新持仓 + 日快照
                       ↓
              → BacktestRun.result_summary (收益率、夏普、最大回撤等)
```

### 9.2 模拟交易数据流

模拟交易分两条执行链路：**每日收盘决策** 和 **盘中实时执行**。

#### 9.2.1 每日收盘决策（Daily Execution）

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

#### 9.2.2 盘中实时执行（Intraday Execution）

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

- `cycle_duration_seconds / interval_seconds` 超过阈值、`cycle_lag_seconds` 超过一个调度周期、周期耗时 EWMA 连续偏高、关键 provider 超时、或候选循环因 deadline 预留而提前中止，才计入负载失败。
- `candidate_budget` 是按时间预算和单标的评估耗时推导出的结果；候选数超过预算只记录为预算裁剪，不记录为 overload。
- `paper_trading_intraday_runtime_candidate_limit` 保留，但语义是动态候选预算上限，不再是 overload 触发阈值。
- Open 不是停止盘中交易，而是暂停新增风险暴露；持仓同步、订单对账、退出、止损和已有卖单保护必须继续执行。

盘中负载状态机：

| 状态 | 运行模式 | 行为 |
| --- | --- | --- |
| `closed` | `normal` | 正常执行；按动态预算裁剪候选；数据层按 deadline 剩余逐级启用 |
| `half_open` | `probe` | 小预算探测；轻策略和缓存优先；连续健康后恢复 `closed` |
| `open` | `protective_exit_only` | 保护模式；只处理持仓、退出/止损、订单对账和持仓同步；禁用新开仓与外部重数据冷启动 |

盘中数据层降载顺序：

1. 必须保留：持仓同步、订单对账、退出/止损、已有卖单保护。
2. 基础评估层：实时快照、日线缓存、轻量价量策略。
3. `minute_bars`：仅在 deadline 充足时启用；不足时禁用依赖分钟线的策略。
4. `sector_data`：优先读取缓存；时间不足时跳过新拉取。
5. `dragon_tiger` / `northbound`：只用 T-1、短 TTL 或既有缓存；不足时禁用相关策略。
6. `events` / `xueqiu_hot_stock`：盘中优先消费缓存；时间紧张时禁止批量冷启动抓取或 LLM 评分。
7. `new_entries`：Open 保护模式下关闭；Closed / Half-Open 也必须受剩余 deadline 约束。

### 9.3 Run Input Manifest / Query Manifest

系统不做全量本地行情同步，但每次运行必须记录“这次回测/模拟盘到底用了什么输入”。

#### Input Manifest

每个 `backtest_run` / `paper_trading_session` 至少记录：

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

兼容字段 `runtime_candidate_count_before_overload` 与 `runtime_overload_pruned` 可继续保留一版供旧展示读取，但新逻辑不得再依赖“候选数超限即 overload”的语义；新代码优先读取 `candidate_count_before_budget`、`candidate_count_after_budget` 与 `load_shed_applied`。

#### Query Manifest

对每一次关键外部查询记录：

- 请求的 provider / endpoint
- 请求参数
- 请求时间
- 返回状态（成功 / 限流 / 空数据 / 异常）
- 是否命中缓存（如果后续引入轻量缓存）
- 是否触发降级路径

#### 事件评分冻结

同一 `run` 内，事件类因子（如 `EventScore`、`SentimentScore`、`RiskFlag`）必须在第一次生成后冻结到运行快照中，避免因 LLM
模型更新或外部文本变化导致同一回测重复运行得到不同结论。

#### 稳定存储规则

Phase 1 统一采用以下落位：

- `backtest_run` / `paper_trading_session`：存放聚合级 JSON 快照（`group_snapshot`、`strategy_fingerprints`、
  `provider_manifest`、`action_policy_snapshot`、`input_manifest`）
- `run_query_record`：一条关键查询一条记录
- `event_score_snapshot`：一条事件评分结果一条记录

不允许在实现阶段再把这批对象改成“有的放 JSON、有的放日志文件、有的根本不持久化”的混合方案。

### 9.4 `gmtrade_bridge` 边界与账务真相源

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

#### 9.4.1 当前访问链路（2026-04-18 校准）

当前线上访问链路固定为：

```
q_hunter_app (Docker, qh)
  → bridge_adapter / HTTP
  → host.docker.internal:47001
  → qh 宿主机 FRP 映射
  → frps / frpc 转发
  → Windows:4400 gmtrade_bridge
  → gm.api / gmtrade SDK
  → 掘金终端本地行情/交易服务 (当前 serv_addr=127.0.0.1:7001)
```

其中：

- `q_hunter_app` 容器内通过 `GMTRADE_BRIDGE_BASE_URL=http://host.docker.internal:47001` 访问宿主机映射端口。
- Windows 侧 `gmtrade_bridge` 是 **唯一 bridge 边界**；FRP 只负责端口转发，不承载业务逻辑。
- `gmtrade_bridge` 内部同时承接两类能力：
  - `gmtrade`：订单、资产、持仓
  - `gm.api`：终端行情、交易日历、只读查询

#### 9.4.2 本次排障沉淀的有效判断

2026-04-18 针对 bridge 异常链路的排查，确认了以下可复用结论：

- `/health` 成功仅代表 bridge 进程在线，**不能**证明 `gm.api` 只读查询链路可用。
- `/terminal/health` 与 `/quotes/snapshot` 成功，仅能证明“终端行情探活链路”可用，**不能**覆盖 `query_executor` 所走的只读查询导入路径。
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

### 9.5 Bridge Adapter Contract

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

#### 9.5.1 运行探针与最小验活集合

为了区分“bridge 在线”和“bridge 全链路可用”，Windows 本机与 qh 容器侧的最小验活集合应固定为：

1. `GET /health`
2. `GET /terminal/health`
3. `GET /quotes/snapshot?symbol=SHSE.600000`
4. `GET /market/current?symbol=SHSE.600000`
5. `GET /instruments/trading-dates?exchange=SHSE&start_date=YYYY-01-01&end_date=YYYY-12-31`
6. `GET /account?account_id=...`

解释：

- 1/2 用于确认 bridge 进程在线、终端行情探活可达；
- 3 用于确认快照主链路可用；
- 4/5 用于覆盖 `query_executor` 的只读查询路径；
- 6 用于确认 `gmtrade` 账户/持仓链路可用。

若 1/2/3/6 正常而 4/5 失败，优先检查 bridge 启动方式与 Python 包导入上下文。

#### 9.5.2 Windows 启动约束（2026-04-18 校准）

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

若改为直接在父目录执行 `uv run python -m uvicorn gmtrade_bridge.main:app ...`，则需要额外保证该目录下存在可解析到 `uvicorn` 的项目环境；否则会退化为使用全局 Python 并触发 `No module named uvicorn`。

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

| 层级     | 技术选型                                         | 说明                                                          |
|--------|----------------------------------------------|-------------------------------------------------------------|
| Web框架  | FastAPI                                      | 保持不变                                                        |
| ORM    | SQLAlchemy 2.0                               | 保持不变，使用 Mapped 风格                                           |
| 数据库    | TimescaleDB（PostgreSQL 协议兼容）                 | psycopg 驱动；日快照与 `minute_bars` 已 hypertable 化                |
| 行情数据   | AkShare                                      | 日线、交易日历、北向标的级、龙虎榜、A股列表；北向/龙虎榜带短熔断                           |
| 历史分钟线  | GM Provider + pytdx + BaoStock + TimescaleDB | GM 前置，pytdx/BaoStock 回退；TimescaleDB `minute_bars` 持久化 + 预下载 |
| 实时行情   | bridge `/quotes/snapshot` + pytdx            | 盘中实时快照主链路；Eastmoney 实时源已从主链路移除                              |
| 行业分类   | BaoStock                                     | 证监会行业分类主路径；东财行业板块接口已移除                                      |
| 缓存层    | 内存 dict + Redis + 磁盘降级                       | 日线/静态数据跨进程共享，Redis 不可用时回退本地缓存                               |
| 公告数据   | 巨潮资讯网 HTTP API + AkShare                     | 巨潮首选，AkShare 降级                                             |
| L2数据   | iTick API                                    | 预留接口，初期可选                                                   |
| 事件分类   | 关键词规则引擎 + LLM 精判                             | 公告标题关键词分类 + OpenAI 兼容 LLM 情感评分 + 评分冻结                       |
| LLM集成  | OpenAI 兼容协议                                  | 事件精判评分，支持 OpenRouter/DeepSeek/通义千问等兼容 API                   |
| 盘中负载保护 | circuitbreaker + 内部适配层                         | `IntradayLoadGuard` 封装 Closed / Open / Half-Open 状态机，业务代码不直接依赖第三方 API |
| 数值计算   | pandas + numpy                               | 因子计算                                                        |
| 定时任务   | 自定义 daemon thread scheduler                  | 模拟交易定时执行（每日调度 + 盘中轮询 + 恢复补执行）                               |
| 模拟交易执行 | gmtrade_bridge                               | 保持现有实现，通过 HTTP 接口对接                                         |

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

为同时满足”覆盖文档中的策略实现思路”和”Phase 1 可落地”，当前冻结基线采用 **17 个全量注册，其中 13 个 enabled、4 个
experimental** 的方案。

> **2026-04-04 更新**：Wave 1~5 + 板块龙头扩散链路全部打通，8 个策略从 experimental 升级为 enabled。详见
> `strategy-enablement-analysis.md`。

### 13.1 全量注册（17 个都在注册表中可见）

- 所有 11 个 hunt + 6 个 avoid 都有元信息、依赖因子和启用状态
- API 可查询完整策略目录
- Phase 1 仅允许 `enabled=true` 的策略加入任何可保存的策略组；`experimental` 只在策略目录中可见，不允许入组

### 13.2 当前启用状态（13 个 enabled）

| 策略编码                         | 类别    | 主要依赖                                              | 当前状态         |
|--------------------------------|-------|---------------------------------------------------|--------------|
| `opening_auction_continuation` | hunt  | 日线                                                | enabled      |
| `hidden_accumulation`          | hunt  | 日线（分钟线降级可运行）                                      | enabled      |
| `tail_execution_continuation`  | hunt  | GM Provider / pytdx / BaoStock 5 分钟线              | enabled      |
| `announcement_event`           | hunt  | 巨潮公告 + LLM 评分                                     | enabled      |
| `northbound_flow`              | hunt  | 北向标的级（短熔断）/ 可选 `money_flow_main` 确认（仅 live/paper） | enabled      |
| `index_rebalance`              | hunt  | 巨潮事件 + 北向                                         | enabled      |
| `dragon_tiger`                 | hunt  | 龙虎榜（短熔断；分钟线可降级）                                   | enabled      |
| `sector_leader_diffusion`      | hunt  | BaoStock 行业映射 + 龙虎榜 + 北向 + 板块统计                   | enabled      |
| `false_breakout_trap`          | avoid | 日线                                                | enabled      |
| `high_distribution_divergence` | avoid | GM Provider / pytdx / BaoStock 5 分钟线              | enabled      |
| `crowded_momentum_terminal`    | avoid | 日线/板块热度                                           | enabled      |
| `machine_oscillation_harvest`  | avoid | 日线（分钟线降级可运行）                                      | enabled      |
| `regulatory_risk_suppression`  | avoid | 巨潮公告 + LLM 评分                                     | enabled      |
| `impact_sweep_recovery`        | hunt  | 逐笔 / OFI                                          | experimental |
| `liquidity_crash_recovery`     | hunt  | 盘口/分钟线/事件                                         | experimental |
| `intraday_execution_follow`    | hunt  | 连续 ABR / 分钟线                                      | experimental |
| `liquidity_toxicity_alert`     | avoid | L2 / VPIN / Spread                                | experimental |

> `experimental` 表示：完成注册与契约建模，但默认不进入回测/模拟盘正式可选列表。当前 4 个 experimental 均依赖
> tick_data（Phase 3）。

### 13.3 后续进入条件

以下条件满足后，推进剩余 4 个 experimental 策略转正：

- 免费或低成本逐笔/L2 数据源接入稳定（如 iTick / QMT）
- 实现 `abr`（主动买入比）因子
- 编写 4 个策略评估逻辑

---

## 14. 核心故事线优化点清单（2026-04-10）

基于对代码实现的全面审查，距离核心故事线 **内置策略库 → 策略组合编排 → 历史回测评估 → 模拟交易实测 → 收益追踪**
的完整闭环，各环节仍有以下优化空间：

### 14.1 内置策略库

| 优化点                    | 现状                                                                   | 影响              | 优先级        |
|------------------------|----------------------------------------------------------------------|-----------------|------------|
| 策略评分区间分布不均             | `opening_auction_continuation` 得分固定在 0.53 附近，几乎永远处于 HOLD 区间          | 策略组实际只有少数策略驱动决策 | 高          |
| 策略 MISSING_DATA 无区分    | 策略因无数据返回 MISSING_DATA 与策略因逻辑未触发返回 NOT_TRIGGERED 在聚合器中处理不同，但前端/日志缺乏区分 | 难以判断是数据问题还是策略问题 | 中          |
| 4 个 experimental 策略无实现 | `impact_sweep_recovery` 等依赖 tick_data，仅有注册无代码                        | 策略库覆盖度受限        | 低（依赖外部数据源） |

### 14.2 策略组合编排

| 优化点                          | 现状                                                               | 影响             | 优先级 |
|------------------------------|------------------------------------------------------------------|----------------|-----|
| `triggered_relative` 单策略触发陷阱 | 仅 1 个 hunt 触发时 norm_score ≈ 策略原始 score，若 > exit_threshold 则永远不退出 | 导致模拟盘只买不卖（已发生） | 高   |
| 策略组间无对比评估                    | 三套策略组（均衡/激进/保守）无统一评估面板                                           | 用户难以量化选择哪套组合   | 中   |
| cooldown_days 未实现            | `action_policy.cooldown_days` 在 `strategy_group` 表中有字段，但执行层未消费   | 同一标的可能被反复买入卖出  | 中   |

### 14.3 历史回测评估

| 优化点        | 现状                                                                     | 影响            | 优先级 |
|------------|------------------------------------------------------------------------|---------------|-----|
| 回测无个股止损/止盈 | `backtest_service` 中无 `time_stop_days` 和个股止损逻辑（仅模拟盘实现了 time_stop_days） | 回测结果与模拟盘行为不一致 | 高   |
| 回测无收益归因    | 无法回答"收益来自哪个策略/哪个因子"，仅有逐笔交易和日快照                                         | 策略组调参缺乏指导     | 中   |
| 候选池粗筛机制单一  | 固定截断前 300 只，无按策略类型动态补充候选                                               | 可能遗漏非主板热门标的   | 低   |

### 14.4 模拟交易实测

| 优化点                            | 现状                                                                                                          | 影响                           | 优先级 |
|--------------------------------|-------------------------------------------------------------------------------------------------------------|------------------------------|-----|
| 每日执行与盘中执行的 action_policy 传递不一致 | `execute_daily` 使用 session 冻结的 `action_policy_snapshot`，`execute_intraday` 直接从 `group` 实体读取 `action_policy` | 运行时修改策略组配置会导致盘中行为变化但日线路径不受影响 | 高   |
| ~~卖出拒单后无重试机制~~                  | ✅ 已落地（2026-05-07，phases.md Phase B-7）：`OrderReconcilerService.retry_rejected_orders` 在 intraday tick 内按 60s/180s/540s 指数退避自动重试 broker_rejected (retry_later) / submission_unknown trade，最多 3 次；buy / sell 双方向均覆盖 | -                            | -    |
| 订单超时未终态清理                      | `reconcile_orders` 仅在执行周期末尾调用，对长期 pending 订单无超时清理                                                           | 极端情况下订单状态可能永远卡在 submitted    | 中   |
| ~~拒单分类与处置不够自动化~~                | ✅ 已落地（2026-05-07，phases.md Phase B-7）：`recommended_action == retry_later` 与 `submission_unknown`（经 `reconcile_orders` 反查 broker 确认无单后）由 `retry_rejected_orders` 自动消费；`block_symbol_today` 仍由 `_should_skip_symbol_for_recommended_action` 消费 | -                            | -    |

### 14.5 收益追踪

| 优化点                | 现状                                                                        | 影响                | 优先级 |
|--------------------|---------------------------------------------------------------------------|-------------------|-----|
| 无策略级收益归因           | `paper_daily_snapshot` 只有组合级 portfolio_value / daily_return，无法拆分到策略       | 难以评估哪个策略在赚钱、哪个在亏钱 | 高   |
| 累计收益计算依赖 bridge 快照 | `close_session` 时从最新 `PaperDailySnapshot` 计算 total_return，bridge 不可用时可能缺失 | 会话关闭时可能得到不准确的总收益率 | 中   |
| 无风险调整指标            | 模拟盘仅有 total_return 和 max_drawdown，无 Sharpe、Sortino、胜率等                    | 收益质量无法量化          | 中   |
| 无与基准的对比            | 无沪深 300 / 中证 500 等基准收益对照                                                  | 无法判断策略组是否跑赢市场     | 低   |


### 历史 ops 操作记录
1. 历史快照清理记录（candidate_snapshot v1→v2 删 25 行）—— 4-5 行精简版即可，保留日期 + SQL + 行数 + 不变量。
2. hs300 候选源已移除原因 —— 3-4 行 ADR 注释，列出已清理符号 + 升级 fingerprint v1→v2 的动因。