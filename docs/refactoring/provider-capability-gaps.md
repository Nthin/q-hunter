# Provider 能力遗留说明

更新时间：2026-04-02

## 本轮已处理

- 日线 `turnover_rate` 统一回到**比例值**契约：`0.02 == 2%`
- `get_stock_list()` provider 失败不再被吞成空候选池
- 回测与模拟盘统一只加载 `StrategyStatus.ENABLED` 的正式策略
- 以下未闭环策略已统一降为 `experimental`
  - `tail_execution_continuation`
  - `index_rebalance`
  - `announcement_event`
  - `northbound_flow`
  - `dragon_tiger`
  - `high_distribution_divergence`
  - `regulatory_risk_suppression`
- `data_dependencies` 改按“策略实现可能访问到的原始数据”维护；凡实现会读取 `dev_vwap` 等分钟线派生因子，即使缺失时可降级运行，也显式标注 `minute_bars`

## 仍待后续补充的能力

### 1. 事件链路

涉及策略：
- `index_rebalance`
- `announcement_event`
- `regulatory_risk_suppression`

待补内容：
- 运行时事件 provider 接入
- `event_scores` 真实评分链路接入
- 回测与模拟盘统一事件装载时机

### 2. 北向资金链路

涉及策略：
- `index_rebalance`
- `northbound_flow`

当前问题：
- provider 返回的是市场级历史原始表
- 因子 `northbound_flow` 按标的级净流入数值消费

待补内容：
- 明确市场级/标的级契约
- 统一 provider 输出字段与因子消费字段
- 补齐回测/模拟盘中的 `northbound` 装载

### 3. 龙虎榜链路

涉及策略：
- `dragon_tiger`

当前问题：
- provider 返回原始 DataFrame
- 因子 `dragon_tiger_strength` 主要按 `list/dict/number` 结构消费

待补内容：
- 统一 provider 输出形态
- 明确按标的过滤还是按市场事件聚合
- 补齐回测/模拟盘中的 `dragon_tiger` 装载

### 4. 分钟线链路

涉及策略：
- `tail_execution_continuation`
- `hidden_accumulation`
- `high_distribution_divergence`
- `machine_oscillation_harvest`

当前问题：
- 上述策略都会读取分钟线或分钟线派生因子
- 其中 `tail_execution_continuation`、`high_distribution_divergence` 对分钟线链路形成硬阻塞
- `hidden_accumulation`、`machine_oscillation_harvest` 可在分钟线缺失时降级运行，但 metadata 仍需显式声明 `minute_bars`
- 当前回测与模拟盘运行时 `minute_bars` 仍固定未装载

待补内容：
- 明确分钟线只支持实时还是补齐历史查询方案
- 为回测/模拟盘统一分钟线装载时机
- 补齐分钟线失败时的降级与可观测性策略
