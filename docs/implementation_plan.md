# 修复计划 v3.1 — Code Review 整改

> **版本**: v3.1（已更新）  
> **基于**: [Code Review Report](file:///Users/xxf/.gemini/antigravity/brain/bbc64ee3-c4ee-4446-91fd-aa24715cca84/code_review_report.md)  
> **日期**: 2026-03-29  
> **状态**: 待审批  
> **策略总数**: 13（含 `volume_surge_follow_income`）  
> **非 daily_kline 回测**: 方案 B（桥接层）

---

## 一、核心问题概述

当前代码的最大缺陷在于 `_build_v2_compiler_payload()` 工厂函数**硬编码覆盖**了策略特定的 `exit_rules`、`position_sizing`、`risk_control`，导致：

1. 所有 Income 策略的 `exit_rules.mode` 变为 `"fixed"`（应为 `"dynamic"`），止盈/止损/追踪止损全部为 0
2. 所有策略的 `max_holding_days` 由 `planned_holding_minutes / 240` 派生，值严重偏小
3. Avoid 策略的 `risk_control.max_concurrent_positions` 被覆盖为 3（应为 0）
4. Avoid 策略虽然 `position_sizing.target_pct = 0`，但 replay 中未使用 `compute_position_size()` 导致仍产生交易
5. 非 daily_kline 策略（northbound/announcement/dragon_tiger）完全无法进入回测链路

> [!WARNING]
> 这些问题意味着 Sprint 4 实现的动态出场引擎（trailing stop、take profit、stop loss）在当前版本中 **对所有策略完全无效**。Sprint 7 的核心价值未被兑现。

---

## 二、修复方案

### Fix-1：重构 `_build_v2_compiler_payload()` — P0

#### [MODIFY] [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py)

##### 1a. `_build_v2_compiler_payload()` 接收可选覆盖参数

```python
def _build_v2_compiler_payload(
    base_payload: dict,
    *,
    entry_conditions: list[dict],
    entry_logic: str = "AND",
    exit_rules: dict | None = None,          # NEW
    position_sizing: dict | None = None,     # NEW  
    risk_control: dict | None = None,        # NEW
    event_binding: dict | None = None,
) -> dict:
    payload = dict(base_payload)
    max_target_pct = float(payload.get("max_target_position_pct", 0.0) or 0.0)

    default_exit_rules = {
        "mode": "fixed",
        "max_holding_days": _minutes_to_holding_days(payload.get("planned_holding_minutes")),
        "trailing_stop_pct": 0.0,
        "take_profit_pct": 0.0,
        "stop_loss_pct": 0.0,
    }
    default_position_sizing = {
        "mode": "fixed_pct",
        "target_pct": max_target_pct,
        "max_pct": max_target_pct,
    }
    default_risk_control = {
        "max_daily_trades": 5,
        "max_concurrent_positions": 3,
        "cooldown_bars": 2,
    }

    payload.update({
        "formula_version": "v2",
        "entry_rules": {"conditions": entry_conditions, "logic": entry_logic},
        "exit_rules": exit_rules or default_exit_rules,
        "position_sizing": position_sizing or default_position_sizing,
        "risk_control": risk_control or default_risk_control,
    })

    if event_binding is not None:
        payload["event_binding"] = event_binding

    return payload
```

##### 1b. 修改每个蓝图调用

**Avoid 类（hf_cancel_avoid, book_flicker_avoid）**:
```python
exit_rules={"mode": "fixed", "max_holding_days": 1, "trailing_stop_pct": 0, "take_profit_pct": 0, "stop_loss_pct": 0},
position_sizing={"mode": "fixed_pct", "target_pct": 0.0, "max_pct": 0.0},
risk_control={"max_daily_trades": 10, "max_concurrent_positions": 0, "cooldown_bars": 5},
```

**Income 类参数表**:

| 策略 | mode | max_holding_days | trailing_stop | take_profit | stop_loss | target_pct | max_pct |
|------|------|-----------------|---------------|-------------|-----------|------------|---------|
| ofi_rebound_income | dynamic | 5 | 0.04 | 0.06 | 0.02 | 0.15 | 0.3 |
| vpin_momentum_income | dynamic | 5 | 0.0 | 0.08 | 0.03 | 0.15 | 0.3 |
| breakout_follow_income | dynamic | 10 | 0.05 | 0.08 | 0.03 | 0.1 | 0.15 |
| reversal_rebound_income | dynamic | 8 | 0.0 | 0.06 | 0.04 | 0.1 | 0.15 |
| volume_surge_follow_income | dynamic | 5 | 0.0 | 0.06 | 0.03 | 0.1 | 0.15 |
| panic_oversold_income | dynamic | 5 | 0.0 | 0.08 | 0.04 | 0.1 | 0.2 |
| stat_arb_lag_income | dynamic | 10 | 0.0 | 0.06 | 0.03 | 0.1 | 0.15 |
| northbound_track_income | dynamic | 10 | 0.0 | 0.08 | 0.04 | 0.1 | 0.2 |
| announcement_event_income | dynamic | 15 | 0.0 | 0.10 | 0.05 | 0.1 | 0.15 |
| dragon_tiger_track_income | dynamic | 8 | 0.0 | 0.08 | 0.04 | 0.1 | 0.2 |
| index_rebalance_income | dynamic | 20 | 0.0 | 0.10 | 0.05 | 0.08 | 0.15 |

---

### Fix-2：Avoid 策略在 replay 中阻断交易 — P0

#### [MODIFY] [historical_replay_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_replay_service.py)

在 `replay_event()` L832 附近（v2 formula engine 入口），增加 `compute_position_size()` 校验：

```python
if formula_engine is not None and not formula_engine.legacy_mode:
    formula_quantity = formula_engine.compute_position_size(budget_cash, entry_bar)
    if formula_quantity <= 0:
        return _build_skipped_risk_control_result(
            event=event, strategy_plan=strategy_plan, context=base_context,
        )
    quantity = min(quantity, formula_quantity)
    return _replay_with_formula_engine(...)
```

---

### Fix-3：非 daily_kline 策略回测桥接层 — P0（方案 B）

> [!IMPORTANT]
> 这是本次最大的新增工作量。需要扩展 4 个文件 + 新增 1 个文件。

#### 3a. 扩展类型系统

##### [MODIFY] [historical_eval.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/schemas/historical_eval.py)

```python
# Line 13: 扩展 HistoricalEventType
HistoricalEventType = Literal[
    "daily_kline",
    "northbound_flow",
    "announcement_event", 
    "dragon_tiger",
]

# Line 14-20: 扩展 HistoricalEventSubtype
HistoricalEventSubtype = Literal[
    # daily_kline subtypes
    "breakout", "reversal", "volume_surge", "panic_oversold", "stat_arb_lag",
    # northbound_flow subtypes
    "northbound_surge", "northbound_reversal",
    # announcement_event subtypes
    "announcement_positive", "index_rebalance",
    # dragon_tiger subtypes
    "institution_net_buy",
]
```

##### [MODIFY] [backtest.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/schemas/backtest.py)

`BacktestTradeRecord.event_type` 已经引用了 `HistoricalEventType`，扩展后自动兼容。

#### 3b. 新增桥接转换函数

##### [NEW] [event_backtest_bridge.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_backtest_bridge.py)

核心职责：将 `DetectedEvent` → `HistoricalEventCandidate`

```python
"""桥接层：将事件源适配器输出转换为回测管道可消费的 HistoricalEventCandidate"""

from app.services.event_source_protocol import DetectedEvent
from app.services.historical_event_detector import HistoricalEventCandidate
from app.schemas.events import TopFeature


def convert_detected_event_to_candidate(
    event: DetectedEvent,
    daily_bars_map: dict[str, "HistoricalBar"] | None = None,
) -> HistoricalEventCandidate:
    """将 DetectedEvent 转换为 HistoricalEventCandidate
    
    关键映射:
    - event.event_type_code → candidate.event_type (需为扩展后的 HistoricalEventType)
    - event.payload → candidate.signal_context
    - event.severity → candidate.severity
    - event.symbol → candidate.symbol
    """
    trade_date = event.detected_at.strftime("%Y-%m-%d")
    
    # 从 payload 中提取事件子类型
    event_subtype = event.payload.get("event_subtype", _infer_subtype(event))
    
    # 构建 signal_context，确保包含 entry_date 和 planned_exit_date
    signal_context = dict(event.payload)
    if "entry_date" not in signal_context:
        signal_context["entry_date"] = _next_trading_date(trade_date, daily_bars_map)
    if "planned_exit_date" not in signal_context:
        # 由 formula engine 的 max_holding_days 控制，这里留空
        pass
    
    # 构建 top_features
    top_features = _extract_top_features(event)
    
    return HistoricalEventCandidate(
        event_key=event.event_id,
        symbol=event.symbol,
        event_type=event.event_type_code,
        event_subtype=event_subtype,
        trade_date=trade_date,
        severity=event.severity,
        top_features=top_features,
        signal_context=signal_context,
    )


def _infer_subtype(event: DetectedEvent) -> str:
    """根据 event_type_code 推断默认子类型"""
    _DEFAULT_SUBTYPES = {
        "northbound_flow": "northbound_surge",
        "announcement_event": "announcement_positive",
        "dragon_tiger": "institution_net_buy",
    }
    return _DEFAULT_SUBTYPES.get(event.event_type_code, event.event_type_code)


def _extract_top_features(event: DetectedEvent) -> list[TopFeature]:
    """从 DetectedEvent.payload 中提取 top features"""
    features = []
    feature_keys = event.payload.get("feature_keys", [])
    for key in feature_keys:
        value = event.payload.get(key)
        if value is not None:
            features.append(TopFeature(name=key, value=float(value), contribution=0.0))
    return features


def _next_trading_date(
    trade_date: str,
    daily_bars_map: dict | None,
) -> str | None:
    """获取下一个交易日作为 entry_date"""
    if daily_bars_map is None:
        return trade_date  # 无 bar 数据时以事件日期作为 entry
    sorted_dates = sorted(daily_bars_map.keys())
    for d in sorted_dates:
        if d > trade_date:
            return d
    return None
```

#### 3c. 扩展策略适配器

##### [MODIFY] [historical_strategy_adapter.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_strategy_adapter.py)

```python
# 扩展映射表
_STRATEGY_TEMPLATE_BY_EVENT_SUBTYPE = {
    # daily_kline
    "breakout": "breakout_follow",
    "reversal": "reversal_rebound",
    "volume_surge": "abnormal_activity_follow",
    "panic_oversold": "panic_reversal",
    "stat_arb_lag": "zscore_reversion",
    # northbound_flow (NEW)
    "northbound_surge": "northbound_follow",
    "northbound_reversal": "northbound_reversal",
    # announcement_event (NEW)
    "announcement_positive": "announcement_follow",
    "index_rebalance": "index_rebalance_follow",
    # dragon_tiger (NEW)
    "institution_net_buy": "institutional_follow",
}

_STRATEGY_NAME_BY_EVENT_SUBTYPE = {
    # ... existing ...
    "northbound_surge": "northbound_surge_v1",
    "northbound_reversal": "northbound_reversal_v1",
    "announcement_positive": "announcement_positive_v1",
    "index_rebalance": "index_rebalance_v1",
    "institution_net_buy": "institution_net_buy_v1",
}
```

在 `build_strategy_plan()` 中添加新事件子类型的 rationale 生成逻辑。

#### 3d. 扩展回测服务

##### [MODIFY] [strategy_backtest_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_backtest_service.py)

核心变更：移除 `event_type_code != "daily_kline"` 硬编码拒绝，替换为分支路由。

```python
_BACKTESTABLE_EVENT_TYPES = {"daily_kline", "northbound_flow", "announcement_event", "dragon_tiger"}
_NON_BACKTESTABLE_TYPES = {"book_flicker", "imbalance_spike", "trade_intensity_spike"}

# 在 run() 方法中:
if spec.event_type_code in _NON_BACKTESTABLE_TYPES:
    raise ValueError(
        f"策略 {payload.strategy_key} (event_type={spec.event_type_code}) "
        f"为盘口微观策略，不支持日频历史回测。"
    )

if spec.event_type_code not in _BACKTESTABLE_EVENT_TYPES:
    raise ValueError(
        f"策略 {payload.strategy_key} (event_type={spec.event_type_code}) "
        f"暂不支持历史回测。当前支持: {', '.join(sorted(_BACKTESTABLE_EVENT_TYPES))}"
    )

# 分支路由
if spec.event_type_code == "daily_kline":
    candidates = _detect_daily_kline_candidates(scope, bars_by_symbol)
else:
    candidates = _detect_event_source_candidates(
        spec=spec,
        start_date=payload.start_date,
        end_date=payload.end_date,
        symbols=payload.symbols,
        compiler_payload=compiler_payload,
        bars_by_symbol=bars_by_symbol,
    )
```

新增 `_detect_event_source_candidates()` 辅助函数：

```python
def _detect_event_source_candidates(
    spec, start_date, end_date, symbols, compiler_payload, bars_by_symbol,
) -> list[HistoricalEventCandidate]:
    """通过事件源适配器生成候选事件"""
    from app.services.event_source_adapters import get_event_source_by_type
    from app.services.event_backtest_bridge import convert_detected_event_to_candidate
    
    source = get_event_source_by_type(spec.event_type_code)
    if source is None:
        raise ValueError(f"未找到 event_type={spec.event_type_code} 的事件源适配器")
    
    all_candidates = []
    target_symbols = symbols or _get_default_symbols()
    
    for symbol in target_symbols:
        params = DetectionParams(
            symbol=symbol,
            start_date=parse_date(start_date),
            end_date=parse_date(end_date),
            strategy_code=spec.code,
            thresholds=_extract_thresholds(compiler_payload),
        )
        detected_events = source.detect_events(params)
        symbol_bar_map = {b.trade_date: b for b in bars_by_symbol.get(symbol, [])}
        
        for de in detected_events:
            candidate = convert_detected_event_to_candidate(de, symbol_bar_map)
            all_candidates.append(candidate)
    
    return all_candidates
```

#### 3e. 事件源适配器增加查找函数

##### [MODIFY] [event_source_adapters.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_source_adapters.py)

```python
def get_event_source_by_type(event_type_code: str) -> EventSource | None:
    """根据 event_type_code 获取对应的事件源实例"""
    _REGISTRY = {
        "northbound_flow": NorthboundFlowSource,
        "announcement_event": AnnouncementSource,
        "dragon_tiger": DragonTigerSource,
    }
    cls = _REGISTRY.get(event_type_code)
    return cls() if cls is not None else None
```

#### 3f. 策略蓝图补充 event_binding

##### [MODIFY] [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py)

```python
# northbound_track_income
event_binding={"event_type": "northbound_flow", "event_subtype": "northbound_surge"},

# announcement_event_income
event_binding={"event_type": "announcement_event", "event_subtype": "announcement_positive"},

# dragon_tiger_track_income
event_binding={"event_type": "dragon_tiger", "event_subtype": "institution_net_buy"},

# index_rebalance_income
event_binding={"event_type": "announcement_event", "event_subtype": "index_rebalance"},
```

---

### Fix-4：修复 `breakout_follow_income` 的 entry_conditions 字段歧义 — P2

task S7-B5 原始描述 `change_pct >= 3.0`（百分比），代码实际使用 `breakout_pct >= 0.03`（比率）。与检测器 feature_context 的 `breakout_pct`（比率）一致。**更新 task 描述以匹配代码**。

---

### Fix-5：公告 API rate limiter — P2

#### [MODIFY] [akshare_market_data_provider.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/akshare_market_data_provider.py)

```python
import time

while current <= ed:
    time.sleep(0.3)  # 300ms 间隔防止限流
    ...
```

---

### Fix-6：文档更新 — P3

- `event_source_adapters.py` 文件头 docstring 移除 "Stub" 描述
- 所有文档中 "12 个策略" 更新为 "13 个策略"
- `operational_guide.md` 补全 MyQuant 桥接 + 回测参数调优

---

## 三、文件变更矩阵

| 文件 | Fix-1 | Fix-2 | Fix-3 | Fix-4 | Fix-5 | Fix-6 |
|------|-------|-------|-------|-------|-------|-------|
| `app/services/strategy_seed_service.py` | ✏️ | | ✏️ | ✏️ | | |
| `app/services/historical_replay_service.py` | | ✏️ | | | | |
| `app/services/strategy_backtest_service.py` | | | ✏️ | | | |
| `app/schemas/historical_eval.py` | | | ✏️ | | | |
| `app/services/historical_strategy_adapter.py` | | | ✏️ | | | |
| `app/services/event_source_adapters.py` | | | ✏️ | | | ✏️ |
| **[NEW]** `app/services/event_backtest_bridge.py` | | | ✏️ | | | |
| `app/services/akshare_market_data_provider.py` | | | | | ✏️ | |
| `docs/operational_guide.md` | | | | | | ✏️ |
| `docs/task.md` | | | | | | ✏️ |

---

## 四、验证计划

### 自动化验证

| # | 验证项 | 方法 | 预期 |
|---|--------|------|------|
| V1 | Avoid 策略 `compiler_payload.exit_rules.mode` == `"fixed"` | DB 查询 | ✅ |
| V2 | Income 策略 `compiler_payload.exit_rules.mode` == `"dynamic"` | DB 查询 | ✅ |
| V3 | `breakout_follow_income` 的 `max_holding_days` == 10 | DB 查询 | ✅ |
| V4 | `hf_cancel_avoid` 的 `risk_control.max_concurrent_positions` == 0 | DB 查询 | ✅ |
| V5 | 回测 `breakout_follow_income` → 有 take_profit/stop_loss 类型出场 | API | trades 包含对应类型 |
| V6 | 非 daily_kline 策略回测 `northbound_track_income` → 正常返回结果 | API | 200 + trades |
| V7 | 盘口微观策略回测 → 返回清晰错误 | API | 400 + 明确提示 |
| V8 | Avoid 策略回测（如其 event_type 被支持）→ 0 交易 | API | completed_trades == 0 |
| V9 | 系统启动 → 自动种子化 13 个策略 | DB 查询 | count == 13 |

### 手动验证

- 前端回测表单中 northbound/announcement/dragon_tiger 策略可选并执行
- 回测对比 UI 对跨事件类型策略的对比结果正确显示

---

## 五、风险提示

> [!CAUTION]
> Fix-3（桥接层）是本次最大的新增工作量。Non-daily_kline 事件源的候选生成依赖 AkShare **实时网络请求**（尤其是公告 API 需要逐日查询）。在大范围回测场景中，网络延迟和限流可能显著影响回测耗时。建议：
> 1. 首次实现时限制 non-daily_kline 回测的时间窗口（如最长 90 天）
> 2. 增加 AkShare 请求缓存层

> [!WARNING]
> 盘口微观策略（`book_flicker`, `imbalance_spike`, `trade_intensity_spike`）无历史数据源，方案 B 不覆盖。这 4 个策略（#1 hf_cancel_avoid, #2 book_flicker_avoid, #3 ofi_rebound_income, #4 vpin_momentum_income）将明确标记为"不支持历史回测"。
