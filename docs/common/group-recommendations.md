# 策略组推荐方案与创建入参

更新时间：2026-08-13

> 当前 registry：**17 ENABLED / 0 EXPERIMENTAL / 1 DISABLED**。`northbound_flow` 已退役为 DISABLED；
> `index_rebalance` 已接入指数成分月末 diff 镜像并启用；4 个 tick 策略已接入盘中模拟盘并启用；
> `main_money_flow`（plan 2026-08-03 §5.1）已 ENABLED 并加入默认三策略组。
>
> 本文中的激进/保守 JSON 继续采用“默认组不自动扩张”的原则：
>
> - `index_rebalance` 已恢复为可选启用成员，下面 JSON 已同步开启；
> - `northbound_flow` 保留登记但 `enabled=false/weight=0`；
> - 4 个 tick 策略虽然是 ENABLED，但默认推荐 JSON 不自动扩张；当前 qh 的“激进型主策略组”已显式包含四个 tick 策略，均衡/保守组未包含。需要加入其它组时仍应显式配置权重并新建 session；StockDB MCP 403 时可由 Eastmoney 当日逐笔 fallback，只有两条后端均失败/陈旧或 lane 被禁用时才产生 MISSING_DATA；
> - `liquidity_toxicity_alert.missing_data_escalatable=False`，strict 模式下 tick 缺失不会升级为全组 BLOCK/EXIT。
>
> `tail_execution_continuation` 保持 `intraday_windows=(("14:50","14:55"),)` +
> `execute_in_daily_flow=False`；其 OPEN/ADD 使用策略专属窗口，EXIT/REDUCE 不受该窗口限制。
>
> session 的 `group_snapshot.members` 在创建时冻结。修改策略组成员后通常必须新建 session；唯一现行例外是启动时对“当日日级流程尚未执行”的 active session 最小补入缺失 `main_money_flow` 成员/指纹与缺失安全门禁，不覆盖其它冻结参数。
>
> 本文基于当前策略注册表、`signal_aggregator.py` 和现有均衡组配置，给出相对激进与相对保守的推荐方案。推荐组不是
> registry 全量启用清单；策略是否在 registry 中 ENABLED 与是否被某个推荐组采用是两个独立决策。

---

## 一、前提与边界

### 1. 当前 registry 可用策略

当前 ENABLED 策略共 **17 个**。

#### Hunt（11 个 ENABLED）

- `tail_execution_continuation`
- `opening_auction_continuation`
- `hidden_accumulation`
- `index_rebalance`
- `announcement_event`
- `main_money_flow`（主力资金趋势跟随；只读本地镜像，陈旧→MISSING_DATA）
- `dragon_tiger`
- `sector_leader_diffusion`
- `impact_sweep_recovery`
- `liquidity_crash_recovery`
- `intraday_execution_follow`

#### Avoid（6 个 ENABLED）

- `false_breakout_trap`
- `high_distribution_divergence`
- `crowded_momentum_terminal`
- `machine_oscillation_harvest`
- `regulatory_risk_suppression`
- `liquidity_toxicity_alert`

#### Disabled（1 个）

- `northbound_flow`：北向双源已退役，不进入正式策略组运行集合。

### 2. 默认推荐组对 tick 策略采用显式 opt-in

4 个 tick 策略已经实现并启用，不再属于 experimental；默认推荐 JSON 仍不自动加入，现网仅激进型主策略组显式采用。新建专门的 tick 组或向其它现有组加入时，应同时满足：

- 成员显式启用并设置权重；
- 新建 session，使冻结 `group_snapshot` 包含新增成员；
- 接受 `TickDataCoordinator` 周期预算、generation 轮转造成的稀疏覆盖；
- 以策略 MISSING_DATA 占比、observe `upstream_status`、load guard 状态，以及 `tick_data_coordinator.outcome_counts/source_cooldown/remote_fetches/timeouts/rr_*` 作为分层运行健康指标；禁止仅因 observe API 返回 200 判定 MCP 健康。

不应把 ENABLED 理解为“所有推荐组必须自动加入”。

---

## 二、当前“均衡型主策略组”的设计取向

当前已有的“均衡型主策略组”可以概括为：

> **偏稳健的多信号共振型主策略组。**

它的关键设计点有四个：

### 1. 使用 `absolute_contribution`，本质上偏审慎

当前聚合器支持两种权重模式：

- `triggered_relative`
- `absolute_contribution`

均衡组选择的是 `absolute_contribution`。在该模式下，最终得分会被**所有可评估的 Hunt 权重总和**稀释，而不是只看已触发信号。因此：

- 单一 Hunt 强触发，不一定能直接越过开仓线
- 更依赖多条 Hunt 同时共振
- 更适合做“少而准”的默认主组

### 2. Hunt 权重偏向“资金痕迹 + 事件催化 + 尾盘残留”

均衡组的高权重成员集中在：

- `tail_execution_continuation`
- `announcement_event`
- `dragon_tiger`
- `index_rebalance`
- `main_money_flow`（2026-08-03 加入默认组：均衡档参数 300 万/0.80，见 §三；只读本地镜像）

这与当前可用数据链一致：

- 尾盘执行残留延续
- 公告事件驱动
- 龙虎榜机构席位追踪
- 指数调仓确定性事件
- 主力资金净流入（StockDB 镜像）

也就是说，均衡组不是广撒网，而是优先做“有资金、有事件、有承接”的机会。

### 3. 大部分参数相对默认值略收紧

均衡组相较注册表默认值，普遍做了更严格的参数覆盖，例如：

- 尾盘延续：提高 `tail_vol_threshold`、提高 `dev_vwap_min`
- 公告事件：提高 `event_score_min`
- 龙虎榜：提高 `min_net_buy_m`
- 指数调仓：按组风格调整 `rebalance_score_min`

这说明它的目标是：

- 减少弱信号
- 降低噪声开仓
- 用频率换质量

### 4. Avoid 很完整，但策略语义是“拦新仓，不强平”

均衡组默认纳入 5 个非 tick Avoid；`liquidity_toxicity_alert` 作为 tick 质量不稳定下的 opt-in 成员。组级使用：

- `avoid_policy = "block_only"`

这意味着：

- 风险触发时，阻止新开仓
- 但已有仓位不会因为 Avoid 命中而立刻强制退出

因此，均衡组适合作为默认策略组，但不属于最保守风格。

---

## 三、策略组选择时应重点考虑什么

### 1. 先决定是“核心策略驱动”还是“多信号共振驱动”

#### 适合激进组的思路

- 希望少数核心信号单独触发时也能更快开仓
- 更看重进攻效率
- 能接受更多噪声和更高换手

对应配置倾向：

- `weight_mode = "triggered_relative"`
- 适度降低 `open_threshold`
- 缩短 `cooldown_days`
- 保持 `avoid_policy = "block_only"`

#### 适合保守组的思路

- 更希望多个信号一起确认后再动手
- 更看重回撤控制
- 对误开仓更敏感

对应配置倾向：

- `weight_mode = "absolute_contribution"`
- 提高 `open_threshold` / `add_threshold`
- 适度减少持仓数和单票仓位
- 把 `avoid_policy` 调整为 `force_exit`

### 2. Hunt 权重不是平均分配，而是围绕“风格主轴”分层

#### 适合进攻主轴的核心 Hunt

- `tail_execution_continuation`
- `announcement_event`
- `dragon_tiger`
- `index_rebalance`

原因：

- 资金痕迹更直接
- 事件催化更强
- 与短中期收益弹性更相关

#### 适合稳健主轴的核心 Hunt

- `announcement_event`
- `hidden_accumulation`
- `index_rebalance`
- `opening_auction_continuation`

原因：

- 逻辑来源更清晰
- 结构更平滑
- 对纯情绪拉升依赖更低

### 3. Avoid 不建议删除，而应通过参数和策略语义体现风格差异

激进不等于取消风控。当前系统的第一层逻辑本来就是：

- Avoid 优先于 Hunt

因此更合理的做法是：

- 激进组：保留全部 Avoid，但适度放宽触发参数，且用 `block_only`
- 保守组：保留全部 Avoid，并适度提前识别风险，且用 `force_exit`

### 4. 单票仓位不应突破文档建议上限

`q_hunter.md` 明确建议单股 `<= 10%`。因此：

- 激进组仍维持 `max_position_pct = 0.10`
- 保守组进一步收缩到 `0.08`

不建议为了“看起来更激进”而把单票仓位抬到 12% 或 15%。

### 5. 参数覆盖的意义，是让同一策略适配不同风格

例如同样是 `tail_execution_continuation`：

- 激进组可以放宽 `tail_vol_threshold`，更早捕捉尾盘残留
- 保守组可以抬高 `dev_vwap_min` 与 `tail_vol_threshold`，只保留更强尾盘信号

类似地：

- 激进组会放宽 `northbound_flow.flow_threshold_m`
- 若需要当前日资金确认，可额外配置 `northbound_flow.money_flow_confirm_min`（仅 live/paper 有效）
- 保守组会提高 `announcement_event.event_score_min`
- 激进组会放宽部分 Avoid 触发条件
- 保守组会让 Avoid 更早拦截风险

---

## 四、推荐方案 A：相对激进的策略组

### 设计目标

- 让少数强资金 / 强事件信号更快触发开仓
- 降低“必须多重共振才能开仓”的限制
- 保留完整 Avoid 底线风控，但不对已有仓位强平

### 关键取舍

#### 1. `weight_mode = "triggered_relative"`

这是激进组区别于均衡组的第一关键点。

该模式下，只对**已触发**的 Hunt 权重归一化，更利于：

- 少数核心策略单独触发时形成有效得分
- 提高进攻速度
- 更贴近“核心策略驱动型”组合

#### 2. 核心 Hunt 提权

提高以下四个策略的话语权：

- `tail_execution_continuation`
- `announcement_event`
- `dragon_tiger`
- `index_rebalance`

因为它们最符合当前可用数据链里的“高确定性、强催化、强资金痕迹”部分。

#### 3. Avoid 保留，但略放宽

激进组仍保留：

- `false_breakout_trap`
- `high_distribution_divergence`
- `crowded_momentum_terminal`
- `machine_oscillation_harvest`
- `regulatory_risk_suppression`

只是把触发点略微后移，减少对强趋势和高弹性标的的过早误伤。

#### 4. 阈值更偏进攻

相较均衡组：

- 更低的 `open_threshold`
- 更低的 `add_threshold`
- 更短的 `cooldown_days`
- 更短的 `time_stop_days`

但仍保持：

- 单票仓位不超过 `0.10`
- `avoid_policy = "block_only"`

#### 5. 最小触发数门槛收紧至 2（Phase B-13，止血 2.3 "单 hunt 触发陷阱"）

激进组使用 `triggered_relative` + 低 `open_threshold=0.52`，在只做分母归一化的口径下，单一 hunt 触发（原始 `score ≥ 0.52`
）就可直接越过开仓线。为避免噪声突破直接驱动决策，激进组将 `action_policy.min_triggered_hunts_for_open=2`、
`min_triggered_hunts_for_add=2`：

- 效果：`norm_score` 仍按既有公式计算，但 `triggered_hunt_count < 2` 时动作从 OPEN / ADD 降级为 HOLD。
- 不受影响：REDUCE / EXIT / 无 hunt 触发的弱信号退出路径不受门槛约束，风控动作仍可正常触发。
- 保守组同理，但进一步收紧至 `3`（匹配"多信号强确认"风格）。

### 创建接口

- 路径：`POST /strategy-groups`
- 请求体类型：`StrategyGroupCreatePayload`

### 推荐创建入参 JSON

```json
{
  "name": "激进型主策略组",
  "description": "相对激进：允许少数强资金/强事件信号更快开仓，降低多重共振要求，保留 avoid 拦截但不强制退出。",
  "enabled": true,
  "universe_scope": "main_board_a_share",
  "selection_filters": {
    "min_market_cap": 60,
    "min_turnover_rate": 0.02,
    "exclude_st": true,
    "exclude_new_listing_days_lt": 90
  },
  "rebalance_schedule": "daily_close",
  "signal_threshold": 0.52,
  "weight_mode": "triggered_relative",
  "risk_budget": {
    "target_style": "aggressive",
    "max_daily_drawdown": 0.04,
    "max_total_drawdown": 0.15
  },
  "max_positions": 10,
  "max_position_pct": 0.1,
  "cooldown_days": 1,
  "avoid_policy": "block_only",
  "execution_constraints": {
    "entry_time_window": "09:35-14:55",
    "exit_time_window": "09:30-14:55",
    "prefer_liquid_names": true
  },
  "action_policy": {
    "entry_mode": "auto_open",
    "avoid_trigger_action": "block_new_only",
    "time_stop_days": 4,
    "open_threshold": 0.52,
    "add_threshold": 0.68,
    "reduce_threshold": 0.32,
    "exit_threshold": 0.18,
    "reduce_fraction": 0.5,
    "min_triggered_hunts_for_open": 2,
    "min_triggered_hunts_for_add": 2
  },
  "members": [
    {
      "strategy_code": "tail_execution_continuation",
      "weight": 1.8,
      "params_override": {
        "dev_vwap_min": 0.005,
        "tail_vol_threshold": 0.33
      },
      "role": "hunt_core",
      "notes": "激进型：提高核心地位，略放宽尾盘量比门槛，更早捕捉强尾盘残留。2026-05-08 Phase B-12：策略升级为盘中 14:50~14:55 专属窗口触发，meta.intraday_windows 覆盖本组 entry_time_window（09:35-14:55 天然包含 14:50~14:55）；execute_in_daily_flow=False，daily 流程不再评估。",
      "display_order": 10,
      "enabled": true
    },
    {
      "strategy_code": "announcement_event",
      "weight": 1.6,
      "params_override": {
        "event_score_min": 0.58,
        "risk_flag_block": true
      },
      "role": "hunt_core",
      "notes": "激进型：扩大正面事件覆盖，但保留风险标记阻断。",
      "display_order": 20,
      "enabled": true
    },
    {
      "strategy_code": "dragon_tiger",
      "weight": 1.4,
      "params_override": {
        "min_net_buy_m": 2800
      },
      "role": "hunt_core",
      "notes": "激进型：略降低机构净买入门槛，更早跟踪席位强化信号。",
      "display_order": 30,
      "enabled": true
    },
    {
      "strategy_code": "northbound_flow",
      "weight": 0,
      "params_override": {
        "flow_threshold_m": 600,
        "money_flow_confirm_min": 5000000
      },
      "role": "hunt_core",
      "notes": "[northbound_source_retired @ 2026-07-26] 北向双源已退役，registry status=DISABLED；保留历史参数仅作配置追溯。",
      "display_order": 40,
      "enabled": false
    },
    {
      "strategy_code": "main_money_flow",
      "weight": 1.3,
      "params_override": {
        "main_net_inflow_min": 200,
        "cross_section_pct_min": 0.70
      },
      "role": "hunt_core",
      "notes": "激进型（plan §5.3 噪声地板 200）：放宽资金流地板，横截面分位承担主筛选；只读本地镜像，陈旧→MISSING_DATA。",
      "display_order": 45,
      "enabled": true
    },
    {
      "strategy_code": "opening_auction_continuation",
      "weight": 1.0,
      "params_override": {
        "gap_min": 0.02,
        "gap_max": 0.08
      },
      "role": "hunt_support",
      "notes": "激进型：增强早盘切入能力，但不接受极端高开。",
      "display_order": 50,
      "enabled": true
    },
    {
      "strategy_code": "hidden_accumulation",
      "weight": 0.9,
      "params_override": {
        "amp_max": 0.03,
        "turnover_min": 0.02
      },
      "role": "hunt_support",
      "notes": "激进型：接近默认参数，保留吸筹结构作为辅助确认。",
      "display_order": 60,
      "enabled": true
    },
    {
      "strategy_code": "sector_leader_diffusion",
      "weight": 0.9,
      "params_override": {
        "min_breadth": 0.18,
        "max_follower_ret": 0.07,
        "min_leader_strength": 0.14
      },
      "role": "hunt_support",
      "notes": "激进型：放宽板块扩散要求，更早参与补涨链条。",
      "display_order": 70,
      "enabled": true
    },
    {
      "strategy_code": "index_rebalance",
      "weight": 0.7,
      "params_override": {
        "rebalance_score_min": 0.48
      },
      "role": "hunt_support",
      "notes": "激进型：消费 index_constituent_events 镜像调仓事件；无事件时 NOT_TRIGGERED，不作为主要驱动。",
      "display_order": 80,
      "enabled": true
    },
    {
      "strategy_code": "false_breakout_trap",
      "weight": 1.0,
      "params_override": {
        "rsi_overbought": 82,
        "hhv_break_ratio": 1.006
      },
      "role": "avoid_guard",
      "notes": "激进型：略放宽，减少对强趋势突破的误伤。",
      "display_order": 90,
      "enabled": true
    },
    {
      "strategy_code": "high_distribution_divergence",
      "weight": 1.0,
      "params_override": {
        "ret_20_min": 0.32
      },
      "role": "avoid_guard",
      "notes": "激进型：提高高位定义，减少主升段误判。",
      "display_order": 100,
      "enabled": true
    },
    {
      "strategy_code": "crowded_momentum_terminal",
      "weight": 1.0,
      "params_override": {
        "rsi_overbought": 77,
        "crowding_score_max": 0.82
      },
      "role": "avoid_guard",
      "notes": "激进型：允许更强拥挤度后再触发防守。",
      "display_order": 110,
      "enabled": true
    },
    {
      "strategy_code": "machine_oscillation_harvest",
      "weight": 1.0,
      "params_override": {
        "amp_max": 0.027,
        "high_turnover_min": 0.055
      },
      "role": "avoid_guard",
      "notes": "激进型：降低对高活跃震荡标的的敏感度。",
      "display_order": 120,
      "enabled": true
    },
    {
      "strategy_code": "regulatory_risk_suppression",
      "weight": 1.0,
      "params_override": {
        "event_score_max": -0.45,
        "risk_flag_block": true
      },
      "role": "avoid_guard",
      "notes": "激进型：监管风险仍保留硬闸门，只略放宽触发点。",
      "display_order": 130,
      "enabled": true
    }
  ]
}
```

---

## 五、推荐方案 B：相对保守的策略组

### 设计目标

- 强化多信号确认
- 优先控制回撤而不是提升交易频率
- 遇到明显风险时，不只拦截新仓，也要对已有仓位给出退出语义

### 关键取舍

#### 1. 保持 `weight_mode = "absolute_contribution"`

保守组不追求“核心信号单点突进”，而是追求：

- 更高确认度
- 更低误开仓概率
- 更低组合波动

因此继续使用 `absolute_contribution` 更符合保守风格。

#### 2. 把高确定性 Hunt 提到前面

保守组的核心 Hunt 更偏向：

- `announcement_event`
- `hidden_accumulation`
- `index_rebalance`
- `opening_auction_continuation`

它们共同特点是：

- 逻辑链条更清晰
- 噪声相对更低
- 对短线情绪脉冲依赖更弱

#### 3. `avoid_policy = "force_exit"`

这是保守组与均衡组最大的策略语义差异。

当 Avoid 触发时：

- 均衡组：只阻断新开仓
- 保守组：直接给出退出动作

这让保守组更适合弱市、轮动快、监管扰动多的阶段。

#### 4. 阈值、仓位、持仓数整体收缩

相对均衡组，保守组会：

- 抬高 `open_threshold`
- 抬高 `add_threshold`
- 下调 `max_positions`
- 下调 `max_position_pct`
- 延长 `cooldown_days`

从而实现“宁可少做，也尽量少犯错”。

#### 5. 最小触发数门槛收紧至 3（Phase B-13）

保守组在 `absolute_contribution` 分母下本来就不易被单 hunt 分数推过 `open_threshold`；但为了匹配"多信号强确认"风格，进一步将
`action_policy.min_triggered_hunts_for_open=3`、`min_triggered_hunts_for_add=3`：

- 即使分母稀释后 `norm_score` 达到 0.64，也要求至少 3 个 hunt 同时 triggered 才允许 OPEN / ADD；
- 不影响 REDUCE / EXIT；
- 配合 `avoid_policy="force_exit"`，形成"难开仓、易退仓"的保守结构。

### 创建接口

- 路径：`POST /strategy-groups`
- 请求体类型：`StrategyGroupCreatePayload`

### 推荐创建入参 JSON

```json
{
  "name": "保守型主策略组",
  "description": "相对保守：强调多信号强确认，强化 avoid 为强制退出，优先控制回撤而非扩大交易频率。",
  "enabled": true,
  "universe_scope": "main_board_a_share",
  "selection_filters": {
    "min_market_cap": 120,
    "min_turnover_rate": 0.018,
    "exclude_st": true,
    "exclude_new_listing_days_lt": 180
  },
  "rebalance_schedule": "daily_close",
  "signal_threshold": 0.64,
  "weight_mode": "absolute_contribution",
  "risk_budget": {
    "target_style": "conservative",
    "max_daily_drawdown": 0.02,
    "max_total_drawdown": 0.08
  },
  "max_positions": 8,
  "max_position_pct": 0.08,
  "cooldown_days": 3,
  "avoid_policy": "force_exit",
  "execution_constraints": {
    "entry_time_window": "09:45-14:40",
    "exit_time_window": "09:30-14:50",
    "prefer_liquid_names": true
  },
  "action_policy": {
    "entry_mode": "auto_open",
    "avoid_trigger_action": "force_exit",
    "time_stop_days": 6,
    "open_threshold": 0.64,
    "add_threshold": 0.78,
    "reduce_threshold": 0.32,
    "exit_threshold": 0.16,
    "reduce_fraction": 0.4,
    "min_triggered_hunts_for_open": 3,
    "min_triggered_hunts_for_add": 3
  },
  "members": [
    {
      "strategy_code": "announcement_event",
      "weight": 1.5,
      "params_override": {
        "event_score_min": 0.68,
        "risk_flag_block": true
      },
      "role": "hunt_core",
      "notes": "保守型：优先高置信度公告催化，保留风险标记硬阻断。",
      "display_order": 10,
      "enabled": true
    },
    {
      "strategy_code": "northbound_flow",
      "weight": 0,
      "params_override": {
        "flow_threshold_m": 900,
        "money_flow_confirm_min": 8000000
      },
      "role": "hunt_core",
      "notes": "[northbound_source_retired @ 2026-07-26] 北向双源已退役，registry status=DISABLED；保留历史参数仅作配置追溯。",
      "display_order": 20,
      "enabled": false
    },
    {
      "strategy_code": "main_money_flow",
      "weight": 1.4,
      "params_override": {
        "main_net_inflow_min": 500,
        "cross_section_pct_min": 0.90
      },
      "role": "hunt_core",
      "notes": "保守型（plan §5.3 噪声地板 500）：较高资金流地板 + 高分位双约束；只读本地镜像，陈旧→MISSING_DATA。",
      "display_order": 25,
      "enabled": true
    },
    {
      "strategy_code": "hidden_accumulation",
      "weight": 1.3,
      "params_override": {
        "amp_max": 0.026,
        "turnover_min": 0.024
      },
      "role": "hunt_core",
      "notes": "保守型：偏好低振幅、高换手、结构更干净的吸筹形态。",
      "display_order": 30,
      "enabled": true
    },
    {
      "strategy_code": "index_rebalance",
      "weight": 1.1,
      "params_override": {
        "rebalance_score_min": 0.60
      },
      "role": "hunt_support",
      "notes": "保守型：使用确定性月末成分 diff 事件，阈值高于激进组；无镜像事件时 NOT_TRIGGERED。",
      "display_order": 40,
      "enabled": true
    },
    {
      "strategy_code": "tail_execution_continuation",
      "weight": 1.0,
      "params_override": {
        "dev_vwap_min": 0.007,
        "tail_vol_threshold": 0.40
      },
      "role": "hunt_support",
      "notes": "保守型：只保留更强的尾盘执行残留，不抢弱尾盘。2026-05-08 Phase B-12：策略升级为盘中 14:50~14:55 专属窗口触发，meta.intraday_windows 覆盖本组 entry_time_window（09:45-14:40 外的 14:50~14:55 仍能对本策略派发 OPEN/ADD）；execute_in_daily_flow=False，daily 流程不再评估。",
      "display_order": 50,
      "enabled": true
    },
    {
      "strategy_code": "dragon_tiger",
      "weight": 0.9,
      "params_override": {
        "min_net_buy_m": 3800
      },
      "role": "hunt_support",
      "notes": "保守型：只做更强机构席位净买入。",
      "display_order": 60,
      "enabled": true
    },
    {
      "strategy_code": "sector_leader_diffusion",
      "weight": 0.8,
      "params_override": {
        "min_breadth": 0.25,
        "max_follower_ret": 0.045,
        "min_leader_strength": 0.20
      },
      "role": "hunt_support",
      "notes": "保守型：要求更明确的板块扩散与更低的补涨透支。",
      "display_order": 70,
      "enabled": true
    },
    {
      "strategy_code": "opening_auction_continuation",
      "weight": 0.5,
      "params_override": {
        "gap_min": 0.03,
        "gap_max": 0.06
      },
      "role": "hunt_support",
      "notes": "保守型：仅保留中等跳空且不过热的竞价承接。",
      "display_order": 80,
      "enabled": true
    },
    {
      "strategy_code": "false_breakout_trap",
      "weight": 1.0,
      "params_override": {
        "rsi_overbought": 77,
        "hhv_break_ratio": 1.005
      },
      "role": "avoid_guard",
      "notes": "保守型：更早识别过热假突破。",
      "display_order": 90,
      "enabled": true
    },
    {
      "strategy_code": "high_distribution_divergence",
      "weight": 1.0,
      "params_override": {
        "ret_20_min": 0.22
      },
      "role": "avoid_guard",
      "notes": "保守型：提前识别高位派发与量价背离。",
      "display_order": 100,
      "enabled": true
    },
    {
      "strategy_code": "crowded_momentum_terminal",
      "weight": 1.0,
      "params_override": {
        "rsi_overbought": 72,
        "crowding_score_max": 0.76
      },
      "role": "avoid_guard",
      "notes": "保守型：更早切换到防守状态。",
      "display_order": 110,
      "enabled": true
    },
    {
      "strategy_code": "machine_oscillation_harvest",
      "weight": 1.0,
      "params_override": {
        "amp_max": 0.023,
        "high_turnover_min": 0.045
      },
      "role": "avoid_guard",
      "notes": "保守型：提高对震荡收割日的敏感度。",
      "display_order": 120,
      "enabled": true
    },
    {
      "strategy_code": "regulatory_risk_suppression",
      "weight": 1.0,
      "params_override": {
        "event_score_max": -0.30,
        "risk_flag_block": true
      },
      "role": "avoid_guard",
      "notes": "保守型：更早拦截负面监管与风险事件。",
      "display_order": 130,
      "enabled": true
    }
  ]
}
```

---

## 六、接口入参使用时的注意事项

### 1. 路由与请求体

创建接口定义在：`POST /strategy-groups`

服务端请求体 schema 为：

- `StrategyGroupCreatePayload`
- 成员项为 `MemberInput`

### 2. 当前创建接口的关键校验

#### `weight_mode` 仅支持两种

- `triggered_relative`
- `absolute_contribution`

#### `action_policy` 阈值关系必须满足

- `open_threshold`、`add_threshold`、`reduce_threshold`、`exit_threshold` 必须在 `0~1`
- `add_threshold >= open_threshold`
- `reduce_threshold < open_threshold`
- `exit_threshold <= reduce_threshold`
- `reduce_fraction` 必须在 `0~1` 开区间内
- `min_triggered_hunts_for_open` / `min_triggered_hunts_for_add` 必须为 `>= 1` 的整数（Phase B-13；默认 1 保持历史行为，>=
  2 强制多信号共振后才允许 OPEN / ADD，是差距报告 2.3 "单 hunt 触发陷阱"的止血点；门槛不影响 REDUCE / EXIT）

#### 成员策略必须满足

- 只能添加 enabled 策略
- 同一策略在同一组内不可重复添加
- `params_override` 只能覆盖该策略 `default_params` 里已有的键，并且类型必须兼容

### 3. 为什么推荐 JSON 里不带 `id`、`created_at`、`updated_at`

因为这些字段属于详情返回结构，不属于创建请求体。

创建时应传的是：

- 组级参数
- `members` 列表

而不是 `StrategyGroupDetailDTO` 的完整返回内容。

---

## 七、如何在两种推荐组之间选择

### 更适合使用激进组的阶段

- 主线清晰
- 题材持续性强
- 事件催化密集
- 盘面风险不高
- 允许更高换手和更高噪声

### 更适合使用保守组的阶段

- 市场弱势或震荡
- 板块轮动快
- 监管扰动多
- 更重视回撤控制
- 更不希望已有仓位长期暴露在风险信号下

---

## 八、后续可继续补强的方向

如果后续以下能力转为 enabled，可考虑纳入下一轮策略组升级：

- 高频报撤锁定（CancelRate）
- VPIN 流动性毒性
- 冲击扫单后中位价回补
- 流动性踩踏恢复 / 错杀狙击
- 盘中未完成执行跟随

这些能力更适合作为：

- 更高频的 Avoid 第一闸
- 更强的盘中执行型 Hunt
- 更贴近文档原始设计的实时组合层

但在当前版本里，推荐组仍应严格基于现有 enabled 策略构建。
