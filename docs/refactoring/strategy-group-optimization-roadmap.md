# 策略组能力下一步优化路线图

更新时间：2026-04-06

> 本文档聚焦 **strategy group / signal aggregator / group execution** 这一层的后续优化点。
> 范围限定为：**暂不考虑 tick / L2 数据缺失问题**，只讨论在现有日线、分钟线、事件、北向、龙虎榜、板块等已接入能力之上，怎样让策略组配置更精准、更好用、更接近“可研究、可调优、可复用”的实盘系统。

---

## 一、背景：当前策略组为什么还不够“精准”

当前系统已经具备：

- enabled 策略可加入策略组
- 策略组支持 `weight / signal_threshold / avoid_policy / max_positions / max_position_pct / cooldown_days`
- Avoid 优先、Hunt 加权聚合
- 可直接创建策略组并用于回测/模拟盘

但从“策略研究”和“组合调优”的角度看，当前仍有几个明显边界：

1. **策略组不能覆盖单策略参数**
   - 当前只存在策略注册表里的 `default_params`
   - 策略组层没有 `params_override`
   - 结果：同一个策略在不同策略组中，无法用不同参数表达不同风格

2. **权重只在多个 Hunt 同时触发时才真正体现差异**
   - 聚合逻辑：`norm_score = sum(score_i * weight_i) / sum(triggered_weight)`
   - 当只有一个 Hunt 触发时，权重会被分子/分母抵消
   - 结果：权重更像“多信号共振时的话语权”，不是“单策略重要性”的完整表达

3. **Hunt 目前是单一开仓阈值模型**
   - 只有 `signal_threshold`
   - 没有 `open / add / reduce / exit` 多阈值
   - 结果：策略组动作层不够细，难以把“弱开仓 / 强加仓 / 走弱减仓”表达清楚

4. **Avoid 当前只有硬阻断语义**
   - `block_only` 或 `force_exit`
   - 没有“降权”“减仓”“只禁止追涨”“只禁止开新仓但允许补仓”等中间层
   - 结果：风控表达偏硬，不够精细

5. **策略组缺少研究型元信息与实验能力**
   - 没有模板、版本、标签、参数说明、变更记录、适用市场状态
   - 结果：难以系统迭代，而不是一次性拍脑袋建组

---

## 二、优化总览（按优先级排序）

| 优先级 | 优化项 | 价值 | 改动范围 | 结论 |
|---|---|---|---|---|
| P0 | 策略组支持 `params_override` | 极高 | schema + model + service + runtime | 建议优先做 |
| P0 | 聚合器支持“单策略权重生效模式” | 极高 | aggregator + group config | 建议优先做 |
| P0 | 动作阈值拆分（open/add/reduce/exit） | 高 | group config + execution | 建议优先做 |
| P1 | Avoid 支持软阻断/降仓模式 | 高 | aggregator + execution | 建议第二批做 |
| P1 | 成员级别仓位与持有规则 | 高 | member config + execution | 建议第二批做 |
| P1 | 策略组模板/版本化/克隆能力 | 中高 | DB + API + UI | 建议第二批做 |
| P1 | selection_filters 结构化增强 | 中高 | schema + runtime | 建议第二批做 |
| P2 | 市场状态/风格切换型策略组 | 中高 | regime layer + routing | 建议第三批做 |
| P2 | 组合级评分解释与归因快照 | 中 | snapshot + UI | 建议第三批做 |
| P2 | 自动调参与对比试验框架 | 中 | backtest + metadata | 建议第三批做 |

---

## 三、P0：必须优先做的优化

### P0 开发任务拆解（本轮已编码实现）

#### P0-1 `params_override`

- [x] `StrategyGroupMember` 新增 `params_override` 持久化字段
- [x] 成员 DTO / create / add / update payload 支持 `params_override`
- [x] service 层校验 override key 必须属于策略 `default_params`
- [x] 回测运行时把 `meta.default_params + member.params_override` 合并为 `effective_params`
- [x] 模拟盘运行时把 `meta.default_params + member.params_override` 合并为 `effective_params`
- [x] group snapshot / strategy fingerprint 记录成员级参数覆盖
- [x] 前端创建向导支持按成员填写参数覆盖

#### P0-2 `weight_mode`

- [x] `StrategyGroup` 新增 `weight_mode` 字段
- [x] create / update / detail DTO 支持 `weight_mode`
- [x] service 层校验 `weight_mode` 合法性
- [x] 聚合器支持 `triggered_relative`（兼容旧行为）
- [x] 聚合器支持 `absolute_contribution`（单策略权重也可影响综合分）
- [x] decision snapshot detail 记录 `weight_mode`
- [x] 前端创建向导支持选择加权模式

#### P0-3 多动作阈值

- [x] 复用现有 `action_policy`，定义 `open_threshold / add_threshold / reduce_threshold / exit_threshold / reduce_fraction`
- [x] service 层校验阈值区间与关系（如 `add_threshold >= open_threshold`）
- [x] 聚合器根据 `has_position` 产出 `OPEN / ADD / REDUCE / EXIT / HOLD`
- [x] 回测执行链路接入 `ADD / REDUCE`
- [x] 模拟盘执行链路接入 `ADD / REDUCE`
- [x] group snapshot / decision detail 记录动作阈值
- [x] 前端创建向导支持配置加仓/减仓/退出阈值

#### 兼容性任务

- [x] `init_db()` 为老库补 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`
- [x] 旧策略组在未配置新字段时保持兼容默认行为

### 1. 策略组支持 `params_override`

### 现状问题

- 当前策略参数来自注册表 `default_params`
- 策略组成员只有：`strategy_code / weight / role / notes / display_order / enabled`
- 同一策略在不同组内无法差异化配置

例如：

- `tail_execution_continuation` 在进攻组里可能希望 `tail_vol_threshold` 更低一点，扩大信号覆盖
- 在稳健组里则希望 `dev_vwap_min` 更高一点，只保留更强尾盘资金痕迹

当前做不到。

### 建议方案

在 `StrategyGroupMember` 或成员 schema 中新增：

```json
{
  "params_override": {
    "tail_vol_threshold": 0.40,
    "dev_vwap_min": 0.007
  }
}
```

### 推荐实现方式

优先推荐挂在 **成员级**，不是组级：

- `StrategyGroupMember.params_override: JSON`
- 回测/模拟盘在构造 `StrategyContext` 时，使用：
  - `effective_params = meta.default_params + member.params_override + runtime_context_params`

### 预期收益

1. 同一策略可服务于不同风格策略组
2. 策略组优化不再只靠“选不选、给多大 weight”
3. 回测结果更有研究价值

### 优先级判断

**P0，最优先。** 这是把“策略组”从简单容器升级为真正配置层的关键一步。

---

### 2. 聚合器支持“单策略权重生效模式”

### 现状问题

当前聚合逻辑是：

```python
weighted_sum = sum(score_i * weight_i)
norm_score = weighted_sum / sum(triggered_weights)
```

这意味着：

- 只有一个 Hunt 触发时，`weight` 被抵消
- `weight` 只在多个 Hunt 同时触发时，影响最终分数的相对话语权

这在数学上成立，但在产品表达上有局限：

> 用户会直觉认为“核心策略权重大，应该单独触发时也更容易通过阈值”，而当前不是这样。

### 建议方案

新增可配置的 **weight_mode**：

#### 模式 A：`triggered_relative`（保留当前）

- 语义：权重仅影响多个触发信号之间的相对话语权

#### 模式 B：`absolute_contribution`

- 语义：权重直接影响策略对最终分的贡献
- 例如：

```python
norm_score = sum(score_i * weight_i) / sum(all_enabled_hunt_weights)
```

这样单策略触发时，权重也会影响最终分值

#### 模式 C：`base_plus_bonus`

- 基础分来自单策略自身分数
- 多策略共振时，再按权重追加 bonus
- 更符合“单策略有效，多策略更强”的直觉

### 推荐结论

建议先做两种即可：

- `triggered_relative`（兼容当前）
- `absolute_contribution`（更适合组合研究）

### 预期收益

1. 权重语义更完整
2. 策略组可以区分“核心策略驱动型”与“多策略共振型”
3. 用户不再误解“我设了高权重为什么单独触发没效果”

### 优先级判断

**P0。** 这是策略组评分层最需要修正的点之一。

---

### 3. 动作阈值拆分：从单阈值升级为多阈值

### 现状问题

当前只有：

- `signal_threshold`

达到就 `OPEN`，不达就 `HOLD`。

但现实策略组不止一种动作：

- 初次开仓
- 已有仓位时加仓
- 信号变弱时减仓
- 风险恶化时退出

### 建议方案

新增：

```json
{
  "action_policy": {
    "open_threshold": 0.58,
    "add_threshold": 0.72,
    "reduce_threshold": 0.35,
    "exit_threshold": 0.20
  }
}
```

### 推荐语义

- `open_threshold`：无仓位时开仓阈值
- `add_threshold`：已有仓位时继续加仓阈值
- `reduce_threshold`：已持仓但分数走弱，触发减仓
- `exit_threshold`：已持仓且信号极弱，触发退出

### 预期收益

1. 同样一个策略组，可以表达“轻开重加”的节奏
2. 不再只能靠 `max_position_pct` 硬限制仓位
3. 更接近真实交易执行层

### 优先级判断

**P0。** 不做这个，策略组仍偏“信号筛选器”，不是完整动作引擎。

---

## 四、P1：第二批非常值得做的优化

### 4. Avoid 支持软阻断 / 降仓 / 罚分模式

### 现状问题

当前 Avoid 只有：

- `block_only`
- `force_exit`

表达过于粗糙。

### 建议新增模式

```json
{
  "avoid_policy": "soft_penalty",
  "avoid_penalty": {
    "score_multiplier": 0.7,
    "max_position_pct_multiplier": 0.5
  }
}
```

可支持：

- `soft_penalty`：不是直接阻断，而是降低 Hunt 综合分
- `reduce_only`：允许减仓/退出，不允许新开仓
- `block_chasing_only`：禁止追涨型开仓，但允许低位回踩型策略继续评估
- `de_risk_mode`：把 `max_position_pct`、`max_positions` 自动收紧

### 为什么重要

有些 Avoid 信号并不是“这个票绝对不能碰”，而是“现在不适合激进做”。

### 优先级判断

**P1。** 不是必须第一天做，但很能提升实用性。

---

### 5. 成员级别仓位与持有规则

### 现状问题

当前仓位规则主要在组级：

- `max_positions`
- `max_position_pct`
- `cooldown_days`

但不同策略天然应该配不同风控：

- `announcement_event` 应该更短持有、更快止盈
- `hidden_accumulation` 应该允许更长持有
- `opening_auction_continuation` 不适合高仓位隔夜拖太久

### 建议方案

成员级新增：

```json
{
  "position_policy": {
    "base_position_pct": 0.05,
    "max_position_pct": 0.12,
    "max_holding_days": 5,
    "min_holding_days": 1,
    "cooldown_days": 2
  }
}
```

### 预期收益

1. 同一个组里可以共存“快策略”和“慢策略”
2. 避免所有成员都套同一套交易节奏
3. 回测结果更真实

### 优先级判断

**P1。** 非常值得做，尤其适合后续实盘化。

---

### 6. 策略组模板、版本化、克隆与实验标签

### 现状问题

当前策略组更像数据库对象，不像“研究资产”。

缺少：

- 模板能力
- 版本号
- 父子派生关系
- 调优备注
- 市场环境标签

### 建议方案

组级新增字段：

- `template_key`
- `version`
- `parent_group_id`
- `experiment_tag`
- `market_regime_tags`
- `changelog`

### 预期收益

1. 可以从“均衡型主策略组 v1”派生出 v2 / v3
2. 回测结果能和版本绑定
3. 避免手工记忆“这组和那组差在哪”

### 优先级判断

**P1。** 对持续研究和迭代非常重要。

---

### 7. `selection_filters` 结构化增强

### 现状问题

当前 `selection_filters` 是自由 JSON，灵活但约束弱。

容易出现：

- 字段名不统一
- 语义不清晰
- 前后端/回测/模拟盘解释不一致

### 建议方案

把常用筛选项结构化：

```json
{
  "selection_filters": {
    "exclude_st": true,
    "exclude_new_listing_days_lt": 90,
    "market_cap": {"min": 80, "max": 800},
    "turnover_rate": {"min": 0.015},
    "exclude_boards": ["科创板", "北交所"],
    "industry_whitelist": [],
    "industry_blacklist": [],
    "price": {"min": 5, "max": 80}
  }
}
```

### 预期收益

1. 更利于前端表单化配置
2. 更利于回测与模拟盘统一解释
3. 更利于后续做模板和参数扫描

### 优先级判断

**P1。** 属于配置层工程化完善。

---

## 五、P2：第三批可拉开产品差距的优化

### 8. 市场状态 / 风格切换型策略组

### 核心想法

不是始终运行同一个固定组，而是根据市场状态自动切换：

- 趋势市：偏 `tail_execution_continuation + northbound_flow + sector_leader_diffusion`
- 事件市：偏 `announcement_event + dragon_tiger`
- 弱势震荡市：偏 `hidden_accumulation`，降低追涨策略比重

### 建议方案

新增一个 **regime router**：

- 输入：市场宽度、指数趋势、情绪温度、涨停溢价、连板高度等日频/分钟级指标
- 输出：当前激活哪一个策略组模板

### 价值

把“一个固定策略组”升级成“按市场切换策略包”。

### 优先级判断

**P2。** 价值高，但依赖前面基础能力先稳住。

---

### 9. 组合级评分解释与归因快照

### 现状问题

虽然已有 `DecisionSnapshot` 一类记录，但从策略组研究角度仍不够解释化。

建议增加：

- 哪些 Hunt 贡献了多少分
- 哪些 Avoid 导致阻断
- 为什么本次是 `OPEN` 而不是 `HOLD`
- 哪个成员参数 override 生效了

### 建议输出结构

```json
{
  "score_breakdown": [
    {"strategy_code": "tail_execution_continuation", "raw_score": 0.82, "weight": 1.6, "contribution": 0.31},
    {"strategy_code": "announcement_event", "raw_score": 0.66, "weight": 1.3, "contribution": 0.22}
  ],
  "avoid_hits": ["false_breakout_trap"],
  "verdict_reason": "..."
}
```

### 优先级判断

**P2。** 对研究、复盘、产品可解释性都很有帮助。

---

### 10. 自动调参与对比试验框架

### 核心想法

当有了 `params_override`、结构化 filters、版本化之后，就可以支持：

- 批量生成策略组变体
- 自动回测
- 对比收益、回撤、胜率、换手、持仓集中度

### 推荐最小可行版本

- 给定一个基础策略组
- 枚举少量参数组合
- 自动创建临时组并跑回测
- 输出排行榜

### 优先级判断

**P2。** 不属于最先落地，但这是让系统从“能用”变成“能持续优化”的关键。

---

## 六、建议新增的数据模型字段

以下字段不一定一次性全部落地，但建议作为下一阶段设计输入。

### 组级建议新增

| 字段 | 类型 | 说明 |
|---|---|---|
| `weight_mode` | string | `triggered_relative / absolute_contribution / base_plus_bonus` |
| `open_threshold` | float | 开仓阈值 |
| `add_threshold` | float | 加仓阈值 |
| `reduce_threshold` | float | 减仓阈值 |
| `exit_threshold` | float | 退出阈值 |
| `avoid_penalty` | json | Avoid 软阻断配置 |
| `template_key` | string | 模板标识 |
| `version` | string | 版本号 |
| `parent_group_id` | int | 派生来源 |
| `experiment_tag` | string | 实验标签 |
| `market_regime_tags` | json | 适用市场状态标签 |
| `changelog` | json/text | 变更记录 |

### 成员级建议新增

| 字段 | 类型 | 说明 |
|---|---|---|
| `params_override` | json | 单策略参数覆盖 |
| `position_policy` | json | 成员级仓位规则 |
| `holding_policy` | json | 成员级持有/止盈/止损规则 |
| `priority` | int | 多成员冲突时的优先级 |
| `entry_tags` | json | 适用场景标签 |
| `disabled_reason` | string | 临时关闭原因 |

---

## 七、建议实施顺序

### Phase A：把策略组从“容器”升级成“配置层”

1. `params_override`
2. `weight_mode`
3. 多动作阈值（`open/add/reduce/exit`）

### Phase B：把策略组从“配置层”升级成“交易层”

4. Avoid 软阻断 / 降仓模式
5. 成员级仓位与持有规则
6. `selection_filters` 结构化增强

### Phase C：把策略组从“交易层”升级成“研究资产”

7. 模板/版本/克隆/实验标签
8. 评分归因快照
9. 自动调参与批量对比

### Phase D：把策略组从“研究资产”升级成“自适应系统”

10. 市场状态路由
11. 多策略组自动切换

---

## 八、我的结论：最值得先做的 3 个点

如果只允许先做 3 项，我建议优先级固定为：

### 1）`params_override`

原因：不做这个，策略组仍然只能调“成员选择 + 权重 + 阈值”，研究空间太窄。

### 2）`weight_mode`

原因：可以直接修复“高权重单策略触发却没有更强表达力”的产品缺口。

### 3）多动作阈值

原因：可以把策略组从 `OPEN/HOLD` 单一开关升级为真正的执行引擎。

---

## 九、补充说明

本文档刻意 **不讨论 tick/L2 缺失问题**，因为那是数据基础设施层问题；而这里聚焦的是：

> 即便不新增 tick/L2，只基于当前已可用的数据与 enabled 策略，策略组这一层仍然有大量“产品/配置/执行模型”可以优化。

这些优化一旦补齐，现有策略组会比现在更：

- 精准
- 可解释
- 可回测调优
- 可做风格分层
- 可持续迭代

这才是系统下一步最有 ROI 的方向。
