# Code Review Report — Sprint 7-12 实施验收

> **审查日期**: 2026-03-29  
> **审查角色**: Code Reviewer  
> **参考文档**: [implementation_plan.md](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/docs/implementation_plan.md) + [task.md](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/docs/task.md)  
> **策略总数**: 确认为 **13 个**（含 `volume_surge_follow_income`）  
> **非 daily_kline 回测**: 采用**方案 B**（桥接层）

---

## 审查结论总览

| 严重度 | 数量 | 说明 |
|--------|------|------|
| 🔴 Critical | 6 | 逻辑错误或与需求严重不匹配，影响核心业务 |
| 🟡 Moderate | 6 | 需求覆盖不完整或实现偏离，但不阻断主流程 |
| 🟢 Minor | 4 | 代码质量、可维护性或防御性编程问题 |
| ✅ Confirmed | 1 | 用户确认的设计决策（13 策略） |

---

## 🔴 Critical Findings

### CR-01：`_build_v2_compiler_payload()` 硬编码覆盖了策略特定的 `exit_rules` / `risk_control` / `position_sizing`

**影响 Sprint**: S7-B1 ~ S7-B6  
**文件**: [strategy_seed_service.py:833-875](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py#L833-L875)

**问题描述**:  
`_build_v2_compiler_payload()` 是一个工厂函数，**硬编码**了 `exit_rules`, `position_sizing`, `risk_control` 三个字段，且用 `payload.update()` 无条件覆盖。这意味着：

- **所有策略的 `exit_rules.mode` 都是 `"fixed"`**，task 中明确要求 Income 类策略使用 `mode=dynamic` + `trailing_stop_pct`/`take_profit_pct`/`stop_loss_pct`
- **所有策略的 `risk_control` 都是相同的默认值** `{max_daily_trades: 5, max_concurrent_positions: 3, cooldown_bars: 2}`，task 中 Avoid 策略设计为 `max_concurrent_positions: 0`

```python
# 当前代码 — 所有策略被统一为 fixed mode、zero stops
payload.update({
    "exit_rules": {
        "mode": "fixed",                    # ← Income 策略应为 "dynamic"
        "trailing_stop_pct": 0.0,           # ← breakout_follow 应为 0.05 
        "take_profit_pct": 0.0,             # ← breakout_follow 应为 0.08
        "stop_loss_pct": 0.0,               # ← breakout_follow 应为 0.03
    },
    "risk_control": {
        "max_daily_trades": 5,
        "max_concurrent_positions": 3,      # ← hf_cancel_avoid 应为 0
        "cooldown_bars": 2,
    },
})
```

**需求对照**（task.md S7-B3 ~ S7-B6）:

| 策略 | 期望 exit mode | 期望 trailing_stop | 期望 take_profit | 期望 stop_loss |
|------|---------------|-------------------|-----------------|---------------|
| ofi_rebound_income | dynamic | 0.04 | 0.06 | 0.02 |
| vpin_momentum_income | dynamic | — | 0.08 | 0.03 |
| breakout_follow_income | dynamic | 0.05 | 0.08 | 0.03 |
| reversal_rebound_income | dynamic | — | 0.06 | 0.04 |

实际代码中全部为 `mode=fixed, trailing_stop_pct=0, take_profit_pct=0, stop_loss_pct=0`。

---

### CR-02：Avoid 策略 `position_sizing` 未实际阻断交易

**影响 Sprint**: S7-B1, S7-B2, S7-V5  
**文件**: [strategy_seed_service.py:833-862](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py#L833-L862) + [strategy_formula_engine.py:328-345](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_formula_engine.py#L328-L345)

**问题**: `FormulaEngine.compute_position_size()` 在 `target_pct=0` 时正确返回 0，但 `_replay_with_formula_engine()` 的 quantity 计算完全绕过了 `compute_position_size()`，直接用 `INITIAL_CASH * TARGET_POSITION_PCT`。Avoid 策略仍会产生交易。

---

### CR-03：非 `daily_kline` 策略回测缺少桥接层 → 采用方案 B

**影响 Sprint**: S10, S12  
**文件**: [strategy_backtest_service.py:145-146](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_backtest_service.py#L145-L146) + [historical_eval.py:13](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/schemas/historical_eval.py#L13)

**问题**:  
当前 `HistoricalEventType = Literal["daily_kline"]` 硬编码仅支持日K事件类型。4 个策略（northbound_track, announcement_event, dragon_tiger, index_rebalance）无法回测。

**需要实现的桥接层**:
1. 扩展 `HistoricalEventType` 为联合类型，支持 `northbound_flow | announcement_event | dragon_tiger`
2. 新增 `DetectedEvent → HistoricalEventCandidate` 转换函数
3. 扩展 `historical_strategy_adapter.build_strategy_plan()` 支持非日K事件
4. `StrategyBacktestService.run()` 对非 daily_kline 策略调用事件源适配器生成候选

---

### CR-04：盘口微观策略（`hf_cancel_avoid`, `book_flicker_avoid`, `ofi_rebound_income`, `vpin_momentum_income`）绑定非 daily_kline 事件类型，在当前回测路径被拒绝

**影响 Sprint**: S7-V3, S7-V5

这 4 个策略的 event_type_code 分别是 `book_flicker`, `imbalance_spike`, `trade_intensity_spike`，全部被 `event_type_code != "daily_kline"` 拒绝。方案 B 桥接层不覆盖盘口微观类型（无 AkShare 数据源），需明确标记这些策略为"不支持历史回测"。

---

### CR-05：`_build_v2_compiler_payload()` 中 `exit_rules.max_holding_days` 由 `planned_holding_minutes` 派生，值不合理

**影响 Sprint**: S7-B3 ~ S7-B6  
**文件**: [strategy_seed_service.py:819-830](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py#L819-L830)

| 策略 | planned_holding_minutes | 计算得 max_holding_days | 需求要求 |
|------|------------------------|----------------------|---------|
| ofi_rebound_income | 60 | 1 | **5** |
| breakout_follow_income | 240 | 1 | **10** |
| reversal_rebound_income | 240 | 1 | **8** |

---

### CR-06：`northbound_track_income` / `announcement_event_income` / `dragon_tiger_track_income` / `index_rebalance_income` 缺少 `event_binding`

**影响 Sprint**: S10  
**文件**: [strategy_seed_service.py](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/strategy_seed_service.py)

当方案 B 桥接层实现后，这些策略需要 `event_binding` 来路由到正确的事件源适配器。当前缺失。

---

## ✅ Confirmed Decision

### CD-01：`volume_surge_follow_income` 确认保留为第 13 个策略

**用户决策**: 保留。相关文档需更新为 "13 个策略"。

---

## 🟡 Moderate Findings

### MR-01：Avoid 策略的 `exit_rules` 缺少专属配置

task 要求 Avoid 策略 `max_holding_days = 1`。当前巧合正确（`planned_holding_minutes=30` → `ceil(30/240) = 1`），但不是主动设计。

### MR-02：AkShare 公告接口逐日查询性能问题

[akshare_market_data_provider.py:442-481](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/akshare_market_data_provider.py#L442-L481) 30 天范围对应 30 次 HTTP 请求，可能触发限流。

### MR-03：`HistoricalEventType` / `HistoricalEventSubtype` 类型系统不支持非日K事件

[historical_eval.py:13-20](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/schemas/historical_eval.py#L13-L20) — `HistoricalEventType = Literal["daily_kline"]` 硬编码。方案 B 需要扩展此类型定义。

### MR-04：`historical_strategy_adapter.build_strategy_plan()` 仅处理日K subtypes

[historical_strategy_adapter.py:13-19](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/historical_strategy_adapter.py#L13-L19) — `_STRATEGY_TEMPLATE_BY_EVENT_SUBTYPE` 和 `_STRATEGY_NAME_BY_EVENT_SUBTYPE` 仅有 5 个日K子类型。方案 B 需扩展。

### MR-05：`NorthboundFlowSource.detect_events()` 中 `params.thresholds` 来源不明

[event_source_adapters.py:253-254](file:///Users/xxf/Documents/PythonWorkSpace/quan_omission_seeker/app/services/event_source_adapters.py#L253-L254) — 需要与策略 `compiler_payload.thresholds` 桥接。

### MR-06：`operational_guide.md` 内容偏薄

需确认是否覆盖 MyQuant 桥接、回测参数调优。

---

## 🟢 Minor Findings

### MN-01：`_build_v2_compiler_payload()` 中 `entry_rules.logic` 硬编码为 `"AND"`

### MN-02：`SocialSentimentSource` 仍为完全 Stub，但注册为可用

### MN-03：回测对比 API 差值计算未处理 None 值

### MN-04：`event_source_adapters.py` 文件头 docstring 仍写着 "Stub 实现"

---

## 逐 Sprint 匹配度评估

| Sprint | 编码任务 | 验证任务 | 匹配度 | 核心问题 |
|--------|---------|---------|--------|---------|
| **S7** | 8/8 ✅ | 0/5 ❌ | **30%** | CR-01, CR-02, CR-04, CR-05 |
| **S8** | 4/4 ✅ | 待验证 | **80%** | 字段命名基本匹配 |
| **S9** | 9/9 ✅ | 待验证 | **75%** | MR-02, MR-05 |
| **S10** | 8/8 ✅ | 部分 ✅ | **55%** | CR-03, CR-06: 桥接层缺失 |
| **S11** | 5/5 ✅ | 标记 ✅ | **85%** | 滑点/对比功能实现完整 |
| **S12** | 3/3 ✅ | 标记 ✅ | **65%** | 非 daily_kline 策略未覆盖 |
