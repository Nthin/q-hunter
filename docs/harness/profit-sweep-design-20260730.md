# 模拟盘浮盈落袋（Profit Sweep）设计方案（最终版·编码落地指导）

- 日期：2026-07-30（门禁修订：2026-08-03）
- 版本：v7.1 Final（在 v7 资金算法与硬约束不变前提下，按现网决策将 disabled 影子期由 ≥3 交易日缩短为 **≥1 交易日**，并明确快节奏上线顺序）
- 状态：**已通过设计评审，可实施；现网按 §11.1 快节奏推进**
- 评审通过依据（终审结论摘录）：账户级高水位/当前权益支撑/单调目标/统一现金池闭环，无横盘重复锁定或回撤锁本金；结算时窗+订单静默+严格查询+同日重试+告警事务分支，失败不误判成功；提现实体申请+六项护栏+真实出金确认+唯一活跃+超时保护；DB-first 与 `inflight → reserved → locked` 迁移保证资金占用连续；累计金额求差解决均价增量错误。
- 已接受剩余风险：单次可能多变现不足一个 `sweep_step` 的持仓；锁定利润导致上行期跑输满复利。2026-10-23 取消折扣后，后一项风险加强：超过本金且满一个步进的盈利不再参与复利。
- 现网决策（2026-08-03）：影子期 **1 个交易日（当日）**；**下一交易日** `POST /api/paper-trading/sweep/enable` 启用 Phase 1；提现/背书路径与 Phase 2 仍按门禁顺序快节奏推进，不因缩短影子期而合并跳过。
- 规则修订（2026-10-23）：取消触发线和锁定比例。超过本金的高水位盈利按 `sweep_step` 全额锁定。依据与生效边界见 §5.1、§9.1。
- 规则修订（2026-11-19，同步 `paper-trading-order-behavior-correction-plan-20260831.md` §8.6 / `QH-CAP-20261119`）：支持历史已提现利润返投单独累计（`reinvested_withdrawn_total`），保留毛累计 `swept_total` / `withdrawn_total` 与历史提现记录；结算、风控及展示凡加回场外款处统一使用净外提 `net_withdrawn_total = withdrawn_total - reinvested_withdrawn_total`。新增受控原子对账与幂等事件键（`account_sweep_events.idempotency_key`），不改变原有 `locked_in_account` / `capital_hold` 语义，保留既有利润落袋政策与执行器开关状态。

---

## 1. 目标与范围

在不追加投入的前提下，将账户超出本金高水位的盈利：

1. **锁定**：账户级单向棘轮台账记录锁定额，交易引擎 sizing 视野中扣除，不再参与复利（Phase 1，**账户利润现金锁定**）；
2. **变现**：账户级变现执行器主动止盈卖出，在途占用与回款保留全程参与 sizing 扣减，结算后与自由现金统一资金池转正（Phase 2）；
3. **落袋**：提现走"申请（实体化）—真实出金—确认核销"状态机 + 背书缺口监控（Phase 1 核心范围）。

明确不做：掘金终端自动资金划转（bridge/SDK 无出入金接口、单账户架构，前轮已确认）。

---

## 2. 问题定位（不变，摘要）

买入 sizing 基数为当前总资产（`compute_buy_quantity`，paper_trading_helpers.py:978, 1003-1005），盈利自动复利再投入；净值围绕成本线波动时利润反复回吐，代码无任何利润提取机制。

---

## 3. 数据模型

### 3.1 台账表 `account_sweep_ledger`

```sql
CREATE TABLE IF NOT EXISTS account_sweep_ledger (
    account_id          VARCHAR(64) PRIMARY KEY,
    status              VARCHAR(16) NOT NULL DEFAULT 'disabled',   -- disabled / enabled / alarm_readonly
    principal           NUMERIC(18,2) NOT NULL CHECK (principal >= 0),
    profit_high_water   NUMERIC(18,2) NOT NULL CHECK (profit_high_water >= 0),
    target_swept_high_water NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (target_swept_high_water >= 0),
    swept_total         NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (swept_total >= 0),
    withdrawn_total     NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (withdrawn_total >= 0),
    reinvested_withdrawn_total NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (reinvested_withdrawn_total >= 0),
    pending_withdrawal  NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (pending_withdrawal >= 0),
    pending_realization NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (pending_realization >= 0),
    realization_inflight NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (realization_inflight >= 0),
    realized_cash_reserved NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (realized_cash_reserved >= 0),
    sweep_ratio         NUMERIC(6,4)  NOT NULL,
    sweep_trigger       NUMERIC(18,2) NOT NULL,
    sweep_step          NUMERIC(18,2) NOT NULL,
    last_settled_trade_date DATE NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (withdrawn_total <= swept_total),
    CHECK (reinvested_withdrawn_total <= withdrawn_total),
    CHECK (pending_withdrawal <= swept_total - withdrawn_total),
    CHECK (swept_total <= target_swept_high_water)
);
```

- 金额列 `NUMERIC(18,2)` + CHECK，应用层 `Decimal`，仅 sizing 边界转 float。
- **在账锁定额** `locked_in_account = swept_total - withdrawn_total`。
- **净场外提现额**（2026-11-19 修订）：`net_withdrawn_total = withdrawn_total - reinvested_withdrawn_total`。历史毛累计 `swept_total` / `withdrawn_total` 保留不清零；旧账号默认 `reinvested_withdrawn_total = 0`，与既有口径逐分等价。
- **sizing 扣减口径**（v6 修订，§5.2）：`capital_hold = locked_in_account + realized_cash_reserved + realization_inflight`。
- **背书校验口径**（保持）：`locked_in_account + realized_cash_reserved`——未成交的 inflight 不是现有现金，不参与背书判定，但必须参与 sizing。
- 状态语义：`disabled`/`alarm_readonly` 仅停止新增结算；已有 `capital_hold` 各分量持续参与 sizing 扣减。
- DDL 入 `app/db/engine.py:init_db()` 幂等段（无 Alembic，遵循 engine.py:53-190 模式）。

### 3.2 `epoch_reset` 硬性前置条件（Phase 1 实施条件，本轮补充）

原地重置仅在**全部满足**时允许，任一不满足 HTTP 409：

```text
status = 'disabled'
locked_in_account   = 0     （swept_total == withdrawn_total）
pending_withdrawal  = 0
pending_realization = 0
realization_inflight = 0
realized_cash_reserved = 0
无 requested 状态提现申请
无非终态变现订单
账户订单静默（§4.2 同款检查，strict 查询失败即拒绝）
```

重置事务（行锁台账）**必须携带操作备注（note，必填）**，并把重置前后**完整字段快照**写入 `epoch_reset` 事件 payload（`{before: {...全部列}, after: {...}, note}`）。由此不可能抹掉未提现锁定额或任何在途责任。

### 3.3 事件表 `account_sweep_events`（2026-11-19 扩充幂等键与外部资金流事件）

`event_uid VARCHAR(36)` UUIDv4 唯一；`idempotency_key VARCHAR(128) NULL` + 部分唯一索引 `(account_id, idempotency_key) WHERE idempotency_key IS NOT NULL` 保证受控外部资金对齐幂等与防并发重复加钱；`event_type`：settlement / sweep / reserve_convert / reserve_release / withdraw_request / withdraw_confirm / withdraw_cancel / withdraw_expire / config_change / deposit_adjust / principal_deposit / withdrawn_reinvest / capital_alignment / backing_alert / epoch_reset；`payload JSONB`；索引 `(account_id, created_at DESC)`。

### 3.4 提现申请表 `account_withdrawal_requests`（不变）

request_id UUIDv4 主键；时点 `requested_cash`/`requested_total_assets`/`position_fingerprint`；部分唯一索引 `WHERE status='requested'` 保证每账户单笔活跃；整笔确认/取消。

### 3.5 变现订单表 `account_realization_orders`

`status VARCHAR(32)`（pending / submitted / accepted / partially_filled / filled / cancelled / partially_cancelled / rejected / submission_unknown / **reconcile_pending_price**）；`client_order_id VARCHAR(160)` 唯一；`filled_quantity`、`estimated_net_proceeds`、`occupied_amount`；幂等唯一索引 `(account_id, trade_date, symbol, sequence)`。

`reconcile_pending_price`（终审硬约束 2）：bridge 已返回终态且 `filled_quantity > 0` 但 `avg_fill_price` 缺失时的**可重试对账状态**——不释放 `occupied_amount`、不关闭为不可对账终态，执行器后续轮次继续 strict 查询补齐价格后再走 §6.3 增量处理，防止形成永久 inflight 占用。

### 3.6 `paper_daily_snapshots` 新增列（不变）

`swept_profit`（locked_in_account）、`sweep_increment`（当日新增锁定，含保留额转正）、`trading_equity`（total_assets − capital_hold）、`sweep_backing_gap`（`max(0, locked_in_account + realized_cash_reserved - available_cash)`）、`sweep_realization_gap`（pending_realization）。账户结算后统一回填当日该账户全部会话快照（Phase 3）；五列为账户级冗余投影，API/前端标记**非加总**。

---

## 4. 结算时机（前轮已通过，摘要）

- **调度**：scheduler `_tick()` 独立步骤，不依赖 active 会话；交易日、`≥15:30`、daily worker 空闲、订单静默、`last_settled_trade_date < 今日`；同日持续重试；backfill 链路零结算 + "非当日拒绝"防御；手工 settle 三重护栏。
- **订单静默严格契约**：`OrderQueryResult(success, found, items, error)`；`query_orders_strict` / `get_order_by_client_order_id_strict`；查询失败不判静默（跳过本轮）、不释放占用、不重发；仅 `success and not found` 允许同幂等键重发。
- **结算事务**：单事务两分支；背书判定（`available_cash < locked_in_account + realized_cash_reserved - ε`）位于一切字段修改之前，不足时仅写 `status='alarm_readonly'` + `backing_alert` 事件后直接 COMMIT，不推进高水位/幂等日期，恢复后当日可重试。

---

## 5. 核心算法

### 5.1 结算计算（统一资金池，前轮已通过，摘要保留关键代码）

**2026-10-23 修订（取代触发线与 `sweep_ratio`）**：结算只问两件事：高水位盈利是否至少有一个 `sweep_step`，以及当日权益是否还支撑得住。不再要求先赚到触发线，也不再只锁一半。`sweep_trigger`、`sweep_ratio` 列保留，启用与重置时写入停用哨兵 `0` / `1`，结算与 sizing 均不读取。步进仍为 `1000`：不足一千元的来回仍留给交易，避免为零头触发变现卖出。

现网依据（台账与结算事件，非推演）：2026-08-12 结算后目标锁定停在 6,000 并已全部提现。此后至 2026-10-23，每个结算日的高水位盈利都是 13,026.03，有效增量都是 0。旧规则要再锁 1,000，调整后权益必须新高到 114,000。同期账户曾在本金上方来回：2026-08-13 总资产 105,705.90（高出本金 5,705.90），2026-09-03 为 101,727.11，2026-09-08 为 100,537.19，随后跌破本金；2026-10-23 总资产 85,177.94。高出本金的那一段没有进可提现锁定。按新公式，8 月 13 日可支撑的新增锁定是 5,705.90，旧公式为 0。当天现金是否够锁满，结算事件没有留下，不把反事实说成已经落袋；缺现金的部分仍走待变现缺口。

当前不会立刻产生可提现额：2026-10-23 调整后权益 91,177.94，低于本金，当日可支撑利润为 0。下一交易日结算只会把目标从 6,000 抬到 13,000，锁定增量仍为 0，不卖出、不新增提现。以后总资产回到 101,000（已提现 6,000 加回后为 107,000）且现金够一个步进时，才锁定下一个 1,000；现金不够则进入变现缺口。这不要求先创 113,026 以上的新高。已提现的 6,000 不追回，已经亏掉的本金不锁定。

```python
net_withdrawn = max(Decimal(0), ledger.withdrawn_total - ledger.reinvested_withdrawn_total)
adj_equity = snap.total_assets + net_withdrawn
ledger.profit_high_water = max(ledger.profit_high_water, adj_equity)
eligible_profit = max(0, ledger.profit_high_water - ledger.principal)
# 2026-10-23：不再乘 sweep_ratio，也不再看 sweep_trigger。
target_swept = (eligible_profit // sweep_step) * sweep_step
ledger.target_swept_high_water = max(ledger.target_swept_high_water, target_swept)
delta = max(Decimal(0), target_swept - ledger.swept_total)
current_profit    = max(Decimal(0), adj_equity - ledger.principal)
supportable_delta = max(Decimal(0), current_profit - ledger.swept_total)
effective_delta   = min(delta, supportable_delta)

pre_conversion_locked = ledger.swept_total - ledger.withdrawn_total
funding_cash = max(Decimal(0), snap.available_cash - pre_conversion_locked)
lockable_total = (min(effective_delta, funding_cash) // sweep_step) * sweep_step
reserve_used = min(ledger.realized_cash_reserved, lockable_total)
ledger.realized_cash_reserved -= reserve_used        # reserve_convert 事件
ledger.swept_total += lockable_total                 # sweep 事件

remaining_delta = max(Decimal(0), effective_delta - lockable_total)
keep_reserved = min(ledger.realized_cash_reserved, remaining_delta)
release = ledger.realized_cash_reserved - keep_reserved
ledger.realized_cash_reserved = keep_reserved        # reserve_release 事件
gap = max(Decimal(0), remaining_delta - ledger.realized_cash_reserved)
ledger.pending_realization = gap if gap >= sweep_step else Decimal(0)
```

**缺口零头取舍（本轮明确，评审二选一）**：**采用方案一——接受保守行为并披露**：`pending_realization` 不扣除自由现金中不足一个 step 的零头，执行器单次**可能多释放接近一个 `sweep_step` 的现金**（例：缺口 2,000、自由零头 500，仍按 2,000 变现，实际只需 1,500）。该行为资金安全（多变现部分回款进入保留额，日终按真实缺口转正/释放），且避免把本金现金零头搬入保留额的复杂度。已列入风险表。

### 5.2 sizing 扣减（修复 Phase 2 阻断 1：inflight 参与预留）

卖单在 broker 成交与执行器对账之间存在窗口：bridge 现金已增加、`realized_cash_reserved` 未增加，盘中 worker 可能用预期回款重新买入。因此**在途占用必须同时是资金预留**：

```python
capital_hold = (
    locked_in_account
    + realized_cash_reserved
    + realization_inflight        # v6 新增
)
effective_portfolio = max(0.0, portfolio_value - capital_hold)
base_max_invest = max_position_pct * effective_portfolio
reserved_cash   = compute_reserved_cash(risk_budget, effective_portfolio)
spendable_cash  = max(0.0, available_cash - reserved_cash - capital_hold)
```

**资金占用连续性**（状态迁移全程 `capital_hold` 不产生真空窗口）：

| 事件 | inflight | reserved | locked | capital_hold 变化 |
|---|---|---|---|---|
| 创建下单意图 | +estimated | — | — | +（预留预期回款） |
| 部分/全部成交（对账确认） | −min(occupied, fill_net_delta) | +fill_net_delta | — | ≈ 连续（估算差额向保守方向） |
| 拒单/撤单/终态残余 | −occupied 残余 | — | — | −（预期回款不再发生） |
| 日终转正 | — | −reserve_used | +lockable_total | 连续（含自由现金部分为净增） |

**背书校验保持 `locked_in_account + realized_cash_reserved`** 不含 inflight——未成交的 inflight 不是现有现金；sizing 与背书两套口径职责不同，文档显式区分防误改。

**读取顺序硬约束（终审硬约束 1）**：买入流程必须**先读 bridge 现金快照、后读台账 `capital_hold`**，两处调用点严格保持该顺序：

```python
# intraday.py:1824-1830 / daily.py:979-982 的既有 bridge 快照读取之后紧跟：
bridge_snap = bridge.get_account_snapshot()
available_cash = float(bridge_snap.get("available_cash", ...))
capital_hold = read_account_capital_hold(account_id)   # 必须晚于现金读取
```

禁止先读 `capital_hold` 再读现金：执行器可能在两次读取之间创建意图并成交，届时买入流程会看到"新现金 + 旧占用"，重新买入预期回款。先现金后占用则误差方向保守（占用只会更新、不会更旧）。

Phase 1 期间 `realized_cash_reserved` 与 `realization_inflight` 恒 0，`capital_hold = locked_in_account`，行为不变。

---

## 6. 主动变现：账户级执行器（Phase 2）

### 6.1 单执行器与轮次（不变，摘要）

scheduler 持有，盘中卖出窗口独立周期运行，`FOR UPDATE NOWAIT` 抢占单实例；每轮先 strict 对账未终态订单，再评估可下单额度 `pending_realization - realization_inflight`；选股：仅浮盈持仓、`pnl_ratio` 降序、bridge 可用数量规避 T+1、整手累计、单日累计不超过 `pending_realization`。

### 6.2 DB-first 下单意图（不变，摘要）

行锁事务：分配 sequence → INSERT `pending` + `realization_inflight += estimated_amount`（自此起即参与 sizing 扣减，§5.2）→ COMMIT → 持久化 `client_order_id` 调 bridge → accepted/rejected/unknown 更新（rejected 释放占用；unknown 保持占用）。崩溃恢复经 strict 查询，仅 `success and not found` 允许重发。

### 6.3 成交处理（修复 Phase 2 阻断 2：累计金额求差）

`avg_fill_price` 是**累计成交均价**，v5"数量增量 × 当前均价"会高估新增成交额（例：100 股×10 元后再 100 股×8 元，累计均价 9，增量算成 900 实为 800），高估的保留额可能在日终纠正前误触发 `alarm_readonly`。改为**累计金额求差**：

```python
# 每轮对账（行锁事务内）：
if bridge_item.filled_quantity > order.filled_quantity:
    if bridge_item.avg_fill_price is None:
        # 累计均价缺失：保持占用，标记 reconcile_pending_price 继续 strict 重试（终审硬约束 2）
        if bridge_item.is_terminal:
            order.status = "reconcile_pending_price"
        return   # 禁止按零金额释放、禁止关闭为不可对账终态

    new_cumulative_gross = (
        Decimal(bridge_item.filled_quantity) * Decimal(str(bridge_item.avg_fill_price))
    )
    new_cumulative_net = (
        new_cumulative_gross - estimate_sell_fees(new_cumulative_gross)
    ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)     # 费用按整笔累计成交额估算：最低佣金只计一次

    # —— 累计净额单调校验（终审硬约束 3）——
    if new_cumulative_net < order.estimated_net_proceeds:
        # bridge 数据修正导致累计净额回退：不覆盖历史值、不动占用与保留额，
        # 记录异常事件并等待后续对账；仅当累计数量与累计净额均不回退时才处理增量
        记录 reconcile_anomaly 日志/事件
        return

    fill_net_delta = new_cumulative_net - order.estimated_net_proceeds
    order.filled_quantity = bridge_item.filled_quantity
    order.estimated_net_proceeds = new_cumulative_net

    released = min(order.occupied_amount, fill_net_delta)
    order.occupied_amount -= released
    ledger.realization_inflight -= released
    ledger.realized_cash_reserved += fill_net_delta
    ledger.pending_realization = max(0, ledger.pending_realization - fill_net_delta)

# 终态（filled/cancelled/partially_cancelled/rejected，且非 reconcile_pending_price）：释放剩余占用
ledger.realization_inflight -= order.occupied_amount
order.occupied_amount = 0
```

口径约束：

- 增量 = 累计净额差值，天然吸收累计均价波动，不重复使用累计值；
- `estimate_sell_fees()` 作用于**整笔累计成交额**——最低佣金在部分成交间不重复收取；复用项目现有交易成本配置（如无订单级费用配置则在 sweep 模块配置化，取保守偏高费率）；
- 保守向下取整；最终背书以 bridge `available_cash` 为准，日终 `funding_cash` 与背书判定纠正估算残差；
- 字段命名 `estimated_net_proceeds`，不宣称 bridge 实际净回款。

### 6.4 归属（不变）

直连 `BridgeAdapter.place_order`，不写 `paper_trade_attribution`；持仓投影由各会话 `sync_positions` 收敛。

---

## 7. 提现核销状态机（前轮已通过，摘要）

- **request 六项护栏**（行锁台账）：交易日 ≥15:30；daily worker 已结束；账户订单静默（含 strict bridge 核对）；`last_settled_trade_date == 今日`；无活跃申请（部分唯一索引兜底）；无变现在途。通过后记录时点快照与持仓指纹。
- **confirm**（携 request_id，次日 09:30 前）：指纹一致 + 申请后零新增订单（本地两表 + strict bridge，查询失败拒绝）+ 现金差 ≈ amount。
- **cancel** / **expire**：expire 在 scheduler 首次进入盘中窗口、**提交任何 intraday worker 之前**执行；四类操作均行锁台账。

---

## 8. 背书缺口监控（前轮已通过，2026-11-19 增补受控资金对齐边界）

判定式 `available_cash < locked_in_account + realized_cash_reserved - ε`（**不含 inflight**，§5.2），位于结算事务字段修改之前；告警分支直接 COMMIT，不推进幂等日期；能力边界：仅证明背书存在，不识别所有未登记外部出入金；既有 `deposit-adjust` 仅适用于纯新增本金同额平移 `principal` 与 `profit_high_water`，不处理历史提现返投。含“新增本金 + 历史提现返投”的外部资金到位（如 `QH-CAP-20261119`：100,000 新本金 + 6,000 返投 = 106,000）必须走受控原子对账入口（`POST /api/paper-trading/sweep/reconcile-capital` 或 CLI），仅对新增本金平移 `principal` 与 `profit_high_water`，返投计入 `reinvested_withdrawn_total`（保留毛累计 `swept_total`/`withdrawn_total`），并按账户门、订单静默、持仓与余额差交叉核验、DB 行锁及稳定事件号幂等单事务落库；严禁在进程启动时执行。

---

## 9. 配置

### 9.1 全局默认与冻结（不变）

`step=1000`。`sweep_ratio` / `sweep_trigger` 自 2026-10-23 起停用，冻结哨兵为 `1` / `0`，结算不读这两列。配置接口拒绝把它们改回非哨兵值，避免台账看起来仍在打五折。变更时窗仍按 §9.2。不变量 `swept_total ≤ target_swept_high_water`（单调字段 + CHECK）仍成立。抬高目标只增加未来可锁定上限，不在当日权益低于本金时补锁。

### 9.2 变更时窗（本轮明确，评审二选一，采用方案一）

**不引入 pending 配置列**。`POST /sweep/config` 仅在 **`last_settled_trade_date == 今日`（当日结算已完成）且账户订单静默** 时允许执行，行锁台账内直接写入新值 + `config_change` 事件（含前后值）。当日结算已用旧配置完成，新配置自下一交易日结算起生效——达成"次日生效"语义且无需 pending 数据模型。盘中/结算前调用一律 HTTP 409。

### 9.3 epoch 重置

见 §3.2 硬性前置条件；仅原地重置 + 归档事件，保持 `account_id` 主键。

---

## 10. 数值示例（算法示意）

下表是 2026-10-23 之前的算法示意，仍使用已停用的 `ratio = 0.5`、`trigger = 2,000`，**不再作为当前目标锁定公式**。当前公式见 §5.1。`principal = 100,000`，`step = 1,000`。**表中 995 / 1,791 等含费用金额仅为算法示意（终审硬约束 4）：实际验收期望值必须由最终 `estimate_sell_fees()` 实现计算得出，禁止在代码或验收脚本中硬编码本表金额**：

| 日 | total_assets | 可用现金 | target | supportable | 动作 | swept | reserved | inflight | pending |
|---|---|---|---|---|---|---|---|---|---|
| T5 日终 | 107,000 | 1,500 | 3,000 | 7,000 | funding=1,500 → 锁 1,000，gap=2,000 | 1,000 | 0 | 0 | 2,000 |
| T6 09:35 | — | — | — | — | 执行器 DB-first 意图 2,050 → inflight+；**sizing 即刻扣减 capital_hold=3,050** | 1,000 | 0 | 2,050 | 2,000 |
| T6 10:00 对账 | — | — | — | — | 部分成交 100 股×10：累计净 995 → reserved+=995，inflight−=995 | 1,000 | 995 | 1,055 | 1,005 |
| T6 10:05 对账 | — | — | — | — | 再成交 100 股×8：累计 200 股均价 9 → 累计净 1,791，**delta=796（非 900）** | 1,000 | 1,791 | 259 | 209 |
| T6 终态 | — | — | — | — | filled：释放残余占用 259 | 1,000 | 1,791 | 0 | 209 |
| T6 日终 | 106,900 | 3,650 | 3,000 | 5,900 | funding=2,650 → lockable=2,000（reserve_used 1,791 + 自由现金 209）→ 余 0 | 3,000 | 0 | 0 | 0 |
| T30 | 99,000 | 50,000 | 3,000 | 0 | supportable=0 不补锁 | 3,000 | 0 | 0 | 0 |

T6 10:00-10:05 窗口内即使 bridge 现金已到账，`capital_hold` 始终覆盖预期回款，盘中 worker 无法将其买回。

---

## 11. 实施计划（已通过评审，按此落地）

### 实施硬约束（终审提出，编码时必须落实，代码评审逐条对照）

1. **读取顺序**：买入流程先读 bridge 现金快照、后读 `capital_hold`（§5.2），daily/intraday 两处调用点一致；
2. **均价缺失可对账**：终态 + `filled_quantity > 0` + 均价缺失 → `reconcile_pending_price` 状态保持占用、继续 strict 重试，禁止零金额释放或关闭为不可对账终态（§3.5、§6.3）；
3. **累计净额单调校验**：`new_cumulative_net < estimated_net_proceeds` 时不覆盖、不动占用与保留额，记异常等待后续对账；仅累计数量与累计净额均不回退才处理增量（§6.3）；
4. **费用示例非规范**：验收期望值由最终 `estimate_sell_fees()` 计算，禁止硬编码 §10 示例金额。

### Phase 1：账户利润现金锁定（已通过，先行落地）

1. `models.py` + `init_db()`：三张表 + `paper_daily_snapshots` 五列。
2. `config.py`：三个 sweep 默认配置项。
3. `bridge_adapter.py`：strict 查询接口（`OrderQueryResult`）。
4. `app/services/paper_trading_sweep.py`：结算（两分支单事务）、订单静默检查、启用/停用、配置变更（§9.2 时窗校验）、epoch_reset（§3.2 硬性前置 + 必填 note + 前后快照事件）、提现四操作、入金调整。
5. `paper_trading_scheduler.py`：独立结算步骤、intraday worker 启动前的申请过期处理。
6. `paper_trading_helpers.py` + `daily.py`/`intraday.py`：`locked_profit` 参数按 `capital_hold` 口径传入（Phase 1 等于 `locked_in_account`），遵守硬约束 1 读取顺序。
7. `app/api/`：查询/操作端点，账户级指标标记非加总。

### Phase 2：浮盈主动变现（已通过，Phase 1 稳定后启用）

1. `account_realization_orders` + 执行器（DB-first、strict 恢复、`reconcile_pending_price`）。
2. 成交对账：累计金额求差 + 单调校验 + 均价缺失保持占用（§6.3，硬约束 2/3）。
3. sizing `capital_hold` 含 `realization_inflight`（§5.2），状态迁移保持资金占用连续。
4. `estimate_sell_fees()`（整笔累计口径）与统一资金池转正（§5.1）。

### Phase 3：可观测

结算后统一回填会话快照五列（非加总）；comparison/前端双线展示；事件流展示。

### 实施门禁（上线顺序）

1. **先落地 Phase 1 代码**（表结构、结算、sizing 扣减、API、调度钩子）——现网已完成。
2. **disabled 影子期（≥1 交易日）**：台账不存在或 `status=disabled`；`capital_hold` 恒 0；结算入口对 missing/disabled 仅 skip，不改权益/订单/持仓。**现网起算日：2026-08-03（当日 1 日即满门禁）**。
3. **下一交易日启用 Phase 1**：`POST /api/paper-trading/sweep/enable`（建议显式传入 `principal` 冻结本金；未传则取当时 `total_assets`）。启用后首个 ≥15:30 结算窗口观察 `settlement` / `lockable_total`；`lockable_total=0`（未达 trigger 或自由现金不足）仍属正确行为。
4. **Phase 1 稳定判定**（enable 后快节奏完成，不要求再等 3 日影子）：
   - 至少 1 次正常日终 settle（含 `lockable_total=0` 的正确不锁定）；
   - 提现状态机在有锁定额后跑通 request →（真实出金）→ confirm/cancel/expire 之一；
   - 背书告警路径：出现 `alarm_readonly` 后补足现金可当日重试结算，或静态+接口护栏路径已验证且现网无异常占用。
5. **Phase 1 稳定后再启用 Phase 2**（`paper_trading_sweep_realization_enabled`）：首次保持**小额缺口**（建议临时调低单日变现上限），重点核对四项——`realization_inflight = Σ occupied_amount`、成交-对账窗口内盘中不回买、累计净额增量正确（两笔不同价格部分成交场景）、日终转正金额与真实现金一致。
6. 已接受的剩余风险仅两项（见文档头部），此外任何新发现的资金重复使用/锁定本金/重复提交/状态不可恢复问题均须回到设计评审。

### 11.1 现网快节奏推进（2026-08-03 决策）

| 交易日 | 动作 | 通过标准 |
|---|---|---|
| D0 = 2026-08-03 | disabled 影子（不 enable） | 无台账或 disabled；无 sweep 事件；盘中无误扣 sizing；无异常拒单归因于 sweep |
| D1 = 下一交易日 | enable Phase 1 | ledger `status=enabled`；本金/ratio/trigger/step 已冻结；≥15:30 后 settle 有结果或明确 skip 原因 |
| D1 起 | 观察锁定与 sizing | 首次 `lockable_total>0` 当晚核对日志 `capital_hold` 与买入 qty 缩小 |
| 有锁定额后尽早 | 提现 + 背书路径 | 状态机与 alarm 恢复满足上节第 4 条 |
| Phase 1 稳定后 | 再开 Phase 2 | 小额缺口试跑，不与 D1 enable 同日合并 |

说明：缩短影子期**不**等于跳过提现/背书/Phase 2 门禁；只是把“disabled 空转”从 ≥3 日压到 ≥1 日，加快进入 **enable Phase 1**。

### 验收方式（静态审查 + qh 部署场景）

- **静态审查清单**：单调不变量与 CHECK 全套；`lockable_total ≤ min(effective_delta, funding_cash)`；转正后 `locked + reserved ≤ available_cash`；单池一次取整可组合零头；`realization_inflight = Σ occupied_amount`；sizing 扣减含 inflight、背书判定不含 inflight（两口径显式区分）；**先现金后占用的读取顺序**；成交增量 = 累计净额差值且**单调校验在先**；**均价缺失走 `reconcile_pending_price` 不释放**；epoch_reset 九项前置条件 + 必填 note + 前后快照；config 变更仅限当日已结算 + 订单静默时窗；告警分支直接 COMMIT 不推进幂等日期；strict 失败保守停摆；backfill 零结算；台账未启用 diff 零变化。
- **qh 场景验收**：D0 影子期一致性（1 交易日）；D1 enable 后横盘/回撤不补锁；手工 settle/withdraw-request/config 护栏拒绝路径逐一验证；提现三阶段 + 过期联动；背书告警当日恢复重试；bridge 查询失败停摆验证；Phase 2：部分成交两笔不同价格核对 delta（期望值由 `estimate_sell_fees()` 现算）、成交-对账窗口内验证盘中不回买、构造均价缺失场景验证占用不释放；enable 后持续观察 sizing 基数不放大。

---

## 12. 口径与既有机制关系（前轮已认可，摘要）

- `max_loss_budget`：总账户口径纳入净场外提现 `net_withdrawn_total` 计算调整后权益（`current_equity + net_withdrawn_total`），避免合法提现误触发止损或返投重复加回；锁定盈利仍不额外削减亏损预算。
- `reserve_cash_pct`：基数改 `effective_portfolio`，不重复计提；激进组置空（0 策略额外预留）。
- 会话生命周期：不触碰台账；新会话首日即扣减。
- 归一化对比：无外部现金流时 `portfolio_value / baseline_equity` 不变；存在新增本金/返投等外部现金流时，不以最新总本金替换历史曲线分母，跨资金流窗口百分比明确标注未调整/不可比较，防止生成资金流伪收益与伪回撤。
- 架构红线：台账非账本、不参与对账，bridge 唯一事实源（architecture.md:1232-1248）。

---

## 13. 风险与权衡

| 风险 | 影响 | 缓解 |
|---|---|---|
| 交易池半复利，上行期跑输满复利 | 收益率下降 | ratio 可调；台账可停用 |
| **缺口零头保守行为** | **单次可能多变现接近一个 sweep_step 的持仓** | 已明确接受并披露（§5.1）；多余回款日终自动释放 |
| daily worker 卡死耗尽结算窗口 | 当日高水位未观测 | 同日持续重试；worker 超时既有告警 |
| bridge 查询持续失败 | 结算/确认/重发保守停摆 | strict 契约快速失败；bridge 健康告警既有链路 |
| 费用估算偏差 | reserved 与真实现金分位级差异 | 整笔累计口径 + 保守偏高费率 + 向下取整；日终真实现金纠正 |
| 提现申请过期后资金已出金 | 背书缺口 | 背书监控只读降级 + 人工补录 |
| 外部资金流未登记 | 口径漂移 | 背书监控兜底（能力边界已声明） |
| 会话快照账户级指标被误聚合 | 报表口径错误 | 五列非加总标记；API 文档注明 |
