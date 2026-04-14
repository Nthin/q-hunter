# Paper Trading Pending-Cancel Guard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:
> executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复盘中执行层对 `pending_cancel` 的错误处理，阻止同标的重复买入堆单，并补充最小必要日志，避免再次出现“仍在评估但不再下单”的假死现象。

**Architecture:** 保持改动集中在 `paper_trading_service.py` 和 `paper_trading_intraday.py`
两个现有文件中，不引入新表、不新增后台任务。通过统一“未终态 buy 订单”语义、前置盘中对账、增加同标的重复买入保护和最小日志，把本次故障链拆断在执行层。

**Tech Stack:** Python 3.13、FastAPI、SQLAlchemy、TimescaleDB、现有 gmtrade bridge 集成

---

## 文件结构

- Modify: `app/services/paper_trading_service.py`
    - 扩展 `reconcile_orders()` 的待对账状态集合
    - 增加最小辅助函数，统一查询某个 `session + symbol` 的未终态 buy 单
    - 复用现有 `_counts_as_effective_order()` 语义，但新增执行层保护所需的未终态判断入口

- Modify: `app/services/paper_trading_intraday.py`
    - 调整盘中执行顺序：先对账，再读取资金，再处理 `add/open`
    - 在 `add_signals` / `open_signals` 下单前做重复买入保护
    - 补充盘中摘要日志和关键跳过原因日志

- Verify only: `docs/superpowers/specs/2026-04-10-paper-trading-pending-cancel-guard-design.md`
    - 对照 spec，确保 plan 覆盖所有批准范围

> 备注：仓库当前无自动化测试体系，且本次需求未要求新增测试文件。本计划采用 **LSP diagnostics + 代码对照验证**
> 作为完成校验方式，不新增测试文件、不运行测试命令。

---

### Task 1: 统一未终态 buy 订单语义

**Files:**

- Modify: `app/services/paper_trading_service.py:1386-1453`
- Modify: `app/services/paper_trading_service.py:1820-1947`

- [ ] **Step 1: 在 service 层增加未终态 buy 状态常量与查询辅助函数**

在 `app/services/paper_trading_service.py` 中、`reconcile_orders()` 上方增加统一状态定义与查询辅助函数，避免在 intraday
文件里重复写状态列表。

```python
_OPEN_BUY_ORDER_STATUSES = (
    "submitted",
    "pending",
    "pending_new",
    "partially_filled",
    "pending_cancel",
)


def _is_open_buy_order_status(status: str | None) -> bool:
    return str(status or "") in _OPEN_BUY_ORDER_STATUSES


def _is_open_buy_trade(trade: PaperTrade) -> bool:
    return trade.direction == "buy" and _is_open_buy_order_status(trade.order_status)
```

- [ ] **Step 2: 增加按 symbol 查询未终态 buy 单的方法**

在 `PaperTradingService` 内加入一个最小实例方法，供盘中执行路径复用。

```python
def get_open_buy_trades(
    self,
    session_id: int,
    symbol: str,
) -> list[PaperTrade]:
    return (
        self.db.query(PaperTrade)
        .filter(
            PaperTrade.session_id == session_id,
            PaperTrade.symbol == symbol,
            PaperTrade.direction == "buy",
            PaperTrade.order_status.in_(_OPEN_BUY_ORDER_STATUSES),
        )
        .order_by(PaperTrade.created_at.asc())
        .all()
    )
```

- [ ] **Step 3: 扩展 `reconcile_orders()` 的待对账状态集合**

把 `pending_cancel` 纳入现有对账状态集合，不改变桥侧查询和状态回写结构。

```python
pending_trades = (
    self.db.query(PaperTrade)
    .filter(
        PaperTrade.session_id == session_id,
        PaperTrade.order_status.in_(
            [
                "pending",
                "submitted",
                "partially_filled",
                "pending_new",
                "pending_cancel",
            ]
        ),
    )
    .all()
)
```

- [ ] **Step 4: 用 LSP diagnostics 校验 `paper_trading_service.py`**

检查目标：

- 新增常量和辅助函数无未解析符号
- `reconcile_orders()` 仍能正常引用 `PaperTrade`
- 没有类型或缩进错误

---

### Task 2: 调整盘中执行顺序

**Files:**

- Modify: `app/services/paper_trading_intraday.py:606-711`

- [ ] **Step 1: 将 `reconcile_orders()` 前置到资金读取前**

把现有盘中买入阶段开头的顺序从：

```python
open_count = 0
bridge_snap = service.bridge.get_account_snapshot()
available_cash = session.current_cash
if bridge_snap is not None:
    available_cash = float(bridge_snap.get("available_cash", available_cash))
active_positions = sum(1 for p in local_positions.values() if p.quantity > 0)
```

调整为：

```python
open_count = 0
reconciled_orders = service.reconcile_orders(session_id)
bridge_snap = service.bridge.get_account_snapshot()
available_cash = session.current_cash
if bridge_snap is not None:
    available_cash = float(bridge_snap.get("available_cash", available_cash))
active_positions = sum(1 for p in local_positions.values() if p.quantity > 0)
```

- [ ] **Step 2: 增加 tick 级摘要日志**

在上一步顺序调整后，立即打摘要日志，至少带上 session、tick、对账更新数和当前资金。

```python
logger.info(
    "paper intraday tick: session=%s tick=%s reconciled=%s available_cash=%.2f",
    session_id,
    now_cst.isoformat(),
    len(reconciled_orders),
    available_cash,
)
```

- [ ] **Step 3: 用 LSP diagnostics 校验 `paper_trading_intraday.py` 的顺序调整**

检查目标：

- `session_id`、`now_cst`、`available_cash`、`reconciled_orders` 作用域正确
- 新增日志不引入未定义变量

---

### Task 3: 为 `add_signals` 和 `open_signals` 增加重复买入保护

**Files:**

- Modify: `app/services/paper_trading_intraday.py:616-708`
- Modify: `app/services/paper_trading_service.py`

- [ ] **Step 1: 在 `add_signals` 下单前检查未终态 buy 单**

在 `for symbol, _score, trigger_code, snapshot in add_signals:` 循环内、价格计算前增加检查。

```python
open_buy_trades = service.get_open_buy_trades(session.id, symbol)
if open_buy_trades:
    logger.info(
        "skip add: session=%s symbol=%s reason=open_buy_exists count=%s statuses=%s",
        session.id,
        symbol,
        len(open_buy_trades),
        sorted({trade.order_status for trade in open_buy_trades}),
    )
    continue
```

- [ ] **Step 2: 在 `open_signals` 下单前检查未终态 buy 单**

对 `open_signals` 使用同样的保护逻辑，位置放在 `active_positions` 判断之后、正式取价之前。

```python
open_buy_trades = service.get_open_buy_trades(session.id, symbol)
if open_buy_trades:
    logger.info(
        "skip open: session=%s symbol=%s reason=open_buy_exists count=%s statuses=%s",
        session.id,
        symbol,
        len(open_buy_trades),
        sorted({trade.order_status for trade in open_buy_trades}),
    )
    continue
```

- [ ] **Step 3: 保持持仓上限与已有持仓规则不变**

确认以下逻辑仍保留原样：

```python
if symbol in local_positions and local_positions[symbol].quantity > 0:
    continue
if active_positions >= group.max_positions:
    break
```

这一步只加入“未终态 buy 单保护”，不修改其他风控条件。

- [ ] **Step 4: 用 LSP diagnostics 校验两个文件**

检查目标：

- `service.get_open_buy_trades()` 在 intraday 文件中可解析
- 不存在新增 import 或命名冲突错误

---

### Task 4: 增加 `qty <= 0` 跳过原因日志

**Files:**

- Modify: `app/services/paper_trading_intraday.py:638-647`
- Modify: `app/services/paper_trading_intraday.py:685-693`

- [ ] **Step 1: 在 `add_signals` 的 `qty <= 0` 分支补日志**

把直接 `continue` 改为先记录关键计算上下文，再跳过。

```python
if qty <= 0:
    logger.info(
        "skip add: session=%s symbol=%s reason=qty_le_zero price=%.4f available_cash=%.2f max_by_pct=%s max_by_cash=%s qty=%s",
        session.id,
        symbol,
        price,
        available_cash,
        max_by_pct,
        max_by_cash,
        qty,
    )
    continue
```

- [ ] **Step 2: 在 `open_signals` 的 `qty <= 0` 分支补日志**

对 `open_signals` 做同样处理。

```python
if qty <= 0:
    logger.info(
        "skip open: session=%s symbol=%s reason=qty_le_zero price=%.4f available_cash=%.2f max_by_pct=%s max_by_cash=%s qty=%s",
        session.id,
        symbol,
        price,
        available_cash,
        max_by_pct,
        max_by_cash,
        qty,
    )
    continue
```

- [ ] **Step 3: 保持其他 `continue` 分支不扩张**

这一步只补充本次根因直接相关的两个分支日志，不额外扩散到价格为空、持仓上限等所有分支。

- [ ] **Step 4: 用 LSP diagnostics 做最终静态校验**

检查目标：

- `paper_trading_service.py` 无错误
- `paper_trading_intraday.py` 无错误

---

### Task 5: 最终人工核对

**Files:**

- Review: `docs/superpowers/specs/2026-04-10-paper-trading-pending-cancel-guard-design.md`
- Review: `app/services/paper_trading_service.py`
- Review: `app/services/paper_trading_intraday.py`

- [ ] **Step 1: 对照 spec 核对范围**

确认实现仅覆盖以下 4 点：

```text
1. pending_cancel 纳入盘中对账
2. 同标的未终态 buy 单阻止重复 open/add
3. 盘中先对账再读取 available_cash
4. 补充最小必要日志
```

- [ ] **Step 2: 核对未越界改动**

确认没有引入以下变化：

```text
- 没有新增数据库表
- 没有改前端
- 没有改 AkShare / PyTDX 主链路
- 没有做性能优化扩张
```

- [ ] **Step 3: 完成说明**

完成后向用户回报时，必须明确说明：

```text
- 本轮修复的是执行层止血，不是吞吐优化
- 后续若继续处理“2~3 分钟一轮”，需进入第二阶段性能计划
```

---

## Self-Review

### Spec coverage

- 已覆盖 `pending_cancel` 盘中对账
- 已覆盖同标的重复买入保护
- 已覆盖盘中执行顺序调整
- 已覆盖最小可观测性
- 明确未覆盖性能优化，和 spec 一致

### Placeholder scan

- 无 `TBD` / `TODO` / “后续补充代码” 类占位
- 每个任务都给了具体代码骨架和落点

### Type consistency

- 统一使用 `get_open_buy_trades()` 作为 intraday 查询入口
- 统一使用 `_OPEN_BUY_ORDER_STATUSES` 作为状态集合
- `reconciled_orders` 在 intraday 仅作日志摘要，不与现有返回结构冲突

---

Plan complete and saved to `docs/superpowers/plans/2026-04-10-paper-trading-pending-cancel-guard.md`.
