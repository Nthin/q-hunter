# 策略创建最佳实践（v2 payload 模板）

## 1. 适用范围

本文针对当前仓库的 v2 `compiler_payload` 结构，重点说明：

- builtin 策略如何组织
- 自建策略最少需要哪些字段
- 历史回测 / 历史评估要注意哪些绑定约束

## 2. v2 payload 最小结构

当前 `StrategySeedService` 通过 `_build_v2_compiler_payload()` 统一生成以下结构：

```json
{
  "formula_version": "v2",
  "action_map": {"ALLOW": "submit_order"},
  "entry_delay_minutes": 0,
  "planned_holding_minutes": 240,
  "base_edge_bps": 10.0,
  "max_target_position_pct": 0.15,
  "factors": ["RSI"],
  "thresholds": {"rsi": 30.0},
  "entry_rules": {
    "conditions": [
      {"field": "rsi", "op": "<=", "value": 30.0}
    ],
    "logic": "AND"
  },
  "exit_rules": {
    "mode": "fixed",
    "max_holding_days": 1,
    "trailing_stop_pct": 0.0,
    "take_profit_pct": 0.0,
    "stop_loss_pct": 0.0
  },
  "position_sizing": {
    "mode": "fixed_pct",
    "target_pct": 0.15,
    "max_pct": 0.15
  },
  "risk_control": {
    "max_daily_trades": 5,
    "max_concurrent_positions": 3,
    "cooldown_bars": 2
  }
}
```

## 3. 字段说明

### 3.1 顶层兼容字段

当前 live plan 编译仍会读取这些兼容字段：

- `action_map`
- `entry_delay_minutes`
- `planned_holding_minutes`
- `base_edge_bps`
- `max_target_position_pct`
- `factors`
- `thresholds`

因此：

- 不要只写 `entry_rules/exit_rules` 而忽略旧字段
- 当前系统仍是“v2 新结构 + 旧字段兼容共存”

### 3.2 `entry_rules`

结构：

- `conditions`: 条件数组
- `logic`: `AND` / `OR`

当前 `FormulaEngine.evaluate_entry()` 支持：

- `>=`
- `>`
- `<=`
- `<`
- `==`
- `between`

### 3.3 `exit_rules`

当前支持字段：

- `mode`
- `max_holding_days`
- `trailing_stop_pct`
- `take_profit_pct`
- `stop_loss_pct`

注意：

- 当前仓库内置策略大多仍采用固定持有模板
- 历史回放已支持 formula exit，但你仍需保证所选模式与数据面一致

### 3.4 `position_sizing`

当前解析字段：

- `mode`
- `target_pct`
- `max_pct`

### 3.5 `risk_control`

当前 `FormulaEngine.evaluate_entry()` 已支持：

- `max_daily_trades`
- `max_concurrent_positions`
- `cooldown_bars`

历史回测链路会把这三个上下文传入公式入场判定。

## 4. daily_kline 策略的强约束

如果策略的 `event_type_code == "daily_kline"`，当前通用历史回测服务要求：

```json
"event_binding": {
  "event_type": "daily_kline",
  "event_subtype": "breakout"
}
```

当前支持的 subtype：

- `breakout`
- `reversal`
- `volume_surge`
- `panic_oversold`
- `stat_arb_lag`

### 非法写法

- 缺少 `event_binding`
- `event_binding.event_subtype` 缺失
- `event_binding.event_subtype` 不在上述集合内

这些情况在当前 backtest / historical_eval 链路会直接 fail-fast。

## 5. 字段命名最佳实践

### 5.1 entry_rules 字段名必须和 detector / context 对齐

`FormulaEngine` 会先从 `context` 取值，再从 `bar` 取值。

因此如果你希望历史回测真正命中：

- `entry_rules.conditions[].field`
- `thresholds`
- detector 产出的 `top_features_context`

必须使用同一套字段名。

例如：

- `breakout` 使用：`breakout_pct`、`volume_ratio`、`change_pct`
- `reversal` 使用：`drawdown_pct`、`reversal_body_pct`、`volume_ratio`
- `panic_oversold` 使用：`rsi`
- `stat_arb_lag` 使用：`zscore` / `abs_zscore`

### 5.2 不要只写“文案字段”而没有数据来源

例如：

- 如果 payload 写 `sent_score`，但 detector / context 从未提供该字段，那么公式入场会拿不到值
- 如果 payload 写 `instit_score`，但历史事件只产出 `max_net_buy_amount`，同样无法直接命中

## 6. 推荐模板

### 6.1 日K subtype 策略

适合：`breakout` / `reversal` / `volume_surge` / `panic_oversold` / `stat_arb_lag`

推荐：

- `event_type_code="daily_kline"`
- 显式 `event_binding`
- `strategy_family` 和 `strategy_template` 清晰区分
- `entry_rules` 字段名严格对齐 detector 输出

### 6.2 事件驱动策略

适合：

- `northbound_flow`
- `announcement_event`
- `dragon_tiger`

注意：

- 这些策略当前可以种子化，但**不走通用 `daily_kline` 历史回测服务**
- 如果要做回测，需要专门的数据与回放语义支持

## 7. 当前已知限制

### 7.1 通用 backtest 目前仅支持 `daily_kline`

即使策略已 builtin 化，只要 `event_type_code` 不是 `daily_kline`，当前通用历史回测服务会前置拒绝。

### 7.2 启动时会自动 seed builtin 策略

服务启动时会自动调用 builtin seed，因此：

- 新 builtin 的 code / event_type / payload 必须是幂等可重复写入的
- 避免依赖一次性人工初始化

### 7.3 旧字段仍不能随意删除

当前 live/runtime 路径尚未完全只靠 v2 新结构工作，因此不要删除：

- `action_map`
- `planned_holding_minutes`
- `max_target_position_pct`
- `thresholds`

## 8. 推荐创建流程

1. 先确定 `event_type_code`
2. 若是 `daily_kline`，先确定 `event_subtype`
3. 确认 detector / context 是否真的能提供 entry_rules 需要的字段
4. 生成 v2 payload，同时保留兼容字段
5. 再决定是否接入 historical_eval / backtest / runtime
