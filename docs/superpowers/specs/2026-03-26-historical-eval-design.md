# 历史行情驱动的策略回放评估设计

- 日期：2026-03-26
- 状态：设计定稿候选（待 spec review 与用户复核）
- 范围：基于 `astock_qua` 的 `daily_kline` 接入历史行情评估支路，为当前仓库增加历史事件识别、真实 OHLC 回放评估与独立查询接口

## 1. 背景与目标

### 1.1 背景

当前仓库 `quan_omission_seeker` 已具备一条完整但明显偏向实时 / 微观结构语义的链路：

```text
CSV / 目录输入
  -> data_ingest.NormalizedTick / NormalizedWindow
  -> feature_pipeline.generate_event_candidates()
  -> pipeline_runner._insert_event_instances()
  -> PaperTradingService.rebuild_from_events()
  -> events / paper-trading / dashboard API
```

这条链路依赖的输入字段是：

- `ts`
- `symbol`
- `bid_px_1`
- `bid_vol_1`
- `ask_px_1`
- `ask_vol_1`
- `last_px`
- `last_vol`

对应特征也是明确的盘口 / tick 语义：

- `spread_jump`
- `book_imbalance`
- `trade_intensity`

与此同时，外部仓库 `astock_qua` 已长期维护历史 A 股日线数据，并通过 Postgres / Supabase pooler 对外提供表 `daily_kline`，核心字段包括：

- `code`
- `name`
- `trade_date`
- `open`
- `close`
- `high`
- `low`
- `volume`
- `amount`
- `amplitude`
- `change_pct`
- `change_amt`
- `turnover_rate`
- `market_cap`
- `board`

该表按 `(code, trade_date)` 做 upsert，可被稳定复用为历史行情事实来源。

### 1.2 本次目标

- 在现有“实时事件 / 纸面交易 / dashboard”能力之外，新增一条**历史行情评估支路**。
- 直接消费 `daily_kline`，不伪造盘口字段。
- 识别少量日线级历史事件。
- 基于真实 OHLC 做策略回放效果评估。
- 对外提供独立 API，尽量复用现有返回结构习惯，降低前端接入成本。

### 1.3 非目标

- 不把 `daily_kline` 强行映射为 `NormalizedTick` / `NormalizedWindow`。
- 不改现有 `feature_pipeline`、`signal_service`、`strategy_service`、`paper_trading_service` 的实时主链语义。
- 不改现有数据库表结构。
- 不把历史评估结果写入现有 `EventInstance`、`PaperTrade`、`PaperTradeReplayPoint`、`PaperPortfolioSnapshot`。
- 不在首期实现中加入复杂持久化、调度或多数据源切换。

## 2. 关键事实与设计约束

### 2.1 当前实时链路是微观结构链路，不是通用历史评估链路

现有事件识别与回放流程从输入到输出都绑定了微观事件语义：

- `data_ingest.py` 只接受 tick / L1 风格字段。
- `feature_pipeline.py` 计算的特征完全依赖 bid / ask / trade volume。
- `signal_service.py` 与 `strategy_service.py` 的评分、策略模板映射依赖 `book_flicker / imbalance_spike / trade_intensity_spike` 等事件类型。
- `paper_trading_service.py` 现有 replay 路径是围绕运行时事件生成的纸面回放，不等于基于历史行情的真实回测。

因此，`daily_kline` 不能直接接进现有主链，否则会形成“能跑但语义失真”的错误实现。

### 2.2 历史数据源事实明确，优先复用而非复制

`astock_qua` 中与历史行情最相关的事实路径为：

- `download_data.py`：日线下载主流程
- `scheduler.py`：定时拉取入口
- `db.py`：数据库连接与 upsert 封装
- `init_pg.sql`：`daily_kline` 表结构定义
- `hybrid_finshare.py`：历史补数路径

本设计直接把 `daily_kline` 视为历史行情事实表，不在当前仓库重复做下载与落库。

### 2.3 约束

- 修改范围必须最小。
- 不先动 DB schema。
- 不为了复用现有链路而伪造明显失真的行情语义。
- 历史评估必须和实时链路隔离，避免污染 runtime 数据。

## 3. 总体决策

本次设计采用方案：**新增独立历史评估支路，复用展示形状，不复用实时事件生成主链。**

```text
astock_qua.daily_kline
  -> historical_market_data_service
  -> historical_event_detector
  -> historical_strategy_adapter
  -> historical_replay_service
  -> historical_eval_view_service
  -> /api/historical-eval/*
```

核心原则如下：

1. **数据源独立**：历史评估只读取 `daily_kline`。
2. **事件语义独立**：历史事件使用 bar / day 级事件类型，不混入盘口事件名。
3. **回放逻辑独立**：使用真实 OHLC 做回放，不调用 `rebuild_from_events()`。
4. **返回结构靠拢现有 schema**：字段命名与组织方式尽量贴近现有事件 / 回放 / summary 响应，但不为了兼容而牺牲稳定标识与语义清晰度。
5. **存储隔离**：首期不写现有 runtime 表。
6. **可重放优先**：事件身份、检测参数、数据观察截止日必须可追溯，保证 list / detail / decision 可在同一口径下重算。

## 4. 模块边界

### 4.1 `historical_market_data_service`

职责：

- 从 `daily_kline` 读取历史行情。
- 做 symbol / 日期范围 / board 等筛选。
- 将原始行标准化为 `HistoricalBar`。

symbol 规范化约束：

- `HistoricalBar.symbol` 必须是历史支路内部唯一 canonical 标识，首期固定为 **6 位数字字符串**。
- `daily_kline.code` 若已是 6 位数字字符串，则直接作为 `symbol`。
- 若查询参数中的 `symbols` 带有前缀 / 后缀（如 `sh600000`、`600000.SH`、`SZ000001`），`historical_market_data_service` 必须先做规范化：去首尾空白、转大写、去交易所前后缀、仅保留数字，并在数字长度不少于 6 位时取最后 6 位。
- 所有对外响应、`event_key`、排序、过滤与去重都必须基于这个 canonical `symbol`，不能混用带交易所前后缀的原始输入。

明确不做：

- 不做事件识别。
- 不做回放。
- 不做展示 DTO 拼装。

### 4.2 `historical_event_detector`

职责：

- 基于 `HistoricalBar` 序列做滚动窗口特征计算。
- 生成 `HistoricalEventCandidate`。
- 输出事件的 `severity`、`top_features` 与基础解释上下文。

明确不做：

- 不负责交易计划生成。
- 不负责收益与回撤计算。

### 4.3 `historical_strategy_adapter`

职责：

- 将历史事件映射为可回放的**独立** `HistoricalStrategyPlan`。
- `HistoricalStrategyPlan` 的字段语义参考现有 `app/schemas/strategy.py::StrategyPlan`，但不直接复用 runtime `StrategyPlan`。
- 首期 `HistoricalStrategyPlan` 固定字段如下：
  - `event_key`
  - `symbol`
  - `operation_profile`
  - `strategy_family`
  - `strategy_template`
  - `strategy_name`
  - `action`
  - `policy_hint`
  - `target_position_pct`
  - `entry_delay_minutes`
  - `planned_holding_minutes`
  - `planned_holding_trading_days`
  - `expected_edge_bps`
  - `confidence`
  - `rationale`

首期字段冻结约定：

- `event_key`：直接透传历史事件稳定标识。
- `operation_profile = "historical_swing"`。
- `strategy_family = "historical_bar_followup"`。
- `strategy_template` 按 `event_type` 固定映射：
  - `daily_breakout -> breakout_follow`
  - `daily_reversal -> reversal_rebound`
  - `daily_volume_surge -> abnormal_activity_follow`
- `strategy_name` 固定为 `{event_type}_v1`。
- `action = "buy"`。
- `target_position_pct = 1.0`。
- `entry_delay_minutes = 0`。
- `planned_holding_trading_days = 5`：作为历史 schema 新增字段，表达真实持有语义。
- `planned_holding_minutes = 7200`：仅作为兼容字段保留，固定表示 `5 * 24 * 60` 分钟，不再承载分钟级成交语义。
- `policy_hint = "historical_fixed_holding_v1"`。
- `expected_edge_bps = round(severity * 1000, 2)`。
- `confidence = round(min(max(severity, 0.05), 0.95), 4)`。
- `rationale` 固定由 `event_type + top_features` 按模板拼接，禁止自由文本发挥。

`rationale` 模板首期固定为：

- `daily_breakout`：`检测到突破事件：breakout_pct={breakout_pct}, volume_ratio={volume_ratio}, change_pct={change_pct}`
- `daily_reversal`：`检测到反转事件：drawdown_pct={drawdown_pct}, reversal_body_pct={reversal_body_pct}, volume_ratio={volume_ratio}`
- `daily_volume_surge`：`检测到异动事件：volume_ratio={volume_ratio}, amplitude={amplitude}, abs_change_pct={abs_change_pct}`

模板约束：

- 占位值直接取 `top_features` 中对应项的原始数值字符串表示。
- 占位值的字符串化规则首期固定为：先对原始数值做 `Decimal(str(value))` 归一化，再量化到最多 `6` 位小数（`ROUND_HALF_UP`），之后转成普通十进制字符串；禁止科学计数法；去掉末尾多余零与末尾小数点；若结果为 `-0` 则强制写为 `0`。
- 不追加 `%`、`bps`、千分位分隔符或其他展示性后缀；模板中的数值字符串必须与同一事件 `top_features.value` 经上述规则格式化后的结果一一对应。
- 文案、字段顺序、标点均固定，不允许追加自由解释。

边界说明：

- runtime `app/schemas/strategy.py::StrategyPlan` 保持不变。
- 历史支路只输出 `app/schemas/historical_eval.py::HistoricalStrategyPlan`，不再返回 runtime `StrategyPlan`。

明确不做：

- 不复用现有微观事件到策略模板的硬编码映射。
- 不直接操作数据库。

### 4.4 `historical_replay_service`

职责：

- 基于事件发生后的真实日线做回放。
- 计算入场、退出、收益、回撤、持有天数。
- 生成 replay 路径和简化版组合快照。
- 使用固定的 v1 经济参数与持有规则，保证回放结果可重算。

明确不做：

- 不写 `PaperTrade*` 或 `PaperPortfolioSnapshot` 表。
- 不做多事件并发资金池全量模拟。

### 4.5 `historical_eval_view_service`

职责：

- 聚合历史事件、历史回放与 summary。
- 适配为当前前端容易消费的返回形状。

明确不做：

- 不承担底层行情加载与特征计算。

## 5. 内部数据对象

### 5.1 `HistoricalBar`

建议字段：

- `symbol`
- `name`
- `trade_date`
- `open`
- `high`
- `low`
- `close`
- `volume`
- `amount`
- `amplitude`
- `change_pct`
- `change_amt`
- `turnover_rate`
- `market_cap`
- `board`

语义：单根历史日线事实对象。

`symbol` canonical 规则：

- `HistoricalBar.symbol` 固定等于 `daily_kline.code` 的规范化结果。
- 首期规范化结果必须是 6 位数字字符串，例如 `600000`、`000001`、`300750`。
- 若原始输入无法规范化为 6 位数字字符串，则该 symbol 视为非法查询参数，列表 / summary 接口返回 `422`。
- `event_key` 中的 `{symbol}`、API 过滤参数 `symbols`、summary 的 `covered_symbols` 去重口径，全部使用该 canonical `symbol`。

`board` 事实值规则：

- `HistoricalBar.board` 固定沿用 `daily_kline.board` 的原始事实值。
- 首期唯一合法值固定为：`0`、`1`、`2`。
- 语义固定为：`1 = 沪深主板`、`2 = 创业板`、`0 = 其他`。
- API 查询参数中的 `board` 若传入，则必须按该原始数值做等值过滤；非法值返回 `422`。

### 5.2 `HistoricalEventCandidate`

建议字段：

- `event_key`
- `symbol`
- `event_type`
- `trade_date`
- `start_ts`
- `end_ts`
- `as_of_date`
- `detector_version`
- `parameter_hash`
- `replay_version`
- `source_fingerprint`
- `severity`
- `top_features`
- `data_quality_status`
- `signal_context`

语义：历史事件识别结果；仅承载事件与解释信息，不承载回放结果。

稳定标识规则：

- `event_key` 必须是确定性字符串，而不是运行时自增 id。
- `event_key` 的**唯一合法 wire format**固定如下：

```text
hist::{symbol}::{event_type}::{trade_date}::{detector_version}::{parameter_hash}::{replay_version}::{as_of_date}::{source_fingerprint}
```

- 唯一合法解析规则固定为：

```text
^hist::(?P<symbol>[0-9]{6})::(?P<event_type>daily_breakout|daily_reversal|daily_volume_surge)::(?P<trade_date>\d{4}-\d{2}-\d{2})::(?P<detector_version>[a-z0-9_]+)::(?P<parameter_hash>[0-9a-f]{12})::(?P<replay_version>[a-z0-9_]+)::(?P<as_of_date>\d{4}-\d{2}-\d{2})::(?P<source_fingerprint>[0-9a-f]{16})$
```

- 不允许额外段、不允许更换分隔符、不允许大小写混用 hash、不允许兼容解析旧格式；不符合上述格式的 `event_key` 一律视为非法并返回 `422`。

- `parameter_hash` 由 detector v1 生效参数做 canonical JSON 后计算得到，例如 `sha1(...)[0:12]`。
- `replay_version` 首期固定为 `v1_fixed_holding_close_exit`。
- `as_of_date` 表示本次评估在什么历史事实边界上观察到该事件；同一事件在不同 `as_of_date` 下可形成不同 `event_key`。
- `{symbol}` 固定使用 `HistoricalBar.symbol` 的 canonical 6 位数字字符串，不允许使用 `sh600000`、`600000.SH` 等非 canonical 形式进入 `event_key`。
- 本文中“canonical JSON”采用**唯一序列化契约**，同时适用于 `parameter_hash` 与 `source_fingerprint`：
  1. JSON 编码前，必须先把输入整理成只包含本 spec 明确定义字段的普通对象 / 数组，不允许混入额外字段。
  2. 对象键顺序固定：
     - `parameter_hash` 输入对象使用 **lexicographic ascending** 键顺序。
     - `source_fingerprint` 的每一行对象必须严格使用以下字段顺序：`trade_date`、`open`、`high`、`low`、`close`、`volume`、`amount`、`amplitude`、`change_pct`、`change_amt`、`turnover_rate`、`market_cap`、`board`。
  3. 数组顺序固定：
     - `parameter_hash` 若含数组字段，按本 spec 声明顺序输出；首期 detector 参数对象本身不含数组。
     - `source_fingerprint` 输入行数组必须按 `trade_date` 升序输出。
  4. 标量值规范化规则固定：
     - 日期统一输出为 `YYYY-MM-DD` 字符串。
     - `symbol` 等标识字段统一输出为 canonical 字符串。
     - 所有数值字段在写入 JSON 前必须先规范化为**十进制字符串**：禁止科学计数法；整数不保留前导零（零值写 `0`）；小数去除末尾多余零与末尾小数点；空值写 `null`。
     - 布尔值使用 JSON `true/false`；首期这两类 hash 输入对象不包含布尔字段。
  5. 字符串序列化规则固定：
     - JSON 字符串统一使用双引号包裹。
     - 非 ASCII 字符必须直接以 UTF-8 字节写入 JSON 文本，**禁止**转成 `\uXXXX` 形式；等价要求是序列化时 `ensure_ascii = false`。
     - 仅允许对 `"`、`\\` 和控制字符做 JSON 标准转义；不额外转义 `/`。
  6. 最终 JSON 文本必须使用 UTF-8 编码、无额外空白、分隔符固定为 `,` 与 `:`。
  7. `sha1` 输出统一取**小写十六进制**；`parameter_hash` 取前 `12` 位，`source_fingerprint` 取前 `16` 位。
- `parameter_hash` 的输入对象固定只包含 `6.0 v1 参数冻结表` 中定义的 detector 参数键，不包含 query 参数、分页参数、数据库配置、cache TTL 等运行时非检测参数。
- `6.0 v1 参数冻结表`中的 `%` 记法仅用于人类阅读；`parameter_hash` 的输入对象必须使用**唯一代码语义值**，并固定为以下 canonical 对象（键顺序仍按 lexicographic ascending 序列化，值以下述字符串化十进制数值参与 hash）：

```json
{
  "breakout_lookback_days": "20",
  "breakout_min_change_pct": "3",
  "breakout_min_close_pct": "0.02",
  "breakout_min_volume_ratio": "1.8",
  "detector_version": "v1_daily_bar_core",
  "reversal_drawdown_lookback_days": "5",
  "reversal_min_amplitude_pct": "6",
  "reversal_min_change_pct": "2.5",
  "reversal_min_drawdown_pct": "0.08",
  "reversal_min_volume_ratio": "1.5",
  "volume_avg_lookback_days": "20",
  "volume_surge_min_abs_change_pct": "1.5",
  "volume_surge_min_amplitude_pct": "4",
  "volume_surge_min_volume_ratio": "2.5"
}
```

- 单位约定也一并冻结：
  - `breakout_min_close_pct`、`reversal_min_drawdown_pct` 使用 ratio 值（`0.02`、`0.08`），因为对应公式本身输出 ratio。
  - `change_pct`、`amplitude` 相关阈值使用与 `daily_kline` 字段一致的百分数数值（`3`、`2.5`、`6`、`4`），不再使用 `%` 字符串。
  - `volume_ratio` 与 lookback 参数使用普通十进制数值语义。
- `source_fingerprint` 由**该事件完整输入切片**的 canonical digest 生成，输入切片边界首期固定为闭区间：`[lookback_start_date, fingerprint_end_date]`，其中：
  - `lookback_start_date` = 同一 `symbol` 在 `trade_date` **之前**最多第 `20` 个交易日；若不足 `20` 个交易日，则取该 symbol 可获得的最早交易日。
  - `observed_last_date` = 同一 `symbol` 在 `trade_date <= d <= as_of_date` 范围内当前可见的最后一个交易日；若事件已生成，则该值至少等于 `trade_date`。
  - `entry_date` = `trade_date` 之后第 `1` 个当前可见交易日；若 `trade_date` 之后在 `as_of_date` 之内没有任何可见交易日，则 `entry_date` 视为不存在。
  - `planned_exit_date` = 自 `entry_date` 起第 `5` 个持有交易日；仅当 `entry_date` 存在且当前可见 future bars 足够覆盖完整 `5` 个持有交易日时才存在。
  - `fingerprint_end_date` = `planned_exit_date`（若存在），否则固定为 `observed_last_date`。
- 因此，若 future bars 足够，`source_fingerprint` 必须覆盖：`trade_date` 当日、`entry_date`、全部持有日，以及 `planned_exit_date` 当日；若 future bars 不足，则右边界必须固定钉在 `observed_last_date`，不得虚构不存在的 `exit_date`，也不得把右边界再截短到 `trade_date` 之前。
- 输入切片中的 `daily_kline` 行必须按 `trade_date` 升序包含区间内全部可得交易日，并仅对以下字段做 canonical JSON：`trade_date/open/high/low/close/volume/amount/amplitude/change_pct/change_amt/turnover_rate/market_cap/board`。
- 为保证 `event_key` 一致性，列表、详情、decision、summary 只要需要生成或校验 `source_fingerprint`，都必须使用上述**完全相同的闭区间边界定义**；不得把 `trade_date` 排除在外；若 `planned_exit_date` 存在则不得少取其当日，若不存在则必须以 `observed_last_date` 作为唯一右边界。
- `detail` / `decision` 不依赖服务端持久化事件表，而是基于 `event_key` 中的信息重新拉取同一口径数据并重算。
- 若重算出的 `source_fingerprint` 与 `event_key` 中携带值不一致，接口必须返回 `409 historical_source_drifted`，提示调用方重新 list；不能在同一 `event_key` 下静默返回漂移后的结果。

日线时间字段语义：

- `trade_date` 始终表示交易日日期本身。
- `start_ts` 固定映射为该 `trade_date` 的 `09:30:00 Asia/Shanghai`。
- `end_ts` 固定映射为该 `trade_date` 的 `15:00:00 Asia/Shanghai`。
- `replay_path.ts` 不表示真实逐笔时间，而是按 phase 映射到稳定日线时点：
  - `observe -> {trade_date} 15:00:00`
  - `entry -> {entry_date} 09:30:00`
  - `hold -> {holding_trade_date} 15:00:00`
  - `exit -> {exit_date} 15:00:00`
- 若 `trade_status = "insufficient_future_bars"` 且 `planned_exit_date` 不存在，则失败态 `exit` phase 的 `ts` 固定回落到 `{observed_last_date} 15:00:00`。
- 所有历史支路时间字符串统一使用 `yyyy-MM-dd HH:mm:ss`（Asia/Shanghai）输出。

### 5.3 `HistoricalReplayResult`

建议字段：

- `event_key`
- `symbol`
- `strategy_plan`
- `replay_version`
- `entry_date`
- `exit_date`
- `entry_price`
- `exit_price`
- `quantity`
- `holding_days`
- `trade_status`
- `gross_pnl`
- `net_pnl`
- `gross_return_bps`
- `net_return_bps`
- `max_drawdown_bps`
- `replay_path`
- `portfolio_snapshot`

语义：单个历史事件的完整回放评估结果。

补充约束：

- `replay_version` 首期固定为 `v1_fixed_holding_close_exit`。
- 回放结果默认以“单事件独立资金桶”计算，不模拟多事件共享资金池。
- `trade_status` 是历史回放内部唯一状态字段；若 API 输出层需要 `paper_trade_status`，则必须与 `trade_status` 一一镜像，不引入第二套独立状态机。
- `trade_status` / `paper_trade_status` 首期完整枚举固定为：
  - `completed`
  - `insufficient_future_bars`
  - `skipped_insufficient_cash`
  - `invalid_entry_bar`
  - `invalid_exit_bar`
  - `invalid_hold_bar`
- 仅 `completed` 代表有效回放样本；其余状态都表示“事件可识别，但该次回放不形成可计入 summary 的有效交易结果”。
- 当 `trade_status != "completed"` 时，`entry_price`、`exit_price`、`quantity`、`holding_days`、`gross_pnl`、`net_pnl`、`gross_return_bps`、`net_return_bps`、`max_drawdown_bps`、`portfolio_snapshot` 允许为空；实现不得伪造默认值充数。

## 6. 首期事件规则

首期只做 3 类日线事件，全部基于 `daily_kline` 原生字段，不伪造盘口信息。

### 6.0 v1 参数冻结表

首期 detector 参数**冻结为代码常量**，不做运行时配置，避免 list / detail / decision 因配置漂移失去可重放性。

| 参数 | v1 固定值 | 用途 |
| --- | --- | --- |
| `detector_version` | `v1_daily_bar_core` | 事件检测版本标识 |
| `breakout_lookback_days` | `20` | `daily_breakout` 前视窗口长度 |
| `volume_avg_lookback_days` | `20` | `volume_ratio` / `amount_ratio` 基线窗口 |
| `reversal_drawdown_lookback_days` | `5` | `daily_reversal` 前置回撤窗口 |
| `breakout_min_close_pct` | `2.0%` | 突破幅度下限 |
| `breakout_min_volume_ratio` | `1.8` | 放量确认阈值 |
| `breakout_min_change_pct` | `3.0%` | 当日涨幅下限 |
| `reversal_min_drawdown_pct` | `8.0%` | 前置回撤绝对值下限 |
| `reversal_min_change_pct` | `2.5%` | 反转当日涨幅下限 |
| `reversal_min_amplitude_pct` | `6.0%` | 反转振幅下限 |
| `reversal_min_volume_ratio` | `1.5` | 反转放量阈值 |
| `volume_surge_min_volume_ratio` | `2.5` | 成交量异动阈值 |
| `volume_surge_min_amplitude_pct` | `4.0%` | 异动振幅阈值 |
| `volume_surge_min_abs_change_pct` | `1.5%` | 异动涨跌幅绝对值阈值 |

### 6.1 `daily_breakout`

触发语义：

- 使用当前 bar 之前 `20` 个交易日的最高价作为前高基线。
- `close >= prev_20d_high * 1.02`。
- `volume_ratio = volume / avg(prev_20d_volume) >= 1.8`。
- `change_pct >= 3.0`。

适用价值：

- 适合做“事件后未来若干日表现”评估。
- 解释成本低，前后端都容易理解。

首期解释特征：

- `breakout_pct = (close / prev_20d_high) - 1`
- `volume_ratio`
- `change_pct`

`top_features` 固定输出规则：

- 固定输出 3 项，按以下顺序返回：
  1. `breakout_pct`
  2. `volume_ratio`
  3. `change_pct`
- `name` 必须使用上述 canonical key，不做别名映射。
- `value` 使用参与检测的原始数值，不做展示层格式化。

`severity` 计算：

```text
severity = clip01(
  0.5 * min(breakout_pct / 0.08, 1.0)
  + 0.3 * min((volume_ratio - 1.0) / 2.0, 1.0)
  + 0.2 * min(change_pct / 8.0, 1.0)
)
```

### 6.2 `daily_reversal`

触发语义：

- 仅使用**当前 bar 之前**的 `5` 个交易日收盘价序列计算前置回撤。
- 定义 `prev_5_peak_close = max(close[t-5], ..., close[t-1])`。
- 定义 `prev_1_close = close[t-1]`。
- 定义 `drawdown_pct = (prev_1_close / prev_5_peak_close) - 1`。
- `drawdown_pct <= -8.0`。
- 当前 bar 满足 `close > open` 且 `change_pct >= 2.5`。
- `amplitude >= 6.0`。
- `volume_ratio = volume / avg(prev_20d_volume) >= 1.5`。

适用价值：

- 覆盖短期反转 / 衰竭反弹类场景。

首期解释特征：

- `drawdown_pct`
- `reversal_body_pct = (close - open) / open`
- `volume_ratio`

`top_features` 固定输出规则：

- 固定输出 3 项，按以下顺序返回：
  1. `drawdown_pct`
  2. `reversal_body_pct`
  3. `volume_ratio`
- `name` 必须使用上述 canonical key，不做别名映射。
- `value` 使用参与检测的原始数值，不做展示层格式化。

`severity` 计算：

```text
severity = clip01(
  0.4 * min(abs(drawdown_pct) / 0.12, 1.0)
  + 0.3 * min(change_pct / 6.0, 1.0)
  + 0.3 * min(volume_ratio / 3.0, 1.0)
)
```

### 6.3 `daily_volume_surge`

触发语义：

- `volume_ratio = volume / avg(prev_20d_volume) >= 2.5`。
- `amplitude >= 4.0`。
- `abs(change_pct) >= 1.5`。
- 不要求形成区间突破。

适用价值：

- 覆盖“异动观察点”场景。

首期解释特征：

- `volume_ratio`
- `amplitude`
- `abs_change_pct = abs(change_pct)`

`top_features` 固定输出规则：

- 固定输出 3 项，按以下顺序返回：
  1. `volume_ratio`
  2. `amplitude`
  3. `abs_change_pct`
- `name` 必须使用上述 canonical key，不做别名映射。
- `value` 使用参与检测的原始数值，不做展示层格式化。

`severity` 计算：

```text
severity = clip01(
  0.5 * min(volume_ratio / 4.0, 1.0)
  + 0.3 * min(amplitude / 10.0, 1.0)
  + 0.2 * min(abs(change_pct) / 6.0, 1.0)
)
```

### 6.4 `severity` 与 `top_features`

`severity` 统一映射到 `0 ~ 1` 区间，按事件类型分别归一化后组合。

`top_features` 首期不是“建议输出”，而是**按 event_type 固定输出**：

- `daily_breakout`：`breakout_pct`、`volume_ratio`、`change_pct`
- `daily_reversal`：`drawdown_pct`、`reversal_body_pct`、`volume_ratio`
- `daily_volume_surge`：`volume_ratio`、`amplitude`、`abs_change_pct`

补充约束：

- 每个事件固定输出 3 项。
- 顺序固定为各事件定义中的顺序。
- 不输出 `amount_ratio`、`breakout_strength`、`reversal_strength` 等未正式定义的别名键。

## 7. 回放评估口径

### 7.1 回放原则

- 必须使用真实 OHLC 数据。
- 不使用当前 `paper_trading_service.py` 的 synthetic path 逻辑。
- 回放目标是“历史效果评估”，不是模拟实时执行流水。

### 7.2 入场规则

首期固定采用保守口径：

- 事件触发后的**下一交易日开盘价**作为入场参考。
- `entry_delay_minutes` 在历史支路中固定为 `0`，仅作为兼容字段保留，不再体现分钟级真实成交。
- `planned_holding_trading_days` 固定为 `5`。
- `planned_holding_minutes` 固定编码为 `7200`，仅作为兼容字段保留。

### 7.3 退出规则

首期**不做止盈 / 止损分支**，统一采用固定持有期退出，避免日线 OHLC 下的盘中双触发歧义：

1. 事件日不成交。
2. 下一交易日开盘价入场。
3. 自入场日起持有固定 `5` 个交易日。
4. 在第 `5` 个持有交易日的收盘价退出。
5. 若未来数据不足 `5` 个交易日，则该事件允许保留，但 `trade_status="insufficient_future_bars"`，且不计入有效回放统计。

这一定义保证：

- 入场价唯一。
- 退出价唯一。
- 不需要对同日 `high` / `low` 双触发做主观顺序假设。
- `max_drawdown_bps` 仍可基于持有期间各日 `low` 相对入场价计算。

### 7.4 交易约束

首期使用**单事件独立资金桶**，参数冻结为代码常量：

- `replay_version = v1_fixed_holding_close_exit`
- `initial_cash = 100000.0`
- `target_position_pct = 1.0`
- `lot_size = 100`
- `commission_rate = 0.0003`
- `min_commission = 5.0`
- `stamp_tax_rate = 0.0005`（仅卖出收取）

成交与资金口径：

- `budget_cash = initial_cash * target_position_pct`
- `quantity` 定义为：满足 `entry_price * quantity + max(entry_price * quantity * commission_rate, min_commission) <= budget_cash` 的**最大** `lot_size` 整数倍数量。
- 推荐实现顺序：先按整手向下取整估算，再用实际买入总成本校验；若超出 `budget_cash`，继续递减一个 lot 直到满足约束或归零。
- 若最终 `quantity < lot_size`，则 `trade_status="skipped_insufficient_cash"`，不进入有效回放统计。
- 买入成本 = `entry_price * quantity + max(entry_price * quantity * commission_rate, min_commission)`
- 卖出净额 = `exit_price * quantity - max(exit_price * quantity * commission_rate, min_commission) - exit_price * quantity * stamp_tax_rate`
- `gross_pnl = (exit_price - entry_price) * quantity`
- `net_pnl = 卖出净额 - 买入成本`
- `gross_return_bps = gross_pnl / (entry_price * quantity) * 10000`
- `net_return_bps = net_pnl / 买入成本 * 10000`
- 当 `trade_status = "completed"` 时，`holding_days` 固定等于 `planned_holding_trading_days = 5`；其他状态下 `holding_days = null`。
- `HistoricalPortfolioSnapshotResponse` 的完成态口径固定为**终态单事件资金桶快照**：
  - `allocated_cash = 买入成本`
  - `remaining_cash = initial_cash - allocated_cash + 卖出净额`
  - `position_market_value = 0`
  - `ending_equity = remaining_cash + position_market_value = remaining_cash`
  - `portfolio_snapshot.net_pnl = HistoricalPaperTradeSnapshot.net_pnl = net_pnl`
  - `portfolio_snapshot.net_return_bps = net_pnl / allocated_cash * 10000`
- 因而在完成态下必须满足：
  - `remaining_cash = initial_cash + net_pnl`
  - `ending_equity = initial_cash + net_pnl`
  - `position_market_value = 0`
- 非完成态下不得构造部分完成的 `portfolio_snapshot`；统一返回 `null`。

回放阶段坏数据处理：

- 首期采用**保守失败优先**口径：只要未来回放窗口中任一阶段的必需字段无效，就直接将该事件标记为对应失败状态，不做补值、不做跳过坏日继续回放。
- `entry_date.open` 缺失、不可解析或 `<= 0`：`trade_status = "invalid_entry_bar"`。
- `exit_date.close` 缺失、不可解析或 `<= 0`：`trade_status = "invalid_exit_bar"`。
- 任一持有日用于计算区间回撤的 `low` 或 `high` 缺失、不可解析或 `<= 0`：`trade_status = "invalid_hold_bar"`。
- `future bars` 数量不足以覆盖完整 5 个持有交易日：`trade_status = "insufficient_future_bars"`。
- `budget_cash` 无法支持至少 1 手买入：`trade_status = "skipped_insufficient_cash"`。
- 只有在 `trade_status = "completed"` 时，才生成完整 `paper_trade`、`portfolio_snapshot`、`net_pnl`、`net_return_bps`、`max_drawdown_bps` 等有效回放结果。
- 当 `trade_status` 为非完成态时，允许返回 `strategy_plan` 与带失败说明的 `replay_path`，但不得把该样本记入有效收益、胜率、回撤统计。

T+1 说明：

- 因首期固定持有 `5` 个交易日，天然满足 T+1 卖出约束，无需额外分支判断。
- `portfolio_snapshot` 的语义是“单事件独立资金桶快照”，不是全局账户真实快照。

首期不纳入：

- 停牌细粒度成交模拟。
- 涨跌停无法成交精细模拟。
- 滑点模型。

### 7.5 replay_path 语义

为了对齐现有 `EventDecisionResponse.replay_path` 形状，历史支路的 replay 路径建议按“日”输出，phase 首期收敛为：

- `observe`
- `entry`
- `hold`
- `exit`

每个点至少包含：

- `seq_no`
- `phase`
- `ts`
- `reference_price`
- `low_price`
- `high_price`
- `note`

价格字段规则首期固定为：

- 历史支路专用 replay point schema 中，`reference_price`、`low_price`、`high_price` 允许为 `null`；仅当该 phase 对应的底层 bar 不存在、或该 phase 所需核心字段无效时为 `null`。
- 若该 phase 对应 bar 有效：
  - `observe.reference_price = event trade_date.close`，`observe.low_price = event trade_date.low`，`observe.high_price = event trade_date.high`
  - `entry.reference_price = entry_date.open`，`entry.low_price = entry_date.low`，`entry.high_price = entry_date.high`
  - `hold.reference_price = holding_trade_date.close`，`hold.low_price = holding_trade_date.low`，`hold.high_price = holding_trade_date.high`
  - `exit.reference_price = exit_date.close`，`exit.low_price = exit_date.low`，`exit.high_price = exit_date.high`
- 若某个 phase 的核心字段无效，则该 phase 的 `reference_price`、`low_price`、`high_price` **全部**返回 `null`，不允许只返回部分价格字段。

首期 replay_path 唯一路径契约：

- 当 `trade_status = "completed"` 时，`replay_path` 必须固定返回 **7 个点**：
  1. `observe`：`trade_date` 收盘
  2. `entry`：`entry_date` 开盘
  3. `hold`：第 1 个持有交易日收盘
  4. `hold`：第 2 个持有交易日收盘
  5. `hold`：第 3 个持有交易日收盘
  6. `hold`：第 4 个持有交易日收盘
  7. `exit`：`exit_date` 收盘
- `seq_no` 必须从 `1` 递增到最终点，连续无缺口。
- `entry` 点不与任何 `hold` 点合并；`exit` 点单独存在，不复用最后一个 `hold` 点。
- 当 `trade_status = "insufficient_future_bars"` 时，`replay_path` 必须返回 **2 个点**：
  1. `observe`
  2. `exit`
  - 第 1 点使用 `trade_date` 当日的真实 `close/low/high`。
  - 第 2 点的 `ts` 固定为 `observed_last_date 15:00:00`；若 `observed_last_date > trade_date` 且该 bar 的 `close/low/high` 全部有效，则 `reference_price/low_price/high_price` 取该 `observed_last_date` 的 `close/low/high`；否则三者固定为 `null`。
  - 第 2 点的 `note` 固定为：`回放失败：future_bars_insufficient`
- 当 `trade_status = "skipped_insufficient_cash"` 时，`replay_path` 必须返回 **2 个点**：
  1. `observe`
  2. `entry`
  - 第 1 点使用 `trade_date` 当日的真实 `close/low/high`。
  - 第 2 点使用 `entry_date` 对应 bar 的真实 `open/low/high`。
  - 第 2 点的 `note` 固定为：`回放失败：insufficient_cash`
- 当 `trade_status = "invalid_entry_bar"` 时，`replay_path` 必须返回 **2 个点**：
  1. `observe`
  2. `entry`
  - 第 1 点使用 `trade_date` 当日的真实 `close/low/high`。
  - 第 2 点的 `reference_price/low_price/high_price` 固定全部为 `null`。
  - 第 2 点的 `note` 固定为：`回放失败：invalid_entry_bar`
- 当 `trade_status = "invalid_exit_bar"` 时，`replay_path` 必须返回 **7 个点**，phase 序列与 `completed` 完全一致；除最后 `exit` 点外，其余各点都按各自有效 bar 真实取值；最后 `exit` 点的 `reference_price/low_price/high_price` 固定全部为 `null`，且该点 `note` 固定为：`回放失败：invalid_exit_bar`
- 当 `trade_status = "invalid_hold_bar"` 时，`replay_path` 必须返回 **7 个点**，phase 序列与 `completed` 完全一致，但需要额外固定：
  - `failed_hold_index` = 第一个出现 `low/high` 无效的持有日序号（取值范围 `1..4`）。
  - 在 `failed_hold_index` 之前的点全部按真实 bar 取值。
  - 从第 `failed_hold_index` 个 `hold` 点开始，直到最后 `exit` 点，所有 `reference_price/low_price/high_price` 固定全部为 `null`。
  - 最后 `exit` 点的 `note` 固定为：`回放失败：invalid_hold_bar`
- 除上述失败原因固定模板外，其余 `note` 文本首期固定为空字符串 `""`。

## 8. 对外 API 设计

### 8.1 路由前缀

新增独立前缀：

- `/api/historical-eval`

不挂到现有 `/api/events` 或 `/api/paper-trading` 下，避免与实时链路混淆。

### 8.2 事件列表

- `GET /api/historical-eval/events`

职责：

- 查询历史评估事件列表。
- 返回形状尽量对齐 `EventListResponse`。

建议查询参数：

- `symbols`
- `event_type`
- `board`
- `start_date`
- `end_date`
- `as_of_date`
- `limit`
- `offset`

约束：

- `start_date`、`end_date` 为必填。
- `as_of_date` 选填，默认等于 `end_date`。
- `end_date` 必须满足 `end_date <= as_of_date`；否则返回 `422`。
- `symbols` 允许为空，但若传入则最多 `20` 个。
- `board` 选填；若传入，唯一合法值固定为 `0`、`1`、`2`，并按 `daily_kline.board` 原始事实值做等值过滤。
- `end_date - start_date` 不得超过 `120` 个自然日。
- `start_date`、`end_date` 是**事件日期过滤范围**，不是 detector 底层取数硬边界。
- detector 执行时必须额外向前预取 `max(breakout_lookback_days, volume_avg_lookback_days, reversal_drawdown_lookback_days)` 个交易日，首期即向前预取 `20` 个交易日，用于计算 `prev_20d` / `prev_5d` 特征。
- 如需生成 `source_fingerprint` 或判断未来回放是否充足，还必须向后最多预取 `5` 个交易日，并受 `as_of_date` 截断。
- 列表只返回当前过滤范围内检测到的事件，不做无界全市场扫描。
- 列表绝不返回 `trade_date > as_of_date` 的事件。
- 默认排序固定为 `trade_date desc, symbol asc, event_type asc, event_key asc`。
- `limit/offset` 分页必须基于上述固定排序执行，不能由实现者自定义默认顺序。

### 8.3 事件详情

- `GET /api/historical-eval/events/{event_key}`

职责：

- 返回单个历史事件详情。
- 基于 `event_key` 重算同一口径事件详情，不依赖服务端持久化事件记录。
- 返回形状与现有 `EventDetail` 字段命名保持接近，但使用历史支路专用 schema。

### 8.4 事件回放结果

- `GET /api/historical-eval/events/{event_key}/decision`

职责：

- 返回单事件策略计划、回放路径、快照结果。
- 基于 `event_key` 与固定 replay v1 规则重算结果。
- 返回形状与现有 `EventDecisionResponse` 字段命名保持接近，但使用历史支路专用 schema。

### 8.5 概览

- `GET /api/historical-eval/dashboard/summary`

职责：

- 返回历史评估总览。
- summary 只针对当前过滤范围，**不是**全市场全历史无界聚合。
- 返回字段命名参考 `DashboardSummary`，但使用历史支路专用 schema，并显式说明统计口径。

建议查询参数：

- `symbols`
- `event_type`
- `board`
- `start_date`
- `end_date`
- `as_of_date`

约束：

- `as_of_date` 选填，默认等于 `end_date`。
- `end_date` 必须满足 `end_date <= as_of_date`；否则返回 `422`。
- `board` 选填；若传入，唯一合法值固定为 `0`、`1`、`2`，并按 `daily_kline.board` 原始事实值做等值过滤。
- summary 与 list 使用同一 detector 预取规则：底层必须向前额外预取 `20` 个交易日，以避免 `start_date` 邻近区间漏检。
- summary 若需要生成 `source_fingerprint` 相关字段或判断有效回放样本，同样必须向后最多预取 `5` 个交易日，并受 `as_of_date` 截断。
- summary 的 `summary_scope` 必须显式包含 `start_date`、`end_date`、`as_of_date`、`symbols`、`event_type`、`board`。

统计口径冻结：

- `total_events`：当前过滤范围内成功生成的历史事件总数，不区分其后续 `trade_status`。
- `covered_symbols`：当前过滤范围内事件去重后的 canonical `symbol` 数量。
- `paper_trade_count`：仅统计 `trade_status = "completed"` 的样本数。
- `winning_trade_count`：仅统计 `trade_status = "completed"` 且 `net_pnl > 0` 的样本数。
- `win_rate`：`winning_trade_count / paper_trade_count`；若 `paper_trade_count = 0`，固定返回 `0`。
- `total_net_pnl`：仅对 `trade_status = "completed"` 的样本求和。
- `avg_net_return_bps`：仅对 `trade_status = "completed"` 的样本求平均；若无有效样本，固定返回 `0`。
- `max_drawdown_bps`：仅对 `trade_status = "completed"` 的样本取最差值（最小值 / 最负值）；若无有效样本，固定返回 `0`。
- 所有非完成态样本（`insufficient_future_bars`、`skipped_insufficient_cash`、`invalid_entry_bar`、`invalid_exit_bar`、`invalid_hold_bar`）都必须排除在上述收益、胜率、回撤统计之外。

## 9. 返回结构复用策略

本设计不再强制直接复用现有 Pydantic schema，而是采用“**内部对象独立 + 历史支路专用 schema，字段命名尽量贴近现有返回结构**”的策略。

原因：

- 现有 `EventListItem.id`、`StrategyPlan.event_id`、`PaperTradeSnapshot.event_id` 均是 `int`，不适合承载稳定的 string `event_key`。
- 历史支路必须显式暴露 `data_source`、`evaluation_mode`、`as_of_date`、`detector_version` 等 discriminator / 重放锚点字段。
- `DashboardSummary` 中部分 runtime 账户语义字段不适合原样沿用到“单事件独立资金桶”模式。

### 9.1 优先复用的现有 schema

- 可直接复用概念与字段命名风格：
  - `app/schemas/events.py::TopFeature`
  - `app/schemas/paper_trading.py::PaperTradeReplayPointSnapshot` 的字段组织方式
  - `app/schemas/strategy.py::StrategyPlan` 的字段集合语义

### 9.2 适配原则

- 内部计算对象不强行复用 runtime ORM model。
- 历史支路在 API 输出层新增 `app/schemas/historical_eval.py`，字段名尽量与现有响应靠近。
- 所有历史响应都必须显式包含：
  - `data_source = "historical_eval"`
  - `evaluation_mode = "historical"`
- 涉及事件身份的字段统一使用 `event_key: str`，不再伪装成 runtime `int event_id`。
- 若某字段在历史支路没有可靠含义，允许为空，但不能伪造含义。

### 9.3 历史响应字段契约

建议在 `app/schemas/historical_eval.py` 中定义：

- `HistoricalEventListResponse`
- `HistoricalEventListItem`
- `HistoricalEventDetail`
- `HistoricalEventDecisionResponse`
- `HistoricalStrategyPlan`
- `HistoricalPaperTradeSnapshot`
- `HistoricalPortfolioSnapshotResponse`
- `HistoricalDashboardSummaryResponse`

字段契约如下：

| 响应 | 保证有值 | 允许为空 / 不适用 | 额外字段 |
| --- | --- | --- | --- |
| `HistoricalEventListItem` | `event_key`、`symbol`、`event_type`、`start_ts`、`end_ts`、`severity`、`top_features`、`data_quality_status`、`data_source`、`evaluation_mode`、`as_of_date`、`detector_version` | `sector`、`baseline_score`、`lob_score`、`baseline_status`、`lob_status`、`weak_label_hit` | `parameter_hash` |
| `HistoricalEventDetail` | 继承列表必填项；并始终返回 `strategy_name`、`strategy_action`、`paper_trade_status` | runtime 微观语义字段允许为空；当 `paper_trade_status != completed` 时回放数值字段允许为空 | `trade_date`、`replay_version`、`source_fingerprint` |
| `HistoricalEventDecisionResponse` | `event_key`、`symbol`、`data_source`、`evaluation_mode`、`strategy_plan`、`replay_path`、`paper_trade_status` | 当 `paper_trade_status != completed` 时 `paper_trade` / `portfolio_snapshot` 可为空 | `as_of_date`、`detector_version`、`replay_version`、`source_fingerprint` |
| `HistoricalDashboardSummaryResponse` | `data_source`、`evaluation_mode`、`summary_scope`、`total_events`、`covered_symbols`、`paper_trade_count`、`winning_trade_count`、`win_rate`、`total_net_pnl`、`avg_net_return_bps`、`max_drawdown_bps` | runtime 账户型汇总字段不保留 | `query_start_date`、`query_end_date` |

说明：

- `HistoricalDashboardSummaryResponse` 不再强行携带 `ending_total_equity`、`cash_balance`、`open_position_count` 等 runtime 组合账户语义字段。
- `HistoricalStrategyPlan` 字段集合对齐现有 `StrategyPlan`，但把 `event_id` 改为 `event_key`，并新增 `planned_holding_trading_days: int`。
- `HistoricalStrategyPlan.entry_delay_minutes` 固定为 `0`；`planned_holding_minutes` 固定为 `7200`；`planned_holding_trading_days` 固定为 `5`。
- `HistoricalStrategyPlan` 是历史支路专用 schema，不与 runtime `StrategyPlan` 混用。
- `paper_trade_status` 是 detail / decision 对外暴露的唯一回放状态字段，且必须始终有值。
- `paper_trade_status` 的取值必须与内部 `trade_status` 完全一致；实现不得只把状态藏在 `paper_trade` 子对象内部，也不得在失败态省略该字段。
- `HistoricalEventDetail` 在 `paper_trade_status != completed` 时，以下字段必须**显式返回 `null`**，不得省略、不得填默认数值：`entry_date`、`exit_date`、`entry_price`、`exit_price`、`quantity`、`holding_days`、`gross_pnl`、`net_pnl`、`gross_return_bps`、`net_return_bps`、`max_drawdown_bps`。
- `HistoricalEventDecisionResponse` 在 `paper_trade_status != completed` 时，`paper_trade = null`、`portfolio_snapshot = null` 必须显式返回；`replay_path` 仍必须返回，并在最后一个 phase 的 `note` 中说明失败原因。
- `HistoricalPaperTradeSnapshot` 首期字段契约固定为：`event_key`、`symbol`、`paper_trade_status`、`entry_date`、`exit_date`、`entry_price`、`exit_price`、`quantity`、`holding_days`、`gross_pnl`、`net_pnl`、`gross_return_bps`、`net_return_bps`、`max_drawdown_bps`。
- `HistoricalPortfolioSnapshotResponse` 首期字段契约固定为：`event_key`、`paper_trade_status`、`initial_cash`、`allocated_cash`、`remaining_cash`、`position_market_value`、`ending_equity`、`net_pnl`、`net_return_bps`。
- 当 `paper_trade_status = completed` 时：
  - `HistoricalEventDecisionResponse.paper_trade` 必须完整返回 `HistoricalPaperTradeSnapshot` 全字段。
  - `HistoricalEventDecisionResponse.portfolio_snapshot` 必须完整返回 `HistoricalPortfolioSnapshotResponse` 全字段。
  - `HistoricalEventDetail` 中若镜像展示回放摘要，字段名、数值口径必须与 `HistoricalPaperTradeSnapshot` 保持一致。
  - `HistoricalPaperTradeSnapshot.holding_days` 固定为 `5`。
  - `HistoricalPortfolioSnapshotResponse.allocated_cash = 买入成本`。
  - `HistoricalPortfolioSnapshotResponse.remaining_cash = initial_cash - allocated_cash + 卖出净额`。
  - `HistoricalPortfolioSnapshotResponse.position_market_value = 0`。
  - `HistoricalPortfolioSnapshotResponse.ending_equity = remaining_cash`。
  - `HistoricalPortfolioSnapshotResponse.net_pnl = HistoricalPaperTradeSnapshot.net_pnl`。
  - `HistoricalPortfolioSnapshotResponse.net_return_bps = HistoricalPaperTradeSnapshot.net_pnl / HistoricalPortfolioSnapshotResponse.allocated_cash * 10000`。

## 10. 配置与连接设计

统一使用现有 `app/core/config.py` 作为配置入口。

建议新增配置项：

- `historical_eval_enabled: bool = False`
- `historical_eval_database_url: str | None = None`
- `historical_eval_max_limit: int = 200`
- `historical_eval_max_date_span_days: int = 120`
- `historical_eval_max_symbols_per_request: int = 20`
- `historical_eval_cache_ttl_seconds: int = 300`

设计要求：

- 不复用当前 `database_url` 语义，避免历史数据源与 runtime DB 混淆。
- 历史评估支路必须显式启用。
- 若 `historical_eval_database_url` 缺失，则历史评估 API 明确报错，不做静默回退。
- 历史数据库连接必须**惰性初始化**：只有在 `historical_eval_enabled=true` 且命中 `/api/historical-eval/*` 路由时才创建连接 / engine。
- 不在应用启动阶段初始化历史数据库连接，避免影响实时链路冷启动。
- detector / replay 业务参数不放到运行时配置，首期冻结为代码常量，并通过 `detector_version` / `replay_version` 暴露版本语义。

## 11. 最小改动文件范围

### 11.1 新增文件

- `app/services/historical_market_data_service.py`
- `app/services/historical_event_detector.py`
- `app/services/historical_strategy_adapter.py`
- `app/services/historical_replay_service.py`
- `app/services/historical_eval_view_service.py`
- `app/api/historical_eval.py`
- `app/schemas/historical_eval.py`

### 11.2 修改文件

- `app/core/config.py`
- `app/api/router.py`

### 11.3 明确不修改的文件

- `app/services/data_ingest.py`
- `app/services/feature_pipeline.py`
- `app/services/pipeline_runner.py`
- `app/services/signal_service.py`
- `app/services/strategy_service.py`
- `app/services/paper_trading_service.py`
- `app/db/models.py`

## 12. 错误处理与边界行为

### 12.1 数据源不可用

- 历史数据库连接失败时，API 返回明确错误。
- 不回退到当前 runtime DB。
- 不吞错、不静默返回空结果。
- 若功能开关关闭或未配置数据源，历史 API 直接拒绝服务，不做启动时兜底初始化。
- 以下场景固定返回 `503 Service Unavailable`：
  - `historical_eval_enabled = false`
  - `historical_eval_database_url` 缺失或为空
  - 历史库 engine 初始化失败
  - 历史库连接建立失败或首个查询即连接失败

### 12.2 数据不足

例如：

- 某 symbol 历史窗口不足以支持事件识别。
- 未来回放窗口不足以支持固定持有期评估。

处理原则：

- 若问题发生在 detector 阶段（lookback 不足 / 检测基线无法可靠计算 / 当前检测 bar 无效），则直接不生成事件，不返回 list/detail/decision。
- 若问题发生在 replay 阶段（事件已识别成功，但未来 5 个持有交易日不足），则必须保留事件，并标记 `trade_status="insufficient_future_bars"`。
- 概览统计中不得把任何 replay 非完成态样本误计为有效回放数。

`data_quality_status` 首期完整枚举固定为：

- `ok`
- `insufficient_history`
- `invalid_bar_data`

含义约束：

- `ok`：事件检测所需 lookback 与当前 bar 关键字段完整，检测逻辑可正常执行。
- `insufficient_history`：仅用于 detector 阶段，表示 lookback 样本数不足，或 `avg(prev_20d_volume)`、`prev_20d_high`、`prev_5_peak_close` 等检测基线无法可靠计算。
- `invalid_bar_data`：当前检测窗口内出现 `open/high/low/close/volume` 缺失、不可解析或非正数，导致该 bar 事实本身不可用。

事件保留规则（首期冻结）：

- `insufficient_history` 与 `invalid_bar_data` 都属于**detector 阶段失败态**，首期**不生成** `HistoricalEventCandidate`，因此：
  - 不进入 `/api/historical-eval/events` 列表；
  - 不形成可访问的 detail / decision 对象；
  - 不计入 `total_events`；
  - 不计入 `covered_symbols`。
- 首期对外暴露的事件一旦进入 list，其 `data_quality_status` 必须固定为 `ok`；不得把 detector 失败样本伪装成事件记录返回给前端。
- `insufficient_future_bars`、`skipped_insufficient_cash`、`invalid_entry_bar`、`invalid_exit_bar`、`invalid_hold_bar` 都属于**replay 阶段状态**：事件本身已经成功识别，因此必须保留在 list / detail / decision 中，并计入 `total_events` 与 `covered_symbols`，但不计入任何有效交易收益统计。
- “未来 5 个持有交易日不足”这一情况只能映射为 replay 阶段 `trade_status="insufficient_future_bars"`；不得再复用或回写为 `data_quality_status="insufficient_history"`。

异常行情值处理：

- 若 detector 依赖窗口内存在 `close/open/high/low/volume` 缺失、非正数或无法解析值，则该 bar 及其相关窗口视为不可用。
- 若 `avg(prev_20d_volume) <= 0`、为空，或 lookback 样本数不足计算 `volume_ratio`，则不得继续计算 `volume_ratio`，应统一按 `data_quality_status="insufficient_history"` 处理。
- 若 `prev_20d_high`、`prev_5_peak_close` 等 lookback 基线无法可靠计算，则不得生成事件。
- 首期不引入额外的异常值修复或插值逻辑；遇到坏样本直接跳过或标记为 `insufficient_history` / `invalid_bar_data`。

未来回放窗口坏数据处理：

- 若未来 bars 数量足够，但入场日 `open` 无效，则该事件进入 `trade_status="invalid_entry_bar"`。
- 若未来 bars 数量足够，但退出日 `close` 无效，则该事件进入 `trade_status="invalid_exit_bar"`。
- 若未来 bars 数量足够，但任一持有日 `low/high` 无效，则该事件进入 `trade_status="invalid_hold_bar"`。
- 上述状态均不得进入有效回放统计；`paper_trade_status` 若对外暴露，必须与 `trade_status` 完全一致。

### 12.3 查询参数非法

例如：

- 开始日期大于结束日期。
- limit 超过系统允许上限。
- 查询日期跨度超过 `historical_eval_max_date_span_days`。
- `symbols` 数量超过 `historical_eval_max_symbols_per_request`。
- `end_date > as_of_date`。
- `board` 过滤值不在 `0/1/2` 内。
- `event_key` 不符合唯一合法 regex。
- `symbols` 中存在无法规范化为 6 位数字 canonical symbol 的输入。

处理原则：

- 沿用现有 `events` API 风格，返回 422。

### 12.4 单事件不存在

处理原则：

- 沿用现有 API 风格，返回 404。

### 12.5 源数据漂移

例如：

- `daily_kline` 在同一 `event_key` 生成后发生补数、修订或回填，导致当前输入切片摘要与 `event_key` 中的 `source_fingerprint` 不一致。

处理原则：

- detail / decision 接口返回 `409 historical_source_drifted`。
- 响应应提示调用方重新请求列表并获取新的 `event_key`。
- 不允许在旧 `event_key` 下静默返回漂移后的事件详情或回放结果。

## 13. 首期验收标准

### 13.1 功能验收

1. 可以从 `daily_kline` 读取指定日期范围与 symbol 的历史行情。
2. 可以识别并列出历史日线事件。
3. 可以查看单事件详情。
4. 可以查看单事件真实 OHLC 回放结果。
5. 可以查看历史评估 summary。

### 13.2 可信度验收

1. 不伪造盘口字段。
2. 回放价格来自真实 OHLC 数据。
3. 收益、回撤、持有期计算自洽。
4. 相同 `event_key` 在当前数据切片 `source_fingerprint` 未变化时，可以重算出同一事件与回放结果；若已变化，接口返回 `409 historical_source_drifted`。
5. 历史评估支路不会影响现有实时事件、纸面交易与 dashboard 数据。

### 13.3 代码边界验收

1. 不改现有 DB schema。
2. 不侵入现有实时事件识别主链。
3. 新增服务与 API 边界清晰。
4. 配置统一走 `app/core/config.py`。
5. 历史数据库连接只在历史路由命中时惰性初始化。

## 14. 阻塞点决策记录

本轮已做出的关键决策如下：

1. **拒绝把 `daily_kline` 强行映射为 `NormalizedTick`。**
   - 原因：输入字段和特征语义完全不匹配，属于明显失真方案。

2. **拒绝把历史评估结果写入现有 runtime 表。**
   - 原因：会污染现有实时链路与 dashboard 汇总口径。

3. **历史支路首期不做持久化。**
   - 原因：当前目标是快速打通“历史事件识别 -> 回放评估 -> 查询展示”，先验证价值，再决定是否独立落库。

4. **历史事件身份统一使用稳定 `event_key`，不复用 runtime `int event_id`。**
   - 原因：首期不持久化，必须依靠确定性标识保证 detail / decision 可重算。

5. **`event_key` 额外携带 `source_fingerprint`，并把源数据漂移视为显式错误。**
   - 原因：外部 `daily_kline` 是 upsert 事实表；若底层事实变化，必须拒绝在旧 key 下静默返回新结果。

6. **首期回放口径固定为“下一交易日开盘入场 + 持有 5 个交易日 + 第 5 日收盘退出”。**
   - 原因：在日线 OHLC 条件下，这是一致且可解释的最小闭环；先不引入止盈 / 止损歧义。

7. **首期 detector / replay 关键参数冻结为代码常量，并在响应中暴露版本语义。**
   - 原因：避免运行时配置漂移破坏可重放性。

8. **历史支路使用专用 schema，但字段命名尽量靠近现有响应。**
   - 原因：既要保留前端迁移成本可控，又必须容纳 `event_key`、`data_source`、`evaluation_mode` 等历史模式字段。

9. **首期事件规则收敛到 3 类 bar 级事件。**
   - 原因：先确保语义正确与结果可解释，避免一开始扩成复杂回测平台。

10. **`symbol` 统一使用 6 位数字 canonical 形式，summary 只统计 `trade_status = completed` 的有效回放样本。**
    - 原因：保证 `event_key`、过滤、分页、聚合口径稳定一致，并把坏 future bars 明确排除在收益统计之外。

## 15. 下一步

在本设计经 spec review 与用户确认后，下一步进入 implementation plan，拆分为：

1. 配置与数据源接入
2. 历史行情标准化与事件识别
3. 历史回放评估
4. 视图适配与 API 暴露
5. 前端最小联调面
