# Paper Trading Pending-Cancel Guard Design

**日期**: 2026-04-10  
**范围**: 模拟交易盘中执行层止血修复  
**状态**: 已批准，待转 implementation plan

---

## 1. 背景

在 2026-04-10 的盘中模拟交易中，系统在 **13:53:51** 之后仍持续产出 `open/add/exit` 决策，但没有继续生成新的有效买卖单。

排查证据表明：

1. 系统并未完全停摆，`decision_snapshots` 一直持续到 15:00；
2. `600295/000776/600030/600262` 的 `exit` 未落单，直接原因是当日买入触发 T+1，`sellable_qty = 0`；
3. `000402/000534` 在 13:39~13:53 之间持续生成买单，并最终在收盘后统一被对账为 `pending_cancel`；
4. 这些 `pending_cancel` 买单的总委托金额约为 **482,498.00**，与会话 `current_cash = 482,873.97` 几乎相等；
5. `reconcile_orders()` 当前不会对账 `pending_cancel`；
6. 盘中执行层也没有阻止同一标的在已有未终态买单时继续重复下单。

因此，这次修复先聚焦执行层止血：避免重复堆单、让 `pending_cancel` 能在盘中被持续对账，并为后续分析保留足够日志。

---

## 2. 目标

本次修复目标：

1. 将 `pending_cancel` 视为需要持续追踪的未终态订单；
2. 防止同一 `session + symbol` 在已有未终态买单时再次产生新的 `open/add` 买单；
3. 将盘中资金读取放到订单对账之后，减少“状态未刷新就算资金”的错误窗口；
4. 增加最小必要日志，直接暴露盘中跳过原因。

---

## 3. 非目标

本次不处理以下问题：

1. 不优化全市场扫描性能；
2. 不改造 AkShare / PyTDX / bridge 的主数据链路；
3. 不新增前端展示或后台任务；
4. 不做大规模服务拆分或重构；
5. 不引入新的数据库表。

性能优化将在后续单独阶段处理。

---

## 4. 现状问题

### 4.1 `pending_cancel` 没被当成盘中需要持续对账的订单

`app/services/paper_trading_service.py` 中 `reconcile_orders()` 目前仅对账：

- `pending`
- `submitted`
- `partially_filled`
- `pending_new`

未包含 `pending_cancel`。

这会导致：

1. 订单进入 `pending_cancel` 后，盘中不再主动查询其最新状态；
2. 本地库直到日终 `execute_daily()` 或其他后续路径才可能统一回写；
3. 盘中执行层长时间基于过期订单状态做决策。

### 4.2 同一标的允许重复买入堆单

`paper_trading_intraday.py` 中，`add_signals` 和 `open_signals` 在正式下单前没有检查：

- 当前 symbol 是否已经存在未终态 `buy` 订单。

这会导致在信号持续为 `open` 的情况下，同一标的每个分钟槽都可能继续尝试下单。

### 4.3 盘中资金读取顺序不安全

当前盘中流程是：

1. 先 `get_account_snapshot()` 读取 `available_cash`
2. 后续执行 `add/open`
3. 最后才 `reconcile_orders()`

这意味着资金计算发生在订单状态刷新之前，存在明显的状态滞后窗口。

### 4.4 缺少关键业务日志

当前系统在以下关键跳过点几乎没有日志：

- `qty <= 0`
- 同标的已有未终态买单
- 本轮未终态买单数量

导致问题复盘高度依赖 DB 反推。

---

## 5. 设计

### 5.1 未终态买单集合

本次引入统一语义：以下状态视为**未终态 buy 订单**：

- `submitted`
- `pending`
- `pending_new`
- `partially_filled`
- `pending_cancel`

其中：

- `pending_cancel` **不代表成交成功**；
- 但它代表订单仍未完全释放资源，因此必须继续参与盘中保护逻辑。

### 5.2 订单对账改动

修改 `reconcile_orders()`：

1. 将 `pending_cancel` 纳入待对账状态集合；
2. 保持现有的桥侧查询与状态更新逻辑不变；
3. 不改变终态判定规则；
4. 不新增额外对账入口，继续复用现有服务方法。

这样做的目的，是让盘中 tick 也能持续追踪 `pending_cancel` 的后续变化，而不是等到日终统一落库。

### 5.3 同标的重复买入保护

在盘中 `add_signals` 与 `open_signals` 下单前，增加保护规则：

> 若当前 `session + symbol` 已存在未终态 `buy` 订单，则跳过新的买单尝试。

规则要求：

1. `add` 和 `open` 均生效；
2. 仅影响同一 symbol，不阻断其他 symbol 的执行；
3. 跳过时记录日志，说明 symbol、已有订单数量和状态集合；
4. 仍允许该 symbol 在其未终态订单转为终态后再次进入后续分钟槽评估。

### 5.4 盘中执行顺序调整

调整盘中 tick 顺序为：

1. 加载本地持仓与信号；
2. **先执行 `reconcile_orders(session_id)`**；
3. 再调用 bridge 账户快照读取 `available_cash`；
4. 再处理 `add_signals` 与 `open_signals`；
5. 最后执行原有的 `sync_positions(session_id)` 与收尾提交。

这样可以把资金计算建立在更接近真实订单状态的基础上。

### 5.5 最小可观测性

增加以下业务日志：

1. **tick 级摘要日志**
    - session_id
    - tick_time
    - 未终态 buy 单数量

2. **symbol 级跳过日志：已有未终态买单**
    - session_id
    - symbol
    - pending order count
    - pending statuses

3. **symbol 级跳过日志：`qty <= 0`**
    - session_id
    - symbol
    - price
    - available_cash
    - max_by_pct
    - max_by_cash
    - qty

日志级别使用 `INFO` 或 `WARNING`，不新增日志系统配置。

---

## 6. 影响文件

### 6.1 `app/services/paper_trading_service.py`

责任：

1. 扩展 `reconcile_orders()` 的待对账状态集合；
2. 如有必要，增加一个最小辅助函数，用于查询同 symbol 未终态 buy 单；
3. 保持 `_place_buy_order()` 的提交流程不做行为扩张，仅配合执行层保护使用。

### 6.2 `app/services/paper_trading_intraday.py`

责任：

1. 调整盘中顺序，先对账再读取资金；
2. 在 `add_signals` / `open_signals` 里增加同标的重复买入保护；
3. 追加最小可观测性日志。

---

## 7. 数据与控制流变化

### 7.1 修复前

1. 盘中生成 `add/open` 信号
2. 先读账户 `available_cash`
3. 即使同标的已有 `pending_cancel` 买单，仍继续尝试买入
4. 本地对 `pending_cancel` 不做盘中对账
5. 订单状态与资金口径持续滞后

### 7.2 修复后

1. 盘中生成 `add/open` 信号
2. 先对账所有未终态订单（含 `pending_cancel`）
3. 再读账户 `available_cash`
4. 若某 symbol 已有未终态 buy 单，则跳过新买单
5. 若 `qty <= 0`，输出结构化日志
6. 仅对满足条件的 symbol 继续下单

---

## 8. 风险与约束

### 8.1 风险

1. 若 broker 长时间保持 `pending_cancel` 不终态，某些 symbol 会持续被保护逻辑跳过；
2. 若桥侧状态口径异常，本地仍可能出现资金与订单状态不同步；
3. 增加日志后，盘中输出会稍多，但仍在可控范围内。

### 8.2 约束

1. 必须保持现有 session / trade / position 表结构不变；
2. 必须尽量缩小改动面；
3. 不引入新依赖；
4. 不引入新后台线程或新调度器。

---

## 9. 验收标准

修复完成后应满足：

1. `pending_cancel` 会被盘中 `reconcile_orders()` 持续查询；
2. 同一 symbol 在已有未终态 `buy` 订单时，不会继续生成新的本地 `buy` trade；
3. 盘中 `available_cash` 读取发生在订单状态刷新之后；
4. 日志中能直接区分：
    - 因已有未终态买单而跳过
    - 因 `qty <= 0` 而跳过
5. 本次修复不改变 UI、不改变日终快照结构、不引入性能链路改造。

---

## 10. 后续阶段（不在本次实现）

下一阶段可单独规划：

1. coarse candidate 缓存；
2. 盘中主链路去 AkShare 化；
3. 候选评估并发/分层筛选；
4. 盘中账户快照落库。

这些内容不并入本次止血修复，以确保本轮实现最小、可控、可快速验证。
