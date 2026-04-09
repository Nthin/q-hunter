# Broker Rejection Classification Design

## 背景

当前模拟交易在下单失败后的处理，主要依赖 `submission_status`、`order_status` 和少量自由文本原因进行分支判断。这个模型能处理最表层的成功/失败，但不能稳定回答一个更本质的问题：**在收到某类拒单后，系统后续还应不应该继续生成委托单，以及应采取什么动作。**

近期线上出现的“仓位不足后仍持续生成卖出委托”问题，暴露出的不是单一补丁点，而是缺少一层统一的“执行结果分类与后续动作判定”。如果继续围绕单个错误文本加条件，后续遇到“资金不足”“非交易时间”“限频”“网络异常”“临时券商拒绝”等情况时，仍会重复出现同类问题。

## 目标

引入一层轻量、结构化、可扩展的执行结果分类设计，使系统能基于桥接返回的稳定字段，而不是自由文本，来决定后续动作。

本设计的目标分三层：

1. **结构化贯通**：把 bridge / broker 返回的关键字段稳定带到服务层、持久化层、API 和前端展示层。
2. **统一分类**：将原始返回映射为统一的业务类别，如 `position_insufficient`、`funds_insufficient`、`network_error`。
3. **动作驱动**：让 intraday / service 逻辑根据分类选择后续动作，如阻断、延迟重试、立即重试、仅展示。

## 非目标

本轮设计不包含以下内容：

- 不试图一次性重构所有订单生命周期处理逻辑。
- 不要求立即替换所有现有字符串 reason 判断。
- 不要求桥接层立刻补齐所有券商特定错误码语义。
- 不要求本轮解决 broker 可卖量 / sellable volume 的完整建模问题。

## 当前系统现状

### 已有稳定字段

从当前代码链路看，以下字段已经具备一定稳定性，适合作为分类输入：

- `submission_status`
- `order_status`
- `ord_rej_reason`
- `ord_rej_reason_detail`
- 同步调用层 `error_code`（若 bridge/SDK 能稳定提供）

### 当前处理方式

当前系统主要在 `bridge_adapter.py` 和 `paper_trading_service.py` 中做状态分支：

- `accepted`
- `broker_rejected`
- `rejected`
- `bridge_error`
- `price_rejected`

这个层级更像“接口返回状态”，还不是“业务动作分类”。因此同样是 broker 拒单，系统无法区分它到底是：

- 可重试的临时错误
- 不应再重试的结构性错误
- 应改用其他方式的场景
- 仅需向用户展示的非致命信息

## 设计原则

### 1. 优先依赖结构化字段，不依赖自由文本

`ord_rej_reason_detail` 或其他错误文本仅适合：

- 前端展示
- 观察与排障
- 未知错误的兜底分类

核心业务判断优先依赖：

- 数值型状态码
- 枚举状态
- 已知 reject reason code

### 2. 分类与动作解耦

“这是什么错误”与“收到后怎么做”应分离。

例如：

- `position_insufficient` 是**分类**
- `block_symbol_today` 是**动作**

这样未来可按不同执行路径（intraday / daily / 手动补单）对同一分类配置不同动作，而不必重复判断底层错误来源。

### 3. bridge 负责透传，service 负责业务解释

桥接层的职责应保持收敛：

- 把 SDK / terminal 的结构化返回尽可能完整、稳定地透传出来

业务层的职责才是：

- 把这些原始字段归一化成业务分类
- 决定后续动作

### 4. 先增加可观测性，再替换决策逻辑

本设计不建议一步到位重写所有逻辑，而应先完成：

1. 结构化字段贯通
2. 分类器落地
3. API/前端可见

然后再在 intraday 等路径中逐步替换现有的 patch 逻辑。

## 核心模型

### 原始执行结果字段

建议统一保留以下原始信息：

- `submission_status`
- `order_status`
- `error_code`
- `ord_rej_reason`
- `ord_rej_reason_detail`
- `raw_error_message`

这些字段应作为 trade.extra 的原始审计信息存在，避免后续只能依赖已归一化结果回推。

### 归一化错误类别

建议引入统一类别枚举，初始最小集合如下：

- `position_insufficient`
- `funds_insufficient`
- `price_invalid`
- `non_trading_time`
- `rate_limited`
- `network_error`
- `bridge_error`
- `temporary_broker_reject`
- `unknown_broker_reject`
- `no_error`

这些类别不要求一开始全部命中，但应保留扩展空间。

### 建议动作

建议动作枚举初始定义如下：

- `block_symbol_today`
- `retry_later`
- `retry_immediately`
- `display_only`
- `alert_and_stop`
- `no_action`

映射示例：

- `position_insufficient -> block_symbol_today`
- `funds_insufficient -> display_only` 或按策略场景决定是否阻断买入
- `network_error -> retry_later`
- `rate_limited -> retry_later`
- `price_invalid -> display_only`
- `unknown_broker_reject -> display_only`

## 文件与职责落点

### `app/services/bridge_adapter.py`

职责：

- 保持对 `submission_status`、`order_status`、`ord_rej_reason`、`ord_rej_reason_detail`、`error_code` 的透传
- 不在此处决定业务动作

### `app/services/paper_trading_service.py`

职责：

- 新增统一分类 helper
- 将原始返回映射为：
  - `rejection_category`
  - `recommended_action`
- 写入 `trade.extra`

这是最核心的业务解释层。

### `app/services/paper_trading_intraday.py`

职责：

- 基于分类后的 `recommended_action` 决定是否继续尝试下单
- 逐步替换当前依赖自由文本的临时判断

例如：

- `block_symbol_today`：同 session + trade_date + symbol 下停止继续卖出
- `retry_later`：本 tick 跳过，后续 tick 可重试

### `app/api/paper_trading.py`

职责：

- 把结构化分类与建议动作带给前端
- 保留原始 reason/detail 供可读展示

### `app/static/app.js`

职责：

- 优先显示结构化结果的人类可读文案
- 保留原始 reason/detail 作为次级说明

## 分阶段实施建议

### Phase 1：结构化字段贯通与可观测性

目标：不改核心交易行为，只补足结构化字段的持久化、API 返回和前端展示。

产出：

- trade.extra 中稳定写入原始结构化字段
- API 返回 `rejection_category`、`recommended_action`、原始原因
- 前端可见这些字段

收益：

- 先获得真实线上数据分布
- 避免在观察盲区内直接重写业务逻辑

### Phase 2：intraday 接入分类驱动动作

目标：让盘中执行不再直接依赖 patch 式文本判断。

初始优先接入：

- `position_insufficient -> block_symbol_today`
- `network_error / rate_limited -> retry_later`

收益：

- 直接解决“仓位不足仍重复卖出”这类问题
- 保持动作逻辑统一

### Phase 3：逐步替换散落分支

目标：把现有 scattered 的 reason 文本匹配和特殊状态分支，逐步替换成统一分类驱动。

包括但不限于：

- buy 路径
- intraday add/reduce/exit
- bridge_error 特殊重试逻辑

## 风险与取舍

### 1. 官方/桥接枚举未必完整

即使当前能拿到 `ord_rej_reason`，也可能存在：

- 某些券商未返回稳定 code
- 只给 detail 文本
- bridge 当前未统一 error_code

因此分类器必须支持：

- 结构化优先
- 文本兜底
- 未知类别保守处理

### 2. 不能一开始就把未知错误映射为强阻断

如果未知错误全部强阻断，可能造成误伤；如果全部允许重试，又可能制造噪音。

因此建议：

- `unknown_broker_reject -> display_only`
- 通过线上真实数据观察后，再决定是否升级动作

### 3. broker 可卖量问题仍是独立主题

即便有了结构化错误分类，broker 的 `sellable` / `available_volume` 口径仍值得后续接入。

但它解决的是“卖出前判断精度”问题；
本设计解决的是“收到执行反馈后，系统该如何一致地决策”问题。

两者相关，但不应混成一个改动。

## 验收标准

### Phase 1 验收标准

- trade 记录中能看到结构化原始字段
- API 返回 `rejection_category` 与 `recommended_action`
- 前端交易记录能展示类别和原始原因

### Phase 2 验收标准

- 当 broker 返回“持仓不足/可卖不足”类别时，后续 intraday tick 不再继续生成同标的卖出委托
- 当返回网络/限频类错误时，不会被错误地当作永久阻断

## 本轮建议执行边界

如果马上进入实现，推荐从 **Phase 1 + Phase 2 的最小组合** 开始：

1. 先打通结构化字段贯通
2. 在 intraday 只接入最明确的一条规则：
   - `position_insufficient -> block_symbol_today`

这样既不会继续停留在文本补丁层，也不会一次性重写所有下单决策逻辑。
