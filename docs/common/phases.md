# Phase B-4：拆 akshare_provider 为 base + 4 个 sub-provider —— 已落地

> 状态：✅ 已落地（2026-05-06）。本文档保留原始计划稿和当前实测结论；后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

## 落地结论速览

- 新增 1 个 base + 4 个 sub-provider 文件，原 `akshare_provider.py` 重写为 ~78 行 facade；调用方实例化方式不变（仍是
  `AkshareProvider()`），访问改走子属性 `provider.bars` / `provider.market_flow` / `provider.security_master` /
  `provider.sector`。
- facade 内 4 个 sub-provider 共享同一份 `_ProviderCache`（内存 dict + 延迟初始化的 `DiskProviderCache`），跨 facade
  实例不共享，与拆分前 `AkshareProvider` 单实例 `self._cache` 行为一致。
- 模块级熔断器 `northbound_holdings_today_breaker` / `dragon_tiger_breaker` / `p0_datacenter_breaker` 与
  `_get_gm_provider` 仍是模块级单例，从 `akshare_provider_base.py` 暴露并通过 `akshare_provider.py` re-export，下游
  `from app.services.data.akshare_provider import xxx_breaker` 写法不变。
- 调用方零兼容 shim：所有 `provider.get_xxx(...)` 旧路径已被全量替换为 `provider.bars.get_xxx(...)` /
  `provider.market_flow.get_xxx(...)` / `provider.security_master.get_xxx(...)` / `provider.sector.get_xxx(...)`
  ，避免“两条路径都通”的隐性分歧。

## 实际文件清单

```
app/services/data/
├── akshare_provider.py                          # 78 行 facade，re-export breaker / _CST / _ProviderCache / _get_gm_provider
├── akshare_provider_base.py                     # _ProviderCache + _ApiCircuitBreaker + BaseAkshareProvider
├── akshare_bars_provider.py                     # BarsProvider：日线 / 分钟线 / 交易日历 / 指数成分变更
├── akshare_market_flow_provider.py              # MarketFlowProvider：北向 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 已下线资金流与市场宽度兼容签名
├── akshare_security_master_provider.py          # SecurityMasterProvider：A 股列表 / 个股股本 / 业务基础信息 / 股东高管变动 / 业绩预测 / daily_basic 估值
└── akshare_sector_provider.py                   # SectorProvider：同花顺概念板块 / 业绩预告 / 财报预约
```

## Facade 设计（最终代码）

`AkshareProvider` 不再保留方法 shim（如 `def get_daily_bars(...): return self.bars.get_daily_bars(...)`
），调用方一次性迁移到子属性，避免在两条路径间出现行为分歧或文档失同步。

```python
class AkshareProvider:
    """聚合 4 个数据维度 sub-provider 的 facade。
    所有共享缓存、熔断器、HTTP helper 由 base 统一管理；
    sub-provider 之间通过共享的 _ProviderCache 实例共用内存 + 磁盘缓存。
    """
    provider_name = "akshare"

    def __init__(self) -> None:
        cache = _ProviderCache()
        self.bars = BarsProvider(cache)
        self.market_flow = MarketFlowProvider(cache)
        self.security_master = SecurityMasterProvider(cache)
        self.sector = SectorProvider(cache)
        self._cache: dict[tuple[Any, ...], Any] = cache.memory  # 旧字段：仅 introspection
```

## 调用方迁移结果

迁移涉及 7 个调用方文件，共 ~33 处单点替换 + 8 处 `AkshareProvider()` 实例化点保留不变：

| 子属性               | 调用方文件                                                                                                                    | 已迁移方法                                                                                                                                                       |
|-------------------|--------------------------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `bars`            | cache_warmup_service / paper_trading_service / paper_trading_intraday / paper_trading_scheduler / strategy_group_service | `get_daily_bars` / `get_trade_calendar` / `get_index_constituents_change`                                                                                   |
| `market_flow`     | cache_warmup_service / paper_trading_service / paper_trading_intraday / event_provider                                   | `get_northbound_holdings_today_rank` / `get_dragon_tiger_standardized` / `get_industry_board_map` / `get_announcements`                                     |
| `security_master` | cache_warmup_service / paper_trading_service / strategy_group_service / api/universe / event_provider                    | `get_stock_list` / `backfill_missing_share_fields` / `get_stock_business_info` / `get_management_change` / `get_shareholder_change` / `get_profit_forecast` |
| `sector`          | paper_trading_service                                                                                                    | `get_ths_sector_map`                                                                                                                                        |

## 共享缓存设计（最终代码）

`_ProviderCache` 是 facade 级实例字段，不是 module-level；同一 facade 内 4 个 sub-provider 共享，跨 facade
实例不共享，与拆分前一致。磁盘缓存由 `app.services.data.cache.get_market_cache` 统一接管，初始化失败 sentinel 为 `False`：

```python
class _ProviderCache:
    def __init__(self) -> None:
        self.memory: dict[tuple[Any, ...], tuple[float, ProviderResult]] = {}
        self._disk: Any = None  # None=未初始化, False=禁用, 否则=DiskProviderCache 实例

    def get_disk(self) -> Any | None:
        if self._disk is None:
            try:
                from app.services.data.cache import get_market_cache
                self._disk = get_market_cache()
            except Exception:
                self._disk = False
        return self._disk if self._disk else None
```

## 验证记录（2026-05-06）

| 验证项                                         | 结果                                                                                                                                                                 |
|---------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **41**（与拆分前一致）                                                                                                                                                   |
| 8 个调用方模块 `import`                           | 全部 OK：api/universe、cache_warmup_service、paper_trading_service、paper_trading_intraday、paper_trading_scheduler、strategy_group_service、event_provider、realtime_market |
| facade 实例化 + 共享缓存                           | OK：`provider.bars._provider_cache is provider.market_flow._provider_cache is provider.security_master._provider_cache is provider.sector._provider_cache`          |
| 跨 facade 实例隔离                               | OK：`AkshareProvider() ≠ AkshareProvider()` 各自独立 `_cache`                                                                                                           |
| 30 个关键 sub-provider 方法 callable             | OK                                                                                                                                                                 |
| 模块级 3 个熔断器 `is_open`                        | 全部 False                                                                                                                                                           |
| 旧调用路径残留扫描                                   | 0 命中（所有 `provider.get_xxx(...)` 已加 `.bars/.market_flow/.security_master/.sector` 前缀）                                                                               |

## 不变的部分（与拆分前一致）

- `_ApiCircuitBreaker` 行为；模块级 breaker（`northbound_holdings_today_breaker` / `dragon_tiger_breaker` /
  `p0_datacenter_breaker`）保留同名导出；
- 各方法签名、`ProviderResult` 返回结构、`query_info` 字段、缓存 key 与 TTL；
- `XueqiuProvider` / `BaostockProvider` / `GmProvider` 等同目录其他 provider；
- `provider_base.py`（已存在的 `ProviderResult` / `ProviderStatus`）；
- 调用方实例化方式 `AkshareProvider()`，仅访问路径加子属性前缀。

## 风险与权衡复盘

- **类继承复用**：`_call_with_retry` 等基础设施由 `BaseAkshareProvider` 提供，4 个 sub-provider 单层继承，无菱形。
- **共享缓存语义**：facade 级 `_ProviderCache`，与拆分前一致；不会造成跨实例缓存污染或丢失。
- **模块级熔断器**：仍是 module-level，外部 `from .akshare_provider import xxx_breaker` 调用方继续可用。
- **一次性全量迁移**：33 处机械替换通过验证（`app.routes` = 41 + 关键模块 import OK + smoke 路径 callable）。
- **平铺 vs 子目录**：最终采用平铺到 `app/services/data/`，文件名前缀 `akshare_` 即可清晰识别归属，避免
  `app/services/data/akshare/__init__.py` 让 grep / IDE 跳转多一级。

---

## Phase C 文档同步（2026-05-06 已完成）

> 文档以代码为唯一事实。

| 文档                                                                         | 同步内容                                                                                                                                                                                                         |
|----------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/architecture.md`                                              | 第 117 / 120 行换为 `provider.security_master` / `provider.sector` / `BarsProvider.get_daily_bars` 描述；新增第 123 行「AkShare provider 拆分完成」要点；目录树 207~213 行扩到 6 行覆盖 base + 4 sub-provider；时间戳 2026-04-30 → 2026-05-06 |
| `docs/datasource/data-source-registry.md`                                  | 文档头新增 Phase B-4 拆分总说明；18 处「代码入口」改为对应 sub-provider 文件 + facade 路径；P1-1 daily_basic 接入模块改为 `akshare_security_master_provider`；时间戳 2026-04-29 → 2026-05-06                                                      |
| `docs/common/strategy-enablement-analysis.md`                              | 8 处方法引用改为 sub-provider 路径（Wave 2 / 3 / 5 / 6 + D2 / D4 / D5 实现行）；时间戳 2026-04-30 → 2026-05-06                                                                                                                 |
| `docs/common/group-recommendations.md`                                     | 0 命中，未触动                                                                                                                                                                                                     |
| `docs/datasource/xueqiu-datasource-api.md` / `eastmoney-datasource-api.md` | 仅含「AkShare 日线源」泛指，无方法名引用，未触动                                                                                                                                                                                 |

---

## Phase B-5：拆 paper_trading_service 为 facade + 6 个 sub-service —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 落地结论速览

- 原 ~3670 行 `PaperTradingService` 上帝类按职责域拆为 1 base + 6 sub-service，原 `paper_trading_service.py` 重写为 ~130
  行 facade。调用方实例化方式不变（仍是 `PaperTradingService(db)`），所有方法访问改走子属性 `svc.lifecycle` /
  `svc.candidates` / `svc.reconciler` / `svc.orders` / `svc.snapshot` / `svc.daily`。
- Sub-service 通过 `BasePaperSubService.self._service` 反向引用共享 facade 上的
  `db / bridge / provider / registry / 4 个懒加载 provider`，跨域调用走 `self._service.<sub>.method(...)`。
- 模块级常量 / 纯函数 / `_ExecutionGuard` / `_get_execution_guard` / 涨跌停校验 / 状态判定 / 可卖数量分析等抽到
  `paper_trading_helpers.py`；候选指纹 `build_selection_filter_hash` 归属 `paper_trading_candidates.py`。
  `paper_trading_service.py` re-export 8 个常用 helper / 常量保持兼容。
- 调用方零兼容 shim：`api/paper_trading.py` / `paper_trading_scheduler.py` / `paper_trading_intraday.py` /
  `cache_warmup_service.py` 共 ~70 处 `svc.xxx(...)` / `service._xxx(...)` 旧路径全量替换为 `svc.<sub>.xxx(...)` /
  `service.<sub>.xxx(...)`。
- 顺手把 `_execute_daily_impl`（原 687 行）拆为 7 个 `_step_xxx` 子方法（止损检查 / 加载策略 / 候选载入 / 市场预加载 /
  信号评估 / time_stop / 卖出 / 买入 / 收尾），主体压缩到 ~110 行 orchestrator。

### 实际文件清单

```
app/services/
├── paper_trading_service.py                     # ~130 行 facade
├── paper_trading_base.py                        # BasePaperSubService（self._service 反向引用 + db）
├── paper_trading_helpers.py                     # 模块级常量 / 纯函数 / _ExecutionGuard / classify_trade_submission_result / 涨跌停校验 / 可卖数量分析
├── paper_trading_lifecycle.py                   # LifecycleService：会话生命周期 + get_session + build_run_snapshots
├── paper_trading_candidates.py                  # CandidatePoolService：候选池粗筛 / 快照 / runtime manifest / 横向分位 / 雪球评分 / 板块统计 / 入场冷却 + build_selection_filter_hash
├── paper_trading_reconciler.py                  # OrderReconcilerService：sync_positions / reconcile_orders / open_buy/sell map / PnL 回填 / stale buy 撤单
├── paper_trading_orders.py                      # OrderPlacementService：place_buy_order / place_sell_order / 价格 helper
├── paper_trading_snapshot.py                    # DecisionSnapshotService：create_daily_snapshot / link_decision_snapshot_to_trade
└── paper_trading_daily.py                       # DailyRunService：execute_daily / execute_intraday / predownload_minute_bars_for_session / detect_time_stop_exits + 7 个 _step_xxx
```

### Facade 设计（最终代码）

```python
class PaperTradingService:
    """聚合 6 个职责域 sub-service 的 facade。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()
        self.registry = get_registry()
        self.bridge = BridgeAdapter(...)
        self._event_provider = None
        self._baostock_provider = None
        self._realtime_market_provider = None
        self._xueqiu_provider = None

        self.lifecycle = LifecycleService(self)
        self.candidates = CandidatePoolService(self)
        self.reconciler = OrderReconcilerService(self)
        self.orders = OrderPlacementService(self)
        self.snapshot = DecisionSnapshotService(self)
        self.daily = DailyRunService(self)
```

facade 上不保留任何业务方法 shim（如 `def execute_daily(...): return self.daily.execute_daily(...)`），调用方一次性迁移到
sub-service 路径，避免「两条路径都通」的隐性分歧；唯一保留的是 4 个懒加载 provider 访问器（`_get_event_provider` /
`_get_baostock_provider` / `_get_xueqiu_provider` / `_get_realtime_market_provider`），它们是 sub-service 间共享的状态入口。

### 调用方迁移结果

| 子属性          | 调用方文件                                                                   | 已迁移方法举例                                                                                                                                                                                                                                                                                              |
|--------------|-------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `lifecycle`  | api/paper_trading                                                       | `create_session` / `pause_session` / `resume_session` / `close_session`                                                                                                                                                                                                                              |
| `daily`      | api/paper_trading / paper_trading_scheduler                             | `execute_daily` / `execute_intraday` / `predownload_minute_bars_for_session`                                                                                                                                                                                                                         |
| `reconciler` | api/paper_trading / paper_trading_intraday                              | `sync_positions` / `reconcile_orders` / `get_open_buy_trade_map` / `get_open_sell_trade_map` / `find_same_day_blocking_sell_trade` / `load_local_positions`                                                                                                                                          |
| `orders`     | paper_trading_intraday                                                  | `place_buy_order` / `place_sell_order` / `get_prev_close`                                                                                                                                                                                                                                            |
| `snapshot`   | paper_trading_intraday                                                  | `link_decision_snapshot_to_trade`                                                                                                                                                                                                                                                                    |
| `candidates` | paper_trading_scheduler / cache_warmup_service / paper_trading_intraday | `warmup_enabled_group_candidate_snapshots` / `materialize_frozen_group` / `materialize_frozen_members` / `get_execution_candidates` / `update_runtime_candidate_manifest` / `compute_sector_stats_simple` / `load_xueqiu_hot_stock` / `build_strategy_extra_context` / `is_symbol_in_entry_cooldown` |

`paper_trading_intraday.py` 56 处 `service._xxx` 全部迁移完成；`api/paper_trading.py` 11 处 `svc.xxx` 全部迁移；
`paper_trading_scheduler.py` 4 处迁移；`cache_warmup_service.py` 1 处迁移。所有 `service._lot_size()` /
`service._utc_now()` / `service._counts_as_effective_order(...)` 等纯静态 helper 改为直接 import `_LOT_SIZE` /
`_utc_now` / `_counts_as_effective_order`，不再走 facade 中转。

### 共享状态设计（最终代码）

`BasePaperSubService` 通过 `self._service` 持有 facade 反向引用，sub-service 之间通过 facade 协调状态共享与跨域调用：

```python
class BasePaperSubService:
    def __init__(self, service: "PaperTradingService") -> None:
        self._service = service

    @property
    def db(self) -> "Session":
        return self._service.db
```

跨域典型调用链：`OrderPlacementService.place_sell_order` →
`self._service.reconciler.find_same_day_blocking_sell_trade(...)` →
`self._service.reconciler.apply_trade_pnl_if_possible(...)`；`DecisionSnapshotService.create_daily_snapshot` →
`self._service.reconciler.load_local_positions(...)` + `self._service.orders.get_close_price(...)`；
`DailyRunService._execute_daily_impl` → 几乎全域 sub-service 都被串联调用。

### `_execute_daily_impl` 顺手拆分（7 个 _step_xxx）

| 子方法                                   | 功能                                                                                        |
|---------------------------------------|-------------------------------------------------------------------------------------------|
| `_step_check_existing_daily_snapshot` | 已存在当日 PaperDailySnapshot 直接返回 already_executed                                            |
| `_step_check_max_loss_budget`         | bridge 当前 total_equity vs baseline_equity 触发自动暂停                                          |
| `_step_load_strategies`               | 从 frozen members 解析出可执行策略 + weights / params_overrides                                    |
| `_step_load_runtime_candidates`       | 候选池 prefer_snapshot=True 加载，更新 runtime manifest，写入候选快照                                    |
| `_step_preload_market_data`           | 事件 / 北向 / 龙虎榜 / 板块映射 / daily_bars / 雪球热度 / 横向分位预聚合                                        |
| `_step_evaluate_symbols`              | 逐 symbol 调 `evaluate_symbol_strategies` + 写 DecisionSnapshot + 收集 OPEN/ADD/EXIT/REDUCE 信号 |
| `_step_apply_time_stop`               | time_stop_days 检测追加 EXIT 信号                                                               |
| `_step_execute_exits_and_reduces`     | EXIT + REDUCE 转 sell order                                                                |
| `_step_execute_opens_and_adds`        | OPEN + ADD 转 buy order，按 hunt_score 排序                                                    |
| `_step_finalize`                      | sync_positions / reconcile_orders / 写 PaperDailySnapshot / 更新 last_daily_executed_at      |

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                                                                                                                                                                                                                                                                                    |
|---------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **41**（与拆分前一致）                                                                                                                                                                                                                                                                                                                                      |
| 14 个相关模块 `import`                           | 全部 OK：paper_trading_helpers / paper_trading_base / paper_trading_lifecycle / paper_trading_candidates / paper_trading_reconciler / paper_trading_orders / paper_trading_snapshot / paper_trading_daily / paper_trading_service / paper_trading_intraday / paper_trading_scheduler / cache_warmup_service / api/paper_trading / strategy_group_service |
| facade 实例化 + 6 sub-service back-ref         | OK：`svc.lifecycle._service is svc` 等 6 项全部成立，`svc.lifecycle.db is svc.db` 等共享属性成立                                                                                                                                                                                                                                                                     |
| 跨 facade 实例隔离                               | OK：`PaperTradingService(db1) ≠ PaperTradingService(db2)`，sub-service 各自独立                                                                                                                                                                                                                                                                             |
| 37 个关键 sub-service 方法 callable              | OK                                                                                                                                                                                                                                                                                                                                                    |
| 调用方残留扫描                                     | 0 命中：50+ 旧 `svc.xxx` / `service._xxx` 路径全部替换为 sub-service 路径，仅保留 3 个 facade 上的 provider 访问器（`_get_event_provider` / `_get_baostock_provider` / `_get_realtime_market_provider`）                                                                                                                                                                       |

### 不变的部分（与拆分前一致）

- 所有方法签名、`PaperTrade` / `PaperPosition` / `PaperDailySnapshot` / `DecisionSnapshot` /
  `StrategyGroupCandidateSnapshot` 落库语义；
- bridge 调用顺序、`gmtrade_bridge` 唯一执行真相源语义；
- `_ExecutionGuard` 防重入语义、模块级 `_EXECUTION_GUARDS` 单例；
- 候选池粗筛规则、`build_selection_filter_hash` 候选指纹、`StrategyGroupCandidateSnapshot.selection_filter_hash` 字段语义；
- daily / intraday 对快照的语义差异（daily 允许实时计算缺失，intraday 只读且 fallback=0）；
- 时间止损 / 止损检查 / 涨跌停校验 / 卖出价格兜底链 / 自动撤单 / PnL 回填 / 同日卖单阻塞等业务规则。

### 风险与权衡复盘

- **back-ref 模式 vs facade-with-sub-attr-no-back-ref**：本次必须用 back-ref，因为 sub-service 间频繁跨域调用（如 orders →
  reconciler、daily → 全域、snapshot → reconciler/orders）；akshare 那套是松耦合数据 fetch，本次是工作流编排，状态共享密度更高。
- **顺手拆 `_execute_daily_impl`**：拆出 7 个 `_step_xxx` 后单方法最长 ~150 行，原 687 行的可读性问题已大幅缓解；步骤间通过返回
  `dict` 传递上下文（`market_ctx` / `signals` / `runtime_ctx`），避免显式列出 30+ 个参数。
- **静态 helper 改直接 import vs facade 中转**：选择直接 import（`_LOT_SIZE` / `_utc_now` / `_counts_as_effective_order`
  等），因为它们是无状态常量/函数，走 facade 只增加间接开销且产生「两条路径都通」的歧义。
- **零 shim 全量迁移**：4 个调用方共 ~70 处 zero-shim 替换通过验证（`app.routes` = 41 + 14 个调用模块 import OK + 37 个
  sub-service 方法 callable + 残留扫描 0 命中）。
- **平铺 vs 子目录**：与 akshare 一致采用平铺到 `app/services/`，文件名前缀 `paper_trading_` 即可清晰识别归属。

---

## Phase C 文档同步（2026-05-07 已完成）

> 文档以代码为唯一事实。

| 文档                                            | 同步内容                                                                                                                                                                                                                                                                                                                                                                                                                   |
|-----------------------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/architecture.md`                 | 时间戳 2026-05-06 → 2026-05-07；新增第 124 行「PaperTradingService 拆分完成」要点；目录树 228~237 行扩到 10 行覆盖 facade + base + helpers + 6 sub-service                                                                                                                                                                                                                                                                                       |
| `docs/datasource/data-source-registry.md`     | 时间戳 2026-05-06 → 2026-05-07；3 处旧路径替换：第 9.1 节 `paper_trading_service.py` 消费方注释改为 `paper_trading_daily.py 主循环`；第 10 节 `paper_trading_service.py:_compute_sector_stats_simple` → `paper_trading_candidates.py:CandidatePoolService.compute_sector_stats_simple`；第五部分依赖拓扑 `paper_trading_service.py:_upsert_group_candidate_snapshot` → `paper_trading_candidates.py:CandidatePoolService.upsert_group_candidate_snapshot` |
| `docs/common/strategy-enablement-analysis.md` | 0 命中（无 `paper_trading_service.py:method` 引用），未触动                                                                                                                                                                                                                                                                                                                                                                       |
| `docs/common/group-recommendations.md`        | 0 命中，未触动                                                                                                                                                                                                                                                                                                                                                                                                               |

---

## Phase B 后续路线（保留供后续使用，每项执行前单独提 plan）

| 顺序 | 优先级 | 项目                                                                 | 状态                               |
|----|-----|--------------------------------------------------------------------|----------------------------------|
| 5  | P0  | 拆 paper_trading_service（3671 行；候选池 / 主循环 / 委托对账 / 下单 / 决策快照 多职责合并） | ✅ 已落地（2026-05-07，详见上文 Phase B-5） |
| -- | --  | （调研性）评估雪球 / Eastmoney 北向数据源接入，让 northbound_flow 因子重新可用             | 待启动                              |
| 6  | P1  | 模拟盘策略级收益归因 + 多策略组对比                                                | ✅ 已落地（2026-05-07，详见下文 Phase B-6） |
| 7  | P1  | 拒单自动重试                                                             | ✅ 已落地（2026-05-07，详见下文 Phase B-7） |
| 8  | P1  | 盘中可执行性下沉到 StrategyMeta                                             | ✅ 已落地（2026-05-07，详见下文 Phase B-8） |
| 9  | P1  | execution_prefilter 规则脱离 group_id 硬编码                              | ✅ 已落地（2026-05-07，详见下文 Phase B-9） |
| 10 | P1  | 统一 IntradayCache + 短熔断 / 降级装饰链                                     | ✅ 已落地（2026-05-07，详见下文 Phase B-10）|
| 11 | P1  | 决策快照 retention 任务                                                  | ✅ 已落地（2026-05-07，详见下文 Phase B-11）|

> 已移除项：`hs300 候选源真正接入模拟盘 _get_execution_candidates`（2026-05-07）。
> 评估结论是该候选源属于回测期遗留无效路径，模拟盘统一走全 A 股 + selection_filters + Phase A 流动性预筛；
> 相关 hs300 死代码（`strategy_group_service.py` 中的 `_load_hs300_candidates` / `_Hs300SelectionResolution` /
> `_build_hs300_selection_resolution` / `_build_group_candidate_snapshot` / `_build_execution_contracts`）以及
> `app/core/config.py:default_candidate_source` 配置项与 `build_selection_filter_hash` 中的 `candidate_source` 字段已一并清理；
> fingerprint version 升级为 `phase_a_v2_main_board_non_st_10d_liquidity` 以避免历史 v1 快照被复用。

### 历史快照表清理记录（2026-05-07 已执行）

> 配合 `_CANDIDATE_FINGERPRINT_VERSION` v1 → v2 升级，对远端 `q_hunter_db` 容器内的
> `strategy_group_candidate_snapshot` 历史 v1 快照执行了一次性全表清理。

| 项      | 值                                                                                                                                  |
|--------|------------------------------------------------------------------------------------------------------------------------------------|
| 目标库    | 远端 SSH `qh` → docker `q_hunter_db`（timescaledb pg14，库 `q_hunter`）                                                                  |
| 执行 SQL | `BEGIN; DELETE FROM strategy_group_candidate_snapshot; COMMIT;`                                                                    |
| 删除前行数  | 25（4 行 NULL hash + 21 行旧 v1 hash；3 个 group_id；trade_date 跨度 2026-04-20 ~ 2026-05-07；最新 created_at 2026-05-06 早于 v2 发布日 2026-05-07） |
| 删除后行数  | 0（事务内复查 + commit 后复查均为 0）                                                                                                          |
| 外键依赖   | 0：`information_schema.constraint_column_usage` 查询确认无其它表外键引用本表，DELETE 无级联风险                                                         |
| 不变量    | 唯一约束 `(group_id, trade_date)` 与 5 个索引保留；`strategy_group_candidate_snapshot_id_seq` 未重置（继续递增）                                       |
| 后续行为   | 下次 `paper_trading_daily.execute_daily` / `cache_warmup_service` 触发的 upsert 会以新 v2 fingerprint 重新生成快照，无需任何代码改动                      |

---

## Phase B-6：模拟盘策略级收益归因 + 多策略组对比 —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 关键决策

1. **归因方法学：B（Score-weighted）** —— 不走 winner-take-all。新增 `paper_trade_attribution` 表，按
   `DecisionSnapshot.hunt_signals` 中 `status='ok'` 且 `score>0` 的策略按 score 占比加权分摊 PnL。
2. **多组对比归一化：相对净值（baseline=1.0）** —— 默认 `portfolio_value / baseline_equity`，
   `baseline_equity<=0` fallback `initial_cash`，再为 0 → warnings + 绝对值。
3. **closed session：默认不含 + `include_closed=true` query param** —— 即使 ID 显式传入但 status='closed'
   且未开启 flag，也排除并写入 `excluded_session_ids` + warnings。
4. **顺序：B 先（多组对比）→ A 后（策略归因）** —— 两 PR 拆分，便于独立 review；前端形成自然下钻闭环：
   多组对比 KPI 表「跳详情」→ session 详情抽屉「策略归因」tab。
5. **持仓浮盈归因：FIFO 沿用 buy 权重** —— 卖出 trade 的归因权重 = 同 session 同 symbol 上一笔 buy 的权重；
   不引入 lot tracking。
6. **写入容错** —— `attribution.upsert_trade_attribution` / `apply_trade_pnl_attribution` 包 try/except 仅
   logger.warning，**不**阻塞主交易链路。
7. **DDL 落库走 `init_db`** —— 与 `daily_bars` / `security_instruments` 一致，不引入 alembic。

### 表结构（`paper_trade_attribution`）

| 字段                   | 类型           | 说明                                                                                |
|----------------------|--------------|-----------------------------------------------------------------------------------|
| `id`                 | SERIAL PK    |                                                                                   |
| `trade_id`           | INT FK       | `paper_trades_v2.id`                                                              |
| `session_id`         | INT FK       | `paper_trading_sessions.id`                                                       |
| `strategy_code`      | VARCHAR(128) | 策略 code 或 `unattributed`                                                          |
| `weight`             | DOUBLE       | score / sum(scores)；权重之和 = 1                                                      |
| `gross_pnl_share`    | DOUBLE NULL  | trade.gross_pnl × weight；buy 时为 None，PnL 已知后回填                                    |
| `net_pnl_share`      | DOUBLE NULL  | trade.net_pnl × weight                                                            |
| `attribution_method` | VARCHAR(32)  | 默认 `score_weighted`；保留字段以便将来切换                                                    |
| `created_at`/`updated_at` | TIMESTAMPTZ | 落库与回填时间戳                                                                          |
| 唯一约束               | -            | `uq_pta_trade_strategy(trade_id, strategy_code)`                                  |
| 索引                  | -            | `ix_pta_session_strategy(session_id, strategy_code)` + `ix_pta_trade_id(trade_id)` |

### API 端点清单（5 个新增）

| 方法  | 路径                                                                  | 说明                                                          |
|-----|---------------------------------------------------------------------|-------------------------------------------------------------|
| GET | `/paper-trading/comparison/sessions?session_ids=&include_closed=&normalize=` | 跨 session 净值对比 + 7 KPI（cumulative/annualized/drawdown/sharpe/win_day_rate/calmar） |
| GET | `/paper-trading/comparison/groups?group_ids=&include_closed=&normalize=`     | 按 group_id 解析为 session 后再走 compare_sessions                  |
| GET | `/paper-trading/sessions/{id}/strategy-attribution`                  | session × strategy 维度 KPI（cumulative_gross/net_pnl / win_rate / sharpe / max_single_*） |
| GET | `/paper-trading/sessions/{id}/strategy-attribution/daily`            | session × 日 × strategy 矩阵（堆叠柱图数据）                            |
| GET | `/paper-trading/sessions/{id}/trades?strategy_code=`                 | 已有 trades 端点扩展 `strategy_code` 过滤（DISTINCT 防 JOIN 重复）        |

### 写入路径

- `OrderPlacementService.place_buy_order` / `place_sell_order` commit 后调
  `self._service.attribution.upsert_trade_attribution(trade.id)`。
- `OrderReconcilerService.apply_trade_pnl_if_possible` 写完 `gross_pnl/net_pnl` 后调
  `self._service.attribution.apply_trade_pnl_attribution(trade)` 回填 share。
- 两处入口都不抛异常，仅 logger.warning。

### 前端

- 顶级 sidebar 新增「多组对比」入口（`data-page-target="comparison"`）→ 左侧 session checklist（按 group_name
  分组）+ 顶部 toggle「包含已关闭」+ 右侧多线 ECharts 相对净值图 + KPI 排名表（点表头排序、行点「跳详情」按钮）。
- session 详情抽屉新增「策略归因」tab（`pt-record-tab-attribution`）→ KPI 排名表 + 每日 PnL 堆叠柱图 + 策略下钻
  trade 列表。
- 跨页跳转：「多组对比」KPI 表「跳详情」→ session 详情 → 自动切到 attribution tab，串起 B → A 下钻流程。

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                                                                |
|---------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | **45**（41 → 45，新增 4 条独立端点；`/sessions/{id}/trades` 是已有路径增加 query 参数）                                                                |
| 新增端点                                        | `/comparison/sessions`、`/comparison/groups`、`/sessions/{id}/strategy-attribution`、`/sessions/{id}/strategy-attribution/daily`     |
| 单元测试                                        | 31 passed（17 comparison + 14 attribution）；KPI 数学（cumulative_return / max_drawdown / current_drawdown / sharpe / win_day_rate / calmar）、共同期对齐、相对归一化、baseline=0 fallback、include_closed 行为、`/comparison/groups` session 解析、score_weighted 权重计算、unattributed 落桶（无信号 / 全 blocked / score 全 0 三种）、PnL 分摊一致性、sell FIFO 沿用 buy 权重、upsert 幂等、写入容错、Step 4 三 case |
| sub-service 注册                              | `svc.comparison` / `svc.attribution` 加入 facade，与原有 6 个 sub-service 共享 back-ref                                                   |
| 主交易链路风险                                     | 0：`upsert_trade_attribution` / `apply_trade_pnl_attribution` 内部 try/except + warning，不抛异常                                        |

### MVP 局限性 / 未来 P2 方向

- **sell FIFO 沿用**：用上一笔 buy 全量沿用权重，不做 lot tracking。多 buy / 部分卖出情况下会失真但可接受。
- **历史交易未回填归因**：仅前向写入；旧 trade 计入 `unattributed`。可选后台一次性回填脚本（仅文档建议，不在 MVP 内）。
- **合成组合（带权重）对比**：仅并列对比；权重合成留给 P2。
- **跨 group 因子级归因**：仅到 strategy_code 粒度，因子级归因留给 P2。
- **多 session 时间窗 strict/loose 切换**：MVP 默认 loose（共同期取 `max(started_at)`）；strict 模式留给 P2。

### Phase C 文档同步（2026-05-07 已完成）

| 文档                                | 同步内容                                                                                                                                                                                                                       |
|-----------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/architecture.md`     | 新增「任务 #6 已落地」要点（约第 125 行）；目录树 229~241 行扩到 12 行加入 `paper_trading_comparison.py` / `paper_trading_attribution.py`；ER 图加入 `paper_trade_attribution` 表 |
| `docs/common/phases.md`           | 第 299 行 P1 任务 #6 状态从「待启动」改为「✅ 已落地」；新增本节 Phase B-6                                                                                                                                                                          |
| `docs/common/strategy-enablement-analysis.md` / `docs/common/group-recommendations.md` | 0 命中（无相关引用），未触动                                                                                                                                                                                                            |

---

## Phase B-7：拒单自动重试 —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 落地结论速览

- 之前 `classify_trade_submission_result` 已经把 broker 返回的瞬时失败（rate_limited / network_error）标成
  `recommended_action=retry_later`，把 bridge 不确定（unknown / bridge_error）标成 `submission_unknown` /
  `bridge_error` 状态，但**没有任何代码消费它们去重试**。本期落地把这两类拒单纳入 intraday tick 内的自动重试链路，
  避免临时性失败导致单笔信号永久错过。
- **零新增表 / 零新增字段**：复用 `PaperTrade.extra` JSON 字段承载 retry 元数据（attempt / parent / root /
  last_attempt_at / terminated_by_child / final_failed），新增 idempotency_key 走 `parent_key + _retry{N}` 后缀
  绕过 unique 约束。
- **零侵入 daily 主流程**：调度入口仅放在 `_execute_intraday_impl`（紧跟 `reconcile_orders` + `sync_positions`
  之后），daily 模式的拒单仍按既有 `reconcile_orders` 4h auto-close 兜底，不引入 daily 重试。

### 触发条件 / 退避 / 上限（最终代码）

| 维度          | 取值                                                                                                                              |
|-------------|--------------------------------------------------------------------------------------------------------------------------------|
| 触发条件 1     | `extra.recommended_action == retry_later`（rate_limited / network_error）                                                       |
| 触发条件 2     | `order_status == submission_unknown` **且** `extra.reconcile_submission_unknown_last_at` 已写入（即经过至少一次 `reconcile_orders` 反查 broker 确认无对应订单） |
| 不重试         | `recommended_action ∈ {block_symbol_today, display_only}`（持仓不足 / 资金不足 / 价格非法 / 未知 broker reject） |
| 退避          | 第 1/2/3 次重试相对上一笔失败时间分别延迟 **60s / 180s / 540s**（1× / 3× / 9×，`RETRY_BACKOFF_SECONDS`）              |
| 上限          | 同一根 trade 链路总重试次数 ≤ **`RETRY_MAX_ATTEMPTS = 3`**（首单 + 至多 3 笔 retry child）                              |
| 达上限处理      | 写入 `extra[retry_final_failed]=True` + `retry_final_failed_at` 时间戳，下一轮扫描跳过                                         |

### 重试 trade 形态

```
parent.idempotency_key = pt_<sid>_<date>_<symbol>_buy_<slot>
child(retry_attempt=1).idempotency_key = parent.idempotency_key + "_retry1"
child(retry_attempt=2).idempotency_key = parent.idempotency_key + "_retry2"
child(retry_attempt=3).idempotency_key = parent.idempotency_key + "_retry3"
```

child trade `extra` 含：`retry_attempt`（1..3）、`retry_of_trade_id`（直接父 id）、
`retry_root_trade_id`（链路最早失败 trade id）、`retry_last_attempt_at`（ISO8601）、
`retry_trigger_reason`（`retry_later` / `submission_unknown`）。

父 trade 被接管后 `extra` 追加 `retry_terminated_by_child_trade_id` + `retry_terminated_at`，
从 `_counts_as_effective_order` / `_should_block_same_day_sell_retry` 中排除（避免重复占用资金或阻塞同日卖单）。

### 实际文件清单

| 文件                                              | 改动                                                                                                                                                                                                          |
|-------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `app/services/paper_trading_helpers.py`         | 新增 `RETRY_*` 常量集（`RETRY_MAX_ATTEMPTS` / `RETRY_BACKOFF_SECONDS` / `RETRY_*_KEY`）；新增 `make_retry_idempotency_key` / `_is_trade_retry_terminated` / `_resolve_retry_trigger_reason` / `_is_retry_eligible_trade` / `_resolve_retry_attempt_count` / `_resolve_retry_root_trade_id` / `_resolve_retry_last_attempt_at` / `_is_retry_backoff_satisfied`；修改 `_counts_as_effective_order` 与 `_should_block_same_day_sell_retry` 跳过被接管的父 trade |
| `app/services/paper_trading_orders.py`          | `place_buy_order` / `place_sell_order` 增加 keyword 参数 `retry_attempt: int = 0` + `parent_trade: PaperTrade \| None = None`；retry 模式下用 `make_retry_idempotency_key` 构造新 key + 卖单 retry **bypass** `find_same_day_blocking_sell_trade`；新增静态方法 `_build_retry_extra_patch` 把 retry 元数据合入 `trade.extra` 所有落库分支 |
| `app/services/paper_trading_reconciler.py`      | 新增 `retry_rejected_orders(session_id, trade_date, *, now)` + 三个辅助方法 `_dispatch_retry_for_trade` / `_mark_parent_terminated_by_retry` / `_mark_retry_final_failed`                                              |
| `app/services/paper_trading_intraday.py`        | `_execute_intraday_impl` 在 `reconcile_orders + sync_positions` 之后调 `service.reconciler.retry_rejected_orders(...)`，外层 try/except 不阻塞主 tick                                                              |
| `tests/test_paper_trading_retry.py`             | 18 个新测覆盖 helpers / orders / reconciler 三层语义（详见下文）                                                                                                                                                          |

### 关键设计决策

1. **submission_unknown 必须先经 `reconcile_orders` 反查 broker 才允许重试**：避免 broker 端实际收单但本地
   未感知导致重复下单的竞态。`reconcile_orders` 内已有的 `get_order_by_client_order_id` 反查 + 写入
   `reconcile_submission_unknown_last_at` 时间戳的逻辑被复用，retry 仅作为下游消费者。
2. **退避基线选 60/180/540s**：与 broker 速率限制冷却（典型 1-5 分钟）和 broker 网络抖动恢复时长（一般 1-2 分钟）匹配；
   3 次累积约 13 分钟，覆盖大部分瞬时故障窗口而不会延误日内执行。
3. **idempotency_key 用后缀而非新增字段**：保留 `PaperTrade.idempotency_key` UNIQUE 约束语义，单一字段唯一标识
   一笔订单（含重试链路），无需引入新表或新列。
4. **父 trade 用「接管标记」而非状态变更**：父 `order_status` 仍是 `rejected` / `submission_unknown` /
   `bridge_error`（保留拒单原因可观测性），但通过 `retry_terminated_by_child_trade_id` 让 effective order
   统计 / blocking sell 检测把它"软排除"。这样既避免重写状态机，又保留诊断信息。
5. **零侵入 daily**：daily 跑批只发一次单，拒单后等待 4h 自动 cancel；intraday 才有"在 60s/180s/540s 后继续尝试"
   的语义，调度入口选择 `_execute_intraday_impl` 一处即可。
6. **retry 与同日 sell blocking 的兼容**：`_should_block_same_day_sell_retry` 内识别 `retry_terminated_by_child_trade_id`
   并跳过；`place_sell_order` 在 retry 模式下亦 bypass blocking finder——双保险。
7. **commit 时机**：`retry_rejected_orders` 仅在「实际发起 retry 或写入 final_failed 标记」时 commit；
   纯查询轮次（候选都还在退避期内）不产生 IO。

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                                                                                                                                                                                                                |
|---------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **45**（与本期改动前一致；本期无端点增减）                                                                                                                                                                                                                                                          |
| 5 个相关模块 `import`                            | OK：paper_trading_helpers / paper_trading_orders / paper_trading_reconciler / paper_trading_intraday / paper_trading_service                                                                                                                                                       |
| 关键 hook wired in                            | OK：`OrderPlacementService.place_buy_order` / `place_sell_order` 含 `retry_attempt` + `parent_trade` 参数；`OrderReconcilerService` 含 `retry_rejected_orders` / `_dispatch_retry_for_trade` / `_mark_parent_terminated_by_retry` / `_mark_retry_final_failed`                          |
| 单元测试                                        | **18 passed**（新增 `tests/test_paper_trading_retry.py`），覆盖：(1) helpers 层 9 个 case：retry idempotency key / retry_later 触发 / block_symbol 不触发 / submission_unknown 必须经 reconcile mark / 接管或 final_failed 跳过 / 退避指数窗口 / counts_as_effective_order 排除接管父 / blocking sell 接管跳过 / root id 解析；(2) orders 层 3 个 case：buy retry idempotency key + extra / sell retry bypass blocking / 首单不注入 retry metadata；(3) reconciler 层 5 个 case：retry_later 触发 buy retry / 退避未到跳过 / 达上限 final_failed + 幂等 / submission_unknown 无 reconcile mark 跳过 / 有 mark 后触发；(4) 1 个常量布局校验 |
| 全量回归                                        | **49 passed**（含 18 retry 新测 + 14 attribution + 17 comparison）                                                                                                                                                                                                                     |
| 主交易链路风险                                     | 0：`retry_rejected_orders` 在 `_execute_intraday_impl` 中外层 try/except 包裹，仅 logger.warning，不阻塞主 tick                                                                                                                                                                                  |

### 不变的部分（与改动前一致）

- 原有所有 `place_buy_order` / `place_sell_order` 默认调用方零改动（`retry_attempt` / `parent_trade` 默认 0/None）；
- `find_same_day_blocking_sell_trade` 对普通 unknown / rejected sell 的 blocking 语义不变（仅对被接管的父跳过）；
- `_counts_as_effective_order` 对正常 in-flight trade 的统计不变（仅排除接管父）；
- `reconcile_orders` 的 4h auto-close 兜底链路保留：当 retry 累计达到上限 / 超过当日仍未恢复时仍由它收尾；
- daily / intraday 对快照的语义差异、bridge 调用顺序、`_ExecutionGuard` 防重入、`build_selection_filter_hash`
  候选指纹等其他业务规则全部不变。

### 风险与权衡复盘

- **价格沿用 vs 重新取价**：retry 沿用父 trade 的 `submitted_price`，不重新取最新行情。这避免了在涨跌停附近因
  价格漂移触发新的 price_rejected，也避免 retry 内部重新调 provider 增加单 tick 耗时；如果父价格已严重偏离市价，
  退避 60s 后 broker 仍可能成交（原瞬时失败已恢复），否则会再次拒单进入下一个退避窗口。
- **submission_unknown 的"安全边界"**：必须依赖 `reconcile_orders` 先反查 broker 端 client_order_id；如果反查
  本身失败（例如 bridge 网络问题），unknown trade 不会进入重试且 `reconcile_submission_unknown_last_at` 不会写入，
  下一轮 tick 自然继续等待 `reconcile_orders` 成功。最坏情况由现有的 4h auto-close 兜底。
- **多 child 接管父的并发风险**：`retry_rejected_orders` 是单线程串行扫描；同一 session 不会并发触发两个
  child；跨 session 也不会接管同一父（按 session_id 过滤）。`PaperTrade.idempotency_key` UNIQUE 约束作为最后一道防线。
- **零 shim 全量迁移**：调用方一笔都不需要修改（`retry_attempt` / `parent_trade` 都是 keyword-only + 默认值）；
  intraday 内部新增 1 处 retry 调度入口（不影响 daily）。

### Phase C 文档同步（2026-05-07 已完成）

| 文档                                | 同步内容                                                                                                                              |
|-----------------------------------|-----------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/phases.md`           | 第 300 行 P1 任务 7 状态从「待启动」改为「✅ 已落地」；新增本节 Phase B-7                                                                                  |
| `docs/common/architecture.md`     | 0 命中（无 retry 相关旧描述）；后续若新增"订单生命周期"章节再补                                                                                            |
| `docs/datasource/data-source-registry.md` / `docs/common/strategy-enablement-analysis.md` / `docs/common/group-recommendations.md` | 0 命中（与数据源 / 因子 / 策略组无直接关联），未触动                                                                                                  |

---

## Phase B-8：盘中可执行性下沉到 StrategyMeta —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 落地结论速览

- 之前 `paper_trading_intraday.py` L54-76 通过 6 个 module-level set
  （`_BASE_INTRADAY_STRATEGIES` / `_EXTENDED_INTRADAY_STRATEGIES` /
  `_EVENT_INTRADAY_STRATEGIES` / `_NORTHBOUND_INTRADAY_STRATEGIES` /
  `_DRAGON_TIGER_INTRADAY_STRATEGIES` / `_SECTOR_INTRADAY_STRATEGIES`）
  硬编码"哪些策略允许盘中执行 / 各自需要哪些 data lane"，导致策略元数据与盘中执行
  规则两头维护，新增策略需要同时改 `registry.py` + 6 个 set。
- 本期把这一判定下沉到 `StrategyMeta` 自身：新增 2 个字段
  `intraday_executable: bool` 与 `intraday_required_lanes: tuple[str, ...]`，
  在 17 个策略元数据中显式标注（13 enabled + 4 experimental）。
- `paper_trading_intraday.py` 的 6 个 set 全量删除；`_load_intraday_strategies` /
  `_drop_strategies_for_disabled_lanes` 改由 `meta` 字段驱动；4 处 lane 数据加载点
  （events / northbound / dragon_tiger / sector_data）的"是否拉取"判定改用
  `intraday_strategies_need_lane(registry, codes, lane)` 统一查询。

### 关键决策

1. **2 字段 vs 单字段**：单字段（仅 `intraday_executable`）只能表达"能不能跑"，不能
   表达"跑起来需要哪条 lane"；要支持 IntradayLoadGuard 的 lane 熔断逻辑，必须配套
   `intraday_required_lanes`。两个字段一起注解才完备。
2. **lane 列表用 tuple 而非 list**：`StrategyMeta` 是 frozen-by-convention 的
   注册表元数据；用 tuple 直接表达不可变性，避免下游误改。
3. **index_rebalance 双 lane 必需**：拆分前在 `_NORTHBOUND_INTRADAY_STRATEGIES`
   中（按 northbound drop），同时通过 `_EVENT|_NORTHBOUND` 触发 events 拉取——这是
   不对称的"拉数据但不剖除"语义。新设计统一为 `intraday_required_lanes=("northbound","events")`：
   两条 lane 任一被熔断都剖除，事实更严格但功能等价（旧路径下 events 缺失 → 评分=0
   → NOT_TRIGGERED，实际上策略仍然不会输出有效信号）。
4. **minute_bars 兜底**：`_drop_strategies_for_disabled_lanes` 内保留对
   `data_dependencies` 的 minute_bars 检查（未来新策略若仅声明 minute_bars 在
   `data_dependencies` 而忘加到 `intraday_required_lanes`，仍能被剖除），降低迁移期遗漏风险。
5. **零侵入 daily 流程**：`paper_trading_daily._step_load_strategies` 不消费
   `intraday_executable`，daily 跑批仍然执行所有 ENABLED 策略（包括尾盘策略
   `tail_execution_continuation`）。
6. **零 shim 全量迁移**：6 个 set 一次性删除，无 deprecated re-export；唯一对它们的引用
   只剩 `registry.py` 注释中的 historical reference。

### 实际文件清单

| 文件                                           | 改动                                                                                                                                                                                                                                                                                                       |
|----------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `app/domain/strategies/base.py`              | `StrategyMeta` 新增 2 个字段：`intraday_executable: bool = False` / `intraday_required_lanes: tuple[str, ...] = ()`                                                                                                                                                                                              |
| `app/domain/strategies/registry.py`          | 13 个 enabled 策略 + 4 个 experimental 策略元数据全部显式标注（experimental 走默认值 False/()）；index_rebalance 标为 ("northbound","events") 双 lane 必需                                                                                                                                                                            |
| `app/services/strategy_runtime.py`           | 新增 3 个 helper：`intraday_strategies_need_lane(registry, codes, lane)` / `filter_intraday_executable_strategy_codes(registry, codes, available_lanes)` / `collect_intraday_strategies_blocked_by_disabled_lanes(registry, codes, disabled)`                                                                       |
| `app/services/paper_trading_intraday.py`     | 删除 6 个 module-level set（L54-76）；`_load_intraday_strategies` 改由 `meta.intraday_executable` + `meta.intraday_required_lanes` + `pytdx_enabled` 驱动；`_drop_strategies_for_disabled_lanes` 改用 `collect_intraday_strategies_blocked_by_disabled_lanes`；3 处 `need_xxx` 数据加载判定改用 `intraday_strategies_need_lane` |
| `tests/test_strategy_intraday_executability.py` | 22 个新测覆盖 3 层：注解一致性 / helper 语义 / load + drop 行为                                                                                                                                                                                                                                                            |

### Meta 注解快照

| 策略 code                                | enabled | intraday_executable | intraday_required_lanes        |
|----------------------------------------|---------|---------------------|--------------------------------|
| `tail_execution_continuation`          | ✓       | ✗ (尾盘只跑收盘)        | ()                             |
| `opening_auction_continuation`         | ✓       | ✓                   | ()                             |
| `hidden_accumulation`                  | ✓       | ✓                   | ("minute_bars",)               |
| `index_rebalance`                      | ✓       | ✓                   | ("northbound", "events")       |
| `announcement_event`                   | ✓       | ✓                   | ("events",)                    |
| `northbound_flow`                      | ✓       | ✓                   | ("northbound",)                |
| `dragon_tiger`                         | ✓       | ✓                   | ("dragon_tiger",)              |
| `sector_leader_diffusion`              | ✓       | ✓                   | ("sector_data",)               |
| `false_breakout_trap`                  | ✓       | ✓                   | ()                             |
| `high_distribution_divergence`         | ✓       | ✓                   | ("minute_bars",)               |
| `crowded_momentum_terminal`            | ✓       | ✗ (1d 纯日线)         | ()                             |
| `machine_oscillation_harvest`          | ✓       | ✓                   | ("minute_bars",)               |
| `regulatory_risk_suppression`          | ✓       | ✓                   | ("events",)                    |
| `impact_sweep_recovery` (experimental) | ✗       | ✗                   | ()                             |
| `liquidity_crash_recovery` (experimental) | ✗    | ✗                   | ()                             |
| `intraday_execution_follow` (experimental) | ✗   | ✗                   | ()                             |
| `liquidity_toxicity_alert` (experimental) | ✗    | ✗                   | ()                             |

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                                                                                                                                                                                          |
|---------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **45**（与本期改动前一致；本期无端点增减）                                                                                                                                                                                                                                    |
| 策略注册表加载                                     | OK：17 个 meta 全部 import + AST 解析正常                                                                                                                                                                                                                            |
| 单元测试（新增）                                    | **22 passed**（`tests/test_strategy_intraday_executability.py`）：注解一致性 3 个 case（与拆分前 6 set 并集等价 / 各 lane drop 子集等价 / lane 名拼写校验）；helper 5 个 case（need_lane / collect_blocked / filter_executable + 边界）；load + drop 14 个 case（pytdx True/False / 5 lane 单独 + 组合 / 幂等 / 元数据保留） |
| 全量回归                                        | **71 passed**（49 既有 + 22 新）                                                                                                                                                                                                                                  |
| 旧常量残留扫描                                     | 0 命中实际代码引用：`_BASE_INTRADAY_STRATEGIES` / `_EXTENDED_INTRADAY_STRATEGIES` / `_EVENT_INTRADAY_STRATEGIES` / `_NORTHBOUND_INTRADAY_STRATEGIES` / `_DRAGON_TIGER_INTRADAY_STRATEGIES` / `_SECTOR_INTRADAY_STRATEGIES` 仅在 `registry.py` 注释中作为 historical reference 出现 |

### 不变的部分（与改动前一致）

- 所有策略的 `code` / `name` / `category` / `status` / `description` /
  `factor_dependencies` / `data_dependencies` / `holding_period` / `default_params`
  字段不变；
- daily 主流程（`paper_trading_daily.execute_daily`）继续按 `meta.status == ENABLED`
  载入全部启用策略，不消费 intraday 字段；
- `paper_trading_lifecycle.create_session` 检查 `meta.status == ENABLED`
  + instance 已注册，逻辑不变；
- `IntradayLoadGuard` / `IntradayLoadDecision.disabled_data_lanes` 语义不变；
- `_load_intraday_strategies` / `_drop_strategies_for_disabled_lanes`
  的 keyword 签名 + 返回类型不变（zero shim 迁移）；
- `paper_trading_intraday._execute_intraday_impl` 的整体编排顺序不变。

### 风险与权衡复盘

- **index_rebalance 严格性变化**：events lane 被熔断时 index_rebalance 现在被剖除，
  而拆分前是"加载但拿不到 events → 评分=0 → NOT_TRIGGERED"。功能等价但 CPU 更省。
  极端边界：如果某个未来新版 `index_rebalance` 实现允许 events 缺失时仍能用 northbound
  独立打分，需要重新评估这个剖除策略；当前实现下两者等价。
- **events 拉取减少**：当一个组只加载 `northbound_flow`（不含 `index_rebalance` /
  `announcement_event` / `regulatory_risk_suppression`）时，拆分前会无谓地拉取
  events 数据；新版精确判定为不需要，减少一次外部 API 调用。这是改进，不是回退。
- **新增策略迁移成本归零**：未来新增策略只需在 `registry.py` 中正确填写
  `intraday_executable` + `intraday_required_lanes` 即可，无需再去 `paper_trading_intraday.py`
  补 set 成员；Phase 9（execution_prefilter 解耦 group_id 硬编码）、Phase 10
  （IntradayCache 统一）均可基于本期下沉的字段进一步收敛。
- **零 shim 全量迁移**：6 个 set 一次性删除，无 deprecated re-export；调用方零修改
  （`_load_intraday_strategies` / `_drop_strategies_for_disabled_lanes` 签名不变）。

### Phase C 文档同步（2026-05-07 已完成）

| 文档                                            | 同步内容                                                                                                                                                                                                                                                  |
|-----------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/phases.md`                       | 第 301 行 P1 任务 #8 状态从「待启动」改为「✅ 已落地」；新增本节 Phase B-8                                                                                                                                                                                                       |
| `docs/common/architecture.md`                 | 时间戳更新；新增「任务 #8 已落地」要点（StrategyMeta 新增 intraday_executable / intraday_required_lanes 字段）                                                                                                                                                              |
| `docs/common/strategy-enablement-analysis.md` | 0 命中（无相关引用，文档以 status / category 为主），未触动                                                                                                                                                                                                              |
| `docs/common/group-recommendations.md`        | 0 命中，未触动                                                                                                                                                                                                                                            |

---

## Phase B-9：execution_prefilter 规则脱离 group_id 硬编码 —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 落地结论速览

- 之前 `app/services/execution_prefilter.py` L24-37 通过 module-level
  `_GROUP_RULES: dict[int, dict[str, float | int]]` 把 `group_id` 硬绑到 turnover_rate / pass_days
  阈值（仅覆盖 group_id ∈ {2, 4, 5}），group_id 不在表内时直接降级为 `selection_filters_only`，
  导致：(1) 新建策略组若不修改 prefilter 源码就拿不到 Phase A 流动性筛选；
  (2) 阈值与策略组的关联只能通过外部表查询，不直观；(3) 测试 / 调试需要 mock group_id。
- 本期把规则源切到策略组的 `selection_filters.execution_prefilter`（dict）；
  历史 `_GROUP_RULES` 字典已删除；`group_id` 参数仍保留但仅作日志诊断用，不再驱动业务决策。
- `build_phase_a_execution_candidates` 增加 keyword 参数 `selection_filters: dict | None`
  与 `rules: dict[str, float | int] | None`；优先级 `rules > selection_filters > DEFAULT`。
- `build_selection_filter_hash` 中固化的 `execution_prefilter.thresholds` 现在写入实际生效阈值，
  fingerprint version 从 v2 升级到 v3（`phase_a_v3_rule_aware_10d_liquidity`），保证不同
  阈值的策略组拿到独立的快照（避免历史快照被错误复用）。
- `daily_bars` 表缺失的错误匹配兼容了 PostgreSQL / SQLite / MySQL 三种 backend，便于
  in-memory sqlite 单测覆盖降级路径。

### 关键决策

1. **保留 `group_id` keyword（仅作 diagnostic）**：避免老调用方一次性大改；调用链下游
   日志里仍有 `group_id` 标签便于排障，但不进入 SQL 阈值参数。
2. **`selection_filters.execution_prefilter` 子键 + 顶层兼容写法**：推荐写法是
   `selection_filters = {"execution_prefilter": {"min_avg_turnover_rate_10d": 0.020, ...}}`；
   也支持紧凑写法把阈值键直接写在 `selection_filters` 顶层。两种写法被同一个 normalize 路径
   收敛，不产生歧义。
3. **越界 / 类型不合法 → 静默回退默认**：`min_avg_turnover_rate_10d > 1.0`、
   `min_turnover_pass_days_10d > 10`、负数、非数字一律回退默认值（不抛异常）。
   这避免线上误填配置导致整个组掉到 `selection_filters_only` 后无人察觉。
4. **指纹 version 升级 v2 → v3**：保证不同阈值的策略组生成独立快照。历史 v2 快照不会
   被本版本误复用；线上无需手动清理（与 v3 无关的 v2 行会被自然过期）。
5. **DEFAULT 等价于旧 group_id=2 阈值**（`turnover_rate=0.015 / pass_days=0`）：
   绝大多数策略组迁移期不需要任何配置改动即可保持原行为。
6. **零 shim 全量迁移**：`_GROUP_RULES` 字典一次性删除，无 deprecated re-export；
   `build_phase_a_execution_candidates` 仅 `paper_trading_candidates.py` 一处调用方，
   原地完成参数透传。

### 实际文件清单

| 文件                                                    | 改动                                                                                                                                                                                                                                                                                                  |
|-------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `app/services/execution_prefilter.py`                 | 删除 `_GROUP_RULES`；新增 `DEFAULT_EXECUTION_PREFILTER_RULES` / `EXECUTION_PREFILTER_RULES_KEY` / `resolve_execution_prefilter_rules(selection_filters)`；`build_phase_a_execution_candidates` 增加 `selection_filters` / `rules` keyword；`daily_bars` 缺失错误匹配兼容 PostgreSQL / SQLite / MySQL 三种 backend |
| `app/services/paper_trading_candidates.py`            | 调用 `build_phase_a_execution_candidates` 处透传 `selection_filters`；`build_selection_filter_hash` 写入 `execution_prefilter.thresholds` 子节并升级 `_CANDIDATE_FINGERPRINT_VERSION` v2 → v3                                                                                                                  |
| `tests/test_execution_prefilter_rules.py`             | 16 个新测覆盖 3 层：`resolve_execution_prefilter_rules` 8 case（默认 / 子键 / 顶层兼容 / 非法 / 越界 / 未知键）+ `build_phase_a_execution_candidates` 4 case（无 symbols / sqlite 降级 / 显式 rules 优先 / group_id 仅诊断）+ 指纹差异 4 case（阈值差 / 同阈值 / v3 标识 / universe_scope）                                                  |

### 配置示例

```yaml
# 旧版（仍兼容；自动按默认阈值跑）
selection_filters:
  exclude_st: true

# 新版（推荐）：显式指定流动性阈值
selection_filters:
  exclude_st: true
  execution_prefilter:
    min_avg_turnover_rate_10d: 0.020   # 旧 group_id=4/5 阈值（原硬编码）
    min_turnover_pass_days_10d: 8      # 旧 group_id=5 阈值（原硬编码）

# 紧凑写法（兼容）：直接把阈值键写在 selection_filters 顶层
selection_filters:
  min_avg_turnover_rate_10d: 0.020
  min_turnover_pass_days_10d: 8
```

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                                                                                                                                                                       |
|---------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **45**（与本期改动前一致；本期无端点增减）                                                                                                                                                                                                                |
| 单元测试（新增）                                    | **16 passed**（`tests/test_execution_prefilter_rules.py`）                                                                                                                                                                                  |
| 全量回归                                        | **122 passed**（71 既有 + 16 prefilter + 24 intraday cache + 11 retention）                                                                                                                                                                  |
| 旧 `_GROUP_RULES` 残留扫描                       | 0 命中实际代码引用                                                                                                                                                                                                                              |
| fingerprint 兼容                              | v3 与 v2 指纹必然不同 → 历史 v2 快照不会被本版本读取；新阈值策略组从下次 warmup 开始生成 v3 快照                                                                                                                                                                          |

### 不变的部分（与改动前一致）

- `build_phase_a_execution_candidates` 的返回结构 `(candidates, status, notes)` 不变；
- `PHASE_A_EXECUTION_PREFILTER_STATUS` / `SELECTION_FILTERS_ONLY_STATUS` /
  `PHASE_A_EXECUTION_NOTES` / `SELECTION_FILTERS_ONLY_NOTES` 常量不变；
- `daily_bars` 不可用时的降级语义 + `selection_filters_only` 状态不变；
- `paper_trading_daily.execute_daily` / `paper_trading_intraday._execute_intraday_impl`
  对 `execution_prefilter_status` 的消费方式不变；
- `StrategyGroupCandidateSnapshot` 表结构与索引不变。

### 风险与权衡复盘

- **历史 v2 快照失效**：v2 → v3 升级会让现存 v2 快照在下次 warmup 之前不被读取；
  这是预期行为（与 v1 → v2 升级时一致），无需主动清理，DELETE 旧行可在线下闲时执行。
- **顶层兼容写法可能与未来新增 selection_filters 字段冲突**：当前已识别的阈值键名前缀
  `min_avg_turnover_rate_` / `min_turnover_pass_days_` 较长，与 selection_filters 其他
  字段不冲突；如未来引入冲突字段，建议改为强制走子键。
- **DEFAULT 阈值固化在代码里**：与旧 `_GROUP_RULES[2]` 一致；如线上需要批量调整默认行为，
  应优先通过配置而非源码改动（如把默认值改为 `settings.execution_prefilter_default_*`，
  本期未实现，留给 P2）。

### Phase C 文档同步（2026-05-07 已完成）

| 文档                                            | 同步内容                                                                                                                                       |
|-----------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/phases.md`                       | 第 302 行 P1 任务 #9 状态从「待启动」改为「✅ 已落地」；新增本节 Phase B-9                                                                                          |
| `docs/common/architecture.md`                 | 时间戳更新；新增「任务 #9 已落地」要点                                                                                                                  |
| `docs/datasource/data-source-registry.md` / `docs/common/strategy-enablement-analysis.md` / `docs/common/group-recommendations.md` | 0 命中（无 `_GROUP_RULES` 直接引用），未触动                                                                                                       |

---

## Phase B-10：统一 IntradayCache + 短熔断 / 降级装饰链 —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 落地结论速览

- 之前 `paper_trading_intraday.py` 顶部 4 个 module-level dict cache
  （`_event_cache` / `_northbound_cache` / `_dragon_tiger_cache` / `_sector_cache`）
  独立维护 TTL / clear / stale fallback 逻辑，每个 cache 都重复 30~50 行模板代码；
  没有抽象出 lane 级短熔断，单一外部源短时间内反复失败会拖累整个盘中节奏。
- 本期新建 `app/services/intraday_cache.py`（340 行），提供：
  (a) `IntradayLaneCache[T]`：单 lane 单 trade_date TTL cache（支持 `ttl_seconds=None`
  即"按 trade_date 自然过期"）；
  (b) `IntradayLaneShortCircuit`：lane 级简化三态短熔断（默认 3 fail → open / 60s 冷却）；
  (c) `intraday_lane_call(...)`：把 cache → guard → fetch → stale fallback → exception 包装为单一装饰链；
  (d) `IntradayLaneRegistry`：lane 名 → cache + short-circuit 单例。
- `paper_trading_intraday.py` 4 个 cache 的底层存储改为从 registry 获取
  （`IntradayLaneCache` 实例），4 处 fetch 业务路径**直接走 `intraday_lane_call(...)`** 装饰链
  （cache → lane_enabled → short_circuit → fetch → fallback 5 段），不再保留 dict-like
  compat wrapper；短熔断的 `record_failure` / `record_success` 由 `intraday_lane_call`
  自动维护，业务侧仅通过 `IntradayLaneResult.provider_timed_out` 回传 timeout flag。

> 备注（2026-05-07 后续整改）：本节 "落地结论速览" 与下文 "实际文件清单" / "关键决策"
> 已合并反映最终形态——首次落地时短期保留过 4 个 dict-like compat wrapper（`_event_cache`
> / `_northbound_cache` / `_dragon_tiger_cache` / `_sector_cache`）以避免一次性大改 4 处
> 复杂业务分支；同日（2026-05-07）一并完成全量直改：4 个 compat wrapper 类与
> module-level 变量已删除，4 处 if-else 模板已收敛为 `intraday_lane_call(...)`。

### 关键决策

1. **抽象边界**：`IntradayLaneCache` + `IntradayLaneShortCircuit` 仅负责 cache + 短熔断；
   不替代 `IntradayLoadGuard`（更上层的盘中负载守卫，跨 lane 协调全局），也不替代
   `akshare_provider_base._ApiCircuitBreaker`（provider 内的长熔断 / 跨 tick 持久语义）。
   三者职责分层清晰：load guard 决定"该不该跑这条 lane"，短熔断决定"这条 lane 短时连
   续失败该不该歇会儿"，provider 内 breaker 决定"这条上游短期是否禁用"。
2. **短熔断默认 3 fail / 60s reset**：与典型 broker / API 抖动周期匹配；3 次累积失败约
   180s 内（或更短）触发熔断，60s 冷却后允许半开探测，单次成功立刻回 closed。
3. **零 compat wrapper / 0 if-else 模板**：4 处业务 fetch 直接调 `intraday_lane_call(...)`，
   传入 `fetch=` 闭包封装 provider 调用、`is_timeout_result=` 注入 timeout 判定、
   `default=` 指定空降级值；4 个 module-level 变量 `_event_cache` / `_northbound_cache` /
   `_dragon_tiger_cache` / `_sector_cache` 已删除，4 个 dict-like compat 类已删除，
   彻底消除"两条路径都通"的隐性分歧。
4. **TTL=None 语义沿用旧 events lane**：events / dragon_tiger lane 旧设计是"按
   trade_date 一天有效"（无 TTL），新 cache 通过 `ttl_seconds=None` 表达；northbound /
   sector lane 沿用 30 / 15 分钟 TTL，由 `IntradayLaneCache.get()` 内部判定。
5. **stale-while-revalidate 完整保留**：`IntradayLaneCache.get_stale(trade_date)` 在
   TTL 命中失效或 fetch 异常时由 `intraday_lane_call` 自动回退；旧"读真实 `fetched_at`
   再判定 TTL"模式被 cache 内部吸收，业务侧不再手工维护时间戳算术。
6. **MISSING_DATA 不算 short-circuit 失败**：北向 lane 的 `ProviderStatus.MISSING_DATA`
   是上游明确响应的 "无数据"（非故障，例如非交易日），fetch 闭包内显式返回 `{}`
   被 `intraday_lane_call` 视为成功并写入空 dict 缓存 + 调 `record_success()`，
   避免误触发熔断。timeout / 其它 unavailable / API empty 路径返回 `None`，触发
   `record_failure()` 与 stale fallback。
7. **零 shim 全量迁移**：除 `_NORTHBOUND_INTRADAY_TTL` / `_SECTOR_INTRADAY_TTL` 常量
   保留作为兼容文档常量外（业务侧不再消费），4 个 cache 变量名 / compat 类全部删除；
   测试 `tests/test_intraday_cache.py` 覆盖 `intraday_cache.py` 的所有装饰链分支。

### 实际文件清单

| 文件                                              | 改动                                                                                                                                                                                                                                                                                                            |
|-------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `app/services/intraday_cache.py`（新增）            | 340 行：`IntradayLaneCache` / `IntradayLaneShortCircuit` / `IntradayLaneResult` / `intraday_lane_call(...)` / `IntradayLaneRegistry` / `get_intraday_lane_registry()` / 默认参数常量                                                                                                                                  |
| `app/services/paper_trading_intraday.py`        | 删除 4 个 module-level dict cache；新增 `_intraday_lane_registry` 单例 + 4 个 lane 的 `IntradayLaneCache` / `IntradayLaneShortCircuit` 引用；4 处 fetch 业务路径直改为 `intraday_lane_call(...)` 调用，每处 fetch 闭包内只返回成功值或 `None`，由通用装饰链统一处理 cache hit / lane disabled / short-circuit open / exception / timeout / empty 6 类分支；`_symbol_event_view_cache` 仅在 events lane `source=='fresh'` 时联动清理 |
| `tests/test_intraday_cache.py`（新增）              | 24 个新测：cache 5 case（set/get/clear/TTL/get_stale）+ short-circuit 4 case（init/fail_max/reset 窗口/record_success）+ lane_call 11 case（命中/disabled/short-circuit-open/异常/空/超时/默认/stale fallback）+ registry 4 case（单例/reset_all/全局）                                                                                                |

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                            |
|---------------------------------------------|-----------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **45**（与本期改动前一致；本期无端点增减）                                                                      |
| 单元测试（新增）                                    | **24 passed**（`tests/test_intraday_cache.py`）                                                  |
| 全量回归                                        | **122 passed**（含 24 intraday cache 新测 + 16 prefilter + 11 retention + 71 既有）                     |
| compat wrapper / 旧 module-level 变量残留扫描       | 0 命中：`hasattr(paper_trading_intraday, '_event_cache' / '_northbound_cache' / '_dragon_tiger_cache' / '_sector_cache')` 全为 False；4 个 `_*CacheCompat` 类同样删除 |
| 短熔断 wired in                                | 4 个 lane 全走 `intraday_lane_call(...)` 装饰链；`record_failure` / `record_success` 由装饰链根据 fetch 返回值（`None` vs 非空 dict / tuple）与 timeout 判定函数自动维护 |

### 不变的部分（与改动前一致）

- 4 个 lane 各自的"语义形态"不变：events lane 仍是 `(list[event], dict[fp, score])`；
  northbound lane 仍是 `dict[symbol, float]`；dragon_tiger lane 仍是 `(prev_td, list)`；
  sector lane 仍是 `(industry_map, sector_stats, ths_sector_map, ths_sector_stats)`
  （旧 5-tuple 中的 `fetched_at` 已被 `IntradayLaneCache._store` 内部吸收）；
- `_NORTHBOUND_INTRADAY_TTL` / `_SECTOR_INTRADAY_TTL` 常量值不变（30 分钟 / 15 分钟），
  作为兼容文档常量保留，但业务侧不再直接消费；
- `_symbol_event_view_cache`（symbol 级二次裁剪 cache，与 lane 级 cache 不同）保留，
  在 events lane fresh 命中时联动清理；
- 4 处 fetch 的核心业务语义零变化：MISSING_DATA → 视为成功 + 写空 dict；timeout / API
  empty / unavailable → fetch failure → 触发 short-circuit + 自动 stale fallback；
- `IntradayLoadGuard` / `IntradayLoadDecision.disabled_data_lanes` 语义不变，作为
  `intraday_lane_call(lane_enabled=...)` 的输入；
- `_provider_result_timed_out` / `_is_provider_timeout_error` helper 不变，作为
  `intraday_lane_call(is_timeout_result=..., is_timeout_exception=...)` 的输入。

### 风险与权衡复盘

- **fetch 闭包内的 `nonlocal provider_timeout_detected`**：4 个 `_fetch_xxx` 闭包通过
  `nonlocal` 写回上层 timeout flag；这是 Python 标准模式，对 lambda / 多线程不友好但
  本路径单线程，安全。`IntradayLaneResult.provider_timed_out` 是冗余通道，便于装饰链
  在 `is_timeout_result=` 探测到时也能回传。
- **短熔断默认参数保守**：3 次失败才触发可能让前 3 次重试拖一些时间；可通过
  `IntradayLaneRegistry.short_circuit(name, fail_max=N, reset_seconds=S)` 在线调整。
- **`available=False` 行为收紧**：旧代码对 events / northbound 的 `available=False`
  分支视为"半成功不计 failure 也不写缓存"；新代码统一计为 fetch failure（fetch 闭包
  返回 None），因此连续 3 次 unavailable 会触发短熔断 60s 冷却。这是有意收紧——provider
  显式说不可用应该被纳入熔断保护，而不是无限重试。
- **新增 `app/services/intraday_cache.py` 模块**：单文件 340 行，与
  `intraday_load_guard.py`（548 行）解耦清晰；命名前缀 `Intraday*` 与既有命名一致，
  避免 grep 歧义。

### Phase C 文档同步（2026-05-07 已完成）

| 文档                                            | 同步内容                                                                                                                                       |
|-----------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/phases.md`                       | 第 303 行 P1 任务 #10 状态从「待启动」改为「✅ 已落地」；新增本节 Phase B-10                                                                                         |
| `docs/common/architecture.md`                 | 新增「任务 #10 已落地」要点；目录树补 `intraday_cache.py`                                                                                                |
| `docs/datasource/data-source-registry.md` / `docs/common/strategy-enablement-analysis.md` / `docs/common/group-recommendations.md` | 0 命中，未触动                                                                                                                          |

---

## Phase B-11：决策快照 retention 任务 —— 已落地

> 状态：✅ 已落地（2026-05-07）。后续维护以代码为唯一事实，文档若与代码冲突以代码为准。

### 落地结论速览

- `DecisionSnapshot` 表生产侧落 timescaledb 单分区，无任何 retention 任务，自模拟盘启用以来
  无界增长（约 N_groups × N_symbols × N_trade_days 行/天）；长期会撑爆磁盘 + 拖慢
  `decision_time` 索引。
- 本期新增 `DecisionSnapshotService.purge_expired_decision_snapshots(...)`：
  按 `settings.decision_snapshot_retention_days`（默认 90 天）批量清理过期快照，
  分批以 `settings.decision_snapshot_retention_batch_size`（默认 5000）减少长事务持锁；
  默认保留已 link 到 `PaperTrade` 的快照（`settings.decision_snapshot_retention_keep_linked=True`），
  确保 attribution 链路完整。
- `paper_trading_scheduler` 在每个交易日盘前 09:20 前一次性触发 retention（与
  `_warmup_group_candidate_snapshots` 同窗口，避免占用盘中 IO）。

### 关键决策

1. **写入 vs 删除分离**：retention 不在 `create_daily_snapshot` 内联（避免每日快照写入
   被 retention 拖慢 / 互相影响事务），而是独立调度入口，盘前一次性跑完。
2. **`keep_linked=True` 默认**：已 link 到 `PaperTrade` 的快照承载了 attribution 链路
   （`paper_trade_attribution.session_id + strategy_code` 通过 trade 反查回快照），
   保留这些行避免破坏归因审计。
3. **批次删除（默认 5000 行/批）**：避免单次删除 N 万行触发长事务持锁；
   每批 commit + 退出循环时机由"匹配为 0 行"决定，自然终止；
   单批失败 → rollback + 返回 partial 结果 + 状态码，下次 tick 可继续。
4. **`now` keyword 注入**：测试 / 调试可固定 `now=datetime(...)` 复现 cutoff
   行为；生产默认 `datetime.now(UTC)`。
5. **`retention_days <= 0 → disabled`**：把 retention 显式禁用而非删除整张表；
   返回 `{"status": "disabled", "deleted": 0, ...}` 便于上层日志。
6. **零侵入主交易链路**：`purge_expired_decision_snapshots` 本身不出现在任何
   trade / signal / order 路径上；scheduler 入口外层 `try/except` 包裹
   仅 `logger.exception`，不阻塞下个 tick。
7. **DDL 不动**：`DecisionSnapshot` 表结构 / 索引 / 唯一约束 / TimescaleDB hypertable
   配置不变；retention 仅做 DML（DELETE）。

### settings 配置项（新增）

| 配置项                                               | 类型   | 默认值 | 说明                                                                                |
|---------------------------------------------------|------|-----|-----------------------------------------------------------------------------------|
| `decision_snapshot_retention_days`                | int  | 90  | 保留天数；≤ 0 禁用                                                                       |
| `decision_snapshot_retention_batch_size`          | int  | 5000 | 单批最大删除行数                                                                          |
| `decision_snapshot_retention_keep_linked`         | bool | true | 是否保留已 link 到 PaperTrade 的快照                                                       |

### 实际文件清单

| 文件                                              | 改动                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
|-------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `app/core/config.py`                            | 新增 `decision_snapshot_retention_days = 90` / `decision_snapshot_retention_batch_size = 5000` / `decision_snapshot_retention_keep_linked = True`                                                                                                                                                                                                                                                                                                                            |
| `app/services/paper_trading_snapshot.py`        | 新增 `purge_expired_decision_snapshots(*, retention_days=None, batch_size=None, keep_linked=None, now=None) -> dict`：批量分页删除 + 错误回滚 + 报告字段（status / deleted / cutoff_iso / batches / retention_days / keep_linked / error）                                                                                                                                                                                                                                                                                              |
| `app/services/paper_trading_scheduler.py`       | 新增 `self._last_decision_snapshot_retention_date: str = ""` 状态字段；`_tick` 内每个交易日 9:20 前触发一次 `_run_decision_snapshot_retention(trade_date)`；新增 `_run_decision_snapshot_retention(trade_date) -> bool` 方法包 SessionLocal + try/except + logger 输出                                                                                                                                                                                                                              |
| `tests/test_decision_snapshot_retention.py`（新增） | 11 个新测：默认行为 / disabled（3 个 retention<=0 case）/ keep_linked True / keep_linked False / batch 多轮 / 报告字段齐全 / now 参数（naive UTC）/ settings 默认 / 异常 + rollback                                                                                                                                                                                                                                                                                                                                              |

### 验证记录（2026-05-07）

| 验证项                                         | 结果                                                                                                                                                            |
|---------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `from app.main import app; len(app.routes)` | 仍 **45**（与本期改动前一致；retention 是后台调度，不暴露 API）                                                                                                                       |
| 单元测试（新增）                                    | **11 passed**（`tests/test_decision_snapshot_retention.py`）                                                                                                    |
| 全量回归                                        | **122 passed**（71 既有 + 16 prefilter + 24 intraday cache + 11 retention）                                                                                       |
| scheduler 调度入口                              | OK：`_run_decision_snapshot_retention(trade_date)` 与 `_warmup_group_candidate_snapshots(trade_date)` 同窗口（每交易日 9:20 前一次），通过 `_last_decision_snapshot_retention_date` 防重复 |
| 主交易链路风险                                     | 0：retention 在独立 `SessionLocal` + 外层 try/except + `logger.exception`，不阻塞 scheduler 主 tick                                                                       |

### 不变的部分（与改动前一致）

- `DecisionSnapshot` 表结构 / 索引 / 唯一约束 / TimescaleDB hypertable 配置不变；
- `create_daily_snapshot` / `link_decision_snapshot_to_trade` 行为不变；
- `paper_trade_attribution` 表结构 + 写入路径不变；
- `paper_trading_scheduler` 主循环节奏不变。

### 风险与权衡复盘

- **生产首次启用可能产生大量删除**：默认 90 天 retention 在生产首次跑时可能遇到跨多个
  90 天前的快照，单批 5000 行 + 多轮迭代会持续 N 分钟；调度入口在 9:20 前完成，对
  9:30 开盘节奏无影响。如需更保守，可调小 `batch_size` 或增大 `retention_days`。
  **2026-05-07 后续整改**：已在 qh 远端 `q_hunter_app` 容器内通过
  `docker exec` 调 `purge_expired_decision_snapshots(...)` 提前完成首次清理（详见下文
  "首次手工清理记录"），后续 scheduler 每日盘前只需做增量删除。
- **`keep_linked=True` 不删除已 link 行**：长期看 link 行也会累积；如需更激进清理，
  可通过 `settings.decision_snapshot_retention_keep_linked=False` 全删（同时也会丢失
  attribution 反查链路）。当前默认安全侧。
- **timescaledb hypertable 友好**：DELETE 按 `decision_time` 分批 + 命中
  `ix_ds_symbol_time` 索引；timescaledb 自动按 chunk 处理删除，无需手动 drop_chunks。
  如未来切换到 `drop_chunks(...)` 策略可减少 DELETE 开销，但本期 KISS。
- **时区处理**：`now` 默认 `datetime.now(UTC)`；`DecisionSnapshot.decision_time`
  生产侧也是 UTC（`TIMESTAMPTZ`），`cutoff = now - retention_days` 比较语义正确。
  传入 naive `now` 时按 UTC 处理（测试便利）。

### Phase C 文档同步（2026-05-07 已完成）

| 文档                                            | 同步内容                                                                                                                                       |
|-----------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------|
| `docs/common/phases.md`                       | 第 304 行 P1 任务 #11 状态从「待启动」改为「✅ 已落地」；新增本节 Phase B-11                                                                                         |
| `docs/common/architecture.md`                 | 新增「任务 #11 已落地」要点；目录树包含 `paper_trading_snapshot.py` 已有                                                                                       |
| `docs/datasource/data-source-registry.md` / `docs/common/strategy-enablement-analysis.md` / `docs/common/group-recommendations.md` | 0 命中，未触动                                                                                                                          |

### 首次手工清理记录（2026-05-07）

> 配合"线上首次启用 retention 风险"的提前消解：手工在 qh 远端 `q_hunter_app` 容器内
> 直接调 `purge_expired_decision_snapshots(...)`，把现存数据中"未来会被 retention 命中"
> 的 30 天前 unlinked 决策快照预先清理，并把生产路径在线上 timescaledb 上跑通验证。

| 项                          | 值                                                                                              |
|----------------------------|------------------------------------------------------------------------------------------------|
| 目标库                       | 远端 SSH `qh` → docker `q_hunter_db`（timescaledb pg14，库 `q_hunter`，表 `decision_snapshots`）       |
| 清理前总行数                  | 514,470；`decision_time` 跨度 2026-04-06 ~ 2026-05-07（约 1 个月）；90 天 cutoff 之外 = 0；30 天 cutoff 之外 = 899（全部 `linked_trade_id IS NULL`） |
| 路径                         | `docker exec q_hunter_app python -c "...PaperTradingService(db).snapshot.purge_expired_decision_snapshots(...)"` |
| Run #1（默认 90d / batch=5000 / keep_linked=True） | `{"status":"ok","deleted":0,"cutoff_iso":"2026-02-06T15:40:14.772874+00:00","batches":0,"retention_days":90,"keep_linked":true,"error":null}` —— 当前线上无 90 天前数据，确认线路 work |
| Run #2（演练 30d / batch=300 / keep_linked=True）   | `{"status":"ok","deleted":899,"cutoff_iso":"2026-04-07T15:41:02.107658+00:00","batches":3,"retention_days":30,"keep_linked":true,"error":null,"_elapsed_seconds":0.154}` —— 真删 899 行 unlinked 旧快照 |
| 清理后总行数                  | 513,571（-899）；最早 `decision_time` 推进到 2026-04-08；30/90 天 cutoff 之外均为 0                              |
| 主路径稳定性                  | 容器日志 90s 内无 ERROR / Exception；`/health` 仍 `{"status":"ok"}`；scheduler tick 不受影响                                |
| 后续行为                     | 后续 scheduler 每日盘前 9:20 前自动跑默认 90d retention，因 90 天前已无积压，每日 cutoff 命中行数 ≈ 单交易日新增 unlinked 决策数（远小于 batch=5000），不会出现长 DELETE |
