# Broker Rejection Classification Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 建立结构化拒单分类与动作判定链路，让模拟交易能够基于 bridge/broker 返回类别决定后续动作，而不是继续堆自由文本补丁。

**Architecture:** 保持 `bridge_adapter.py` 负责透传原始结构化字段，`paper_trading_service.py` 负责统一分类和动作映射，`paper_trading_intraday.py` 只消费分类结果决定是否继续下单，`paper_trading.py`/`app.js` 只负责展示。第一轮先完成结构化字段贯通与 `position_insufficient -> block_symbol_today` 的最小闭环，再为后续扩展其他类别预留统一入口。

**Tech Stack:** FastAPI, SQLAlchemy ORM, Pydantic v2, 原生前端 JS, gmtrade bridge

---

## 文件结构与职责

- Modify: `app/services/bridge_adapter.py`
  - 保留并补强原始下单返回的结构化字段透传，确保服务层能拿到 `submission_status`、`order_status`、`ord_rej_reason`、`ord_rej_reason_detail`、`error_code`（若有）
- Modify: `app/services/paper_trading_service.py`
  - 新增统一拒单分类 helper 和动作映射 helper
  - 在 `_place_buy_order()` / `_place_sell_order()` 中将分类结果写入 `trade.extra`
- Modify: `app/services/paper_trading_intraday.py`
  - 用结构化 `recommended_action` 替代“仓位不足自由文本”判断
  - 实现最小动作闭环：`position_insufficient -> block_symbol_today`
- Modify: `app/schemas/paper_trading.py`
  - 为交易 DTO 新增结构化展示字段
- Modify: `app/api/paper_trading.py`
  - 从 `trade.extra` 中提取分类、动作、原始原因并返回给前端
- Modify: `app/static/app.js`
  - 优先展示结构化类别/动作，原始 detail 作为辅助说明
- Reference: `docs/superpowers/specs/2026-04-09-broker-rejection-classification-design.md`
  - 本计划的设计依据

> 约束：项目当前无自动化测试套件，且本轮不新增测试文件；校验以 `py_compile`、`ruff`、`node --check` 为主。

### Task 1: 统一 bridge / broker 原始返回字段

**Files:**
- Modify: `app/services/bridge_adapter.py`
- Modify: `app/services/paper_trading_service.py`

- [ ] **Step 1: 明确 `trade.extra` 中保留的原始字段键名**

```python
RAW_EXECUTION_EXTRA_KEYS = {
    "submission_status",
    "order_status",
    "error_code",
    "ord_rej_reason",
    "ord_rej_reason_detail",
    "raw_error_message",
}
```

- [ ] **Step 2: 在 `bridge_adapter.py` 保证返回结构稳定透传这些字段**

```python
return {
    "submission_status": submission_status,
    "provider_order_id": provider_order_id,
    "order_status": payload.get("order_status"),
    "ord_rej_reason": payload.get("ord_rej_reason"),
    "ord_rej_reason_detail": payload.get("ord_rej_reason_detail"),
    "error": payload.get("error"),
    "error_code": payload.get("error_code"),
}
```

- [ ] **Step 3: 在 `_place_buy_order()` / `_place_sell_order()` 中把原始字段写入 `trade.extra`**

```python
trade.extra = {
    **trade_extra,
    "submission_status": resp.get("submission_status"),
    "order_status": resp.get("order_status"),
    "ord_rej_reason": resp.get("ord_rej_reason"),
    "ord_rej_reason_detail": resp.get("ord_rej_reason_detail"),
    "error_code": resp.get("error_code"),
    "raw_error_message": resp.get("error"),
}
```

- [ ] **Step 4: 对这一步做静态校验**

Run:

```bash
python3 -m py_compile app/services/bridge_adapter.py app/services/paper_trading_service.py
uv run ruff check app/services/bridge_adapter.py app/services/paper_trading_service.py
```

Expected: 无语法错误，ruff 通过。

### Task 2: 在 service 层引入统一分类器和动作映射

**Files:**
- Modify: `app/services/paper_trading_service.py`

- [ ] **Step 1: 定义最小分类与动作常量**

```python
REJECTION_CATEGORY_NO_ERROR = "no_error"
REJECTION_CATEGORY_POSITION_INSUFFICIENT = "position_insufficient"
REJECTION_CATEGORY_FUNDS_INSUFFICIENT = "funds_insufficient"
REJECTION_CATEGORY_PRICE_INVALID = "price_invalid"
REJECTION_CATEGORY_NETWORK_ERROR = "network_error"
REJECTION_CATEGORY_RATE_LIMITED = "rate_limited"
REJECTION_CATEGORY_UNKNOWN_BROKER_REJECT = "unknown_broker_reject"

RECOMMENDED_ACTION_NO_ACTION = "no_action"
RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY = "block_symbol_today"
RECOMMENDED_ACTION_RETRY_LATER = "retry_later"
RECOMMENDED_ACTION_DISPLAY_ONLY = "display_only"
```

- [ ] **Step 2: 新增统一分类 helper**

```python
def classify_trade_submission_result(resp: dict | None, *, price_rejected: bool = False) -> tuple[str, str]:
    """返回 (rejection_category, recommended_action)。"""
```

分类优先级要求：

1. `price_rejected=True` -> `price_invalid + display_only`
2. `submission_status in {"rejected", "bridge_error"}` 且网络/HTTP 类 -> `network_error + retry_later`
3. `ord_rej_reason` 命中持仓不足类 -> `position_insufficient + block_symbol_today`
4. `ord_rej_reason` 命中资金不足类 -> `funds_insufficient + display_only`
5. `broker_rejected` 但未识别 -> `unknown_broker_reject + display_only`
6. 成功或无错误 -> `no_error + no_action`

- [ ] **Step 3: 新增从 `trade.extra` 提取结构化结果的只读 helper**

```python
def extract_trade_execution_outcome(trade: PaperTrade) -> dict[str, str | int | None]:
    return {
        "rejection_category": ...,
        "recommended_action": ...,
        "rejection_reason": ...,
        "ord_rej_reason": ...,
        "ord_rej_reason_detail": ...,
    }
```

- [ ] **Step 4: 在买卖下单分支写入分类结果**

```python
category, action = classify_trade_submission_result(resp, price_rejected=False)
trade.extra = {
    **trade.extra,
    "rejection_category": category,
    "recommended_action": action,
}
```

价格拒单路径要求同样写入 `rejection_category="price_invalid"`、`recommended_action="display_only"`。

- [ ] **Step 5: 对这一步做静态校验**

Run:

```bash
python3 -m py_compile app/services/paper_trading_service.py
uv run ruff check app/services/paper_trading_service.py
```

Expected: 无语法错误，ruff 通过。

### Task 3: 让 intraday 消费结构化动作而不是自由文本

**Files:**
- Modify: `app/services/paper_trading_intraday.py`
- Modify: `app/services/paper_trading_service.py`

- [ ] **Step 1: 在 intraday 中新增按动作判断的 helper**

```python
def _should_skip_symbol_for_recommended_action(
    service: PaperTradingService,
    session_id: int,
    trade_date: str,
    symbol: str,
    action: str,
    cache: dict[tuple[str, str], bool],
) -> bool:
    ...
```

- [ ] **Step 2: 先只接入一条明确规则**

```python
if recommended_action == RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY:
    return True
```

查询口径固定为：同一 `session_id + trade_date + symbol` 下，存在 `direction='sell'` 且 `trade.extra.recommended_action == 'block_symbol_today'` 的记录。

- [ ] **Step 3: 用该 helper 替换当前“仓位不足自由文本阻断”逻辑**

```python
if _should_skip_symbol_for_recommended_action(...):
    continue
```

要求：

- 不再依赖 reason 文本做核心判断
- 只作用于卖出相关 intraday 路径
- 保留 tick 内 cache，避免同一 symbol 重复查库

- [ ] **Step 4: 对这一步做静态校验**

Run:

```bash
python3 -m py_compile app/services/paper_trading_intraday.py app/services/paper_trading_service.py
uv run ruff check app/services/paper_trading_intraday.py app/services/paper_trading_service.py
```

Expected: 无语法错误，ruff 通过。

### Task 4: API / DTO / 前端展示结构化结果

**Files:**
- Modify: `app/schemas/paper_trading.py`
- Modify: `app/api/paper_trading.py`
- Modify: `app/static/app.js`

- [ ] **Step 1: 在 `PaperTradeDTO` 新增字段**

```python
rejection_reason: str | None = None
rejection_category: str | None = None
recommended_action: str | None = None
ord_rej_reason: int | None = None
ord_rej_reason_detail: str | None = None
```

- [ ] **Step 2: 在 `list_trades()` 中从 `trade.extra` 提取并回填 DTO 字段**

```python
outcome = extract_trade_execution_outcome(trade)
data["rejection_reason"] = outcome["rejection_reason"]
data["rejection_category"] = outcome["rejection_category"]
data["recommended_action"] = outcome["recommended_action"]
data["ord_rej_reason"] = outcome["ord_rej_reason"]
data["ord_rej_reason_detail"] = outcome["ord_rej_reason_detail"]
```

- [ ] **Step 3: 在前端补最小展示映射**

```javascript
function getTradeRejectionCategoryLabel(category) {
    const labels = {
        position_insufficient: "持仓不足",
        funds_insufficient: "资金不足",
        price_invalid: "价格不合法",
        network_error: "网络异常",
        rate_limited: "请求限频",
        unknown_broker_reject: "券商拒单",
    };
    return labels[category] || "—";
}
```

要求：

- 交易表状态列优先显示结构化类别标签
- 原始 `rejection_reason` / `ord_rej_reason_detail` 作为 `table-cell-sub` 次级说明
- 不新增样式文件改动，复用现有 `table-cell-sub`

- [ ] **Step 4: 做前后端静态校验**

Run:

```bash
python3 -m py_compile app/api/paper_trading.py app/schemas/paper_trading.py
uv run ruff check app/api/paper_trading.py app/schemas/paper_trading.py
node --check app/static/app.js
```

Expected: 无语法错误，ruff 通过，Node 语法检查通过。

### Task 5: 最终联调自检与收口

**Files:**
- Review: `app/services/bridge_adapter.py`
- Review: `app/services/paper_trading_service.py`
- Review: `app/services/paper_trading_intraday.py`
- Review: `app/api/paper_trading.py`
- Review: `app/schemas/paper_trading.py`
- Review: `app/static/app.js`

- [ ] **Step 1: 逐文件检查字段命名一致性**

需要确认的键名：

```text
rejection_reason
rejection_category
recommended_action
ord_rej_reason
ord_rej_reason_detail
error_code
```

- [ ] **Step 2: 运行最终静态校验组合**

Run:

```bash
python3 -m py_compile app/services/bridge_adapter.py app/services/paper_trading_service.py app/services/paper_trading_intraday.py app/api/paper_trading.py app/schemas/paper_trading.py
uv run ruff check app/services/bridge_adapter.py app/services/paper_trading_service.py app/services/paper_trading_intraday.py app/api/paper_trading.py app/schemas/paper_trading.py
node --check app/static/app.js
```

Expected: 全部通过。

- [ ] **Step 3: 对照 spec 做覆盖检查**

检查点：

- 原始结构化字段已贯通
- 分类器已落地
- intraday 已消费 `block_symbol_today`
- API / 前端已能展示结构化类别和原始原因

- [ ] **Step 4: 仅在用户明确要求时再提交与部署**

```bash
git status --short
```

Expected: 只看到本计划涉及文件改动；除非用户明确要求，否则此步不执行 `git commit` 与部署。

## 自检结果

- **Spec coverage:** 覆盖了 spec 中的三层目标：结构化贯通、统一分类、动作驱动；同时按 spec 约束分成 Phase 1/2 的最小实现闭环。
- **Placeholder scan:** 无 `TBD` / `TODO` / “后续再说” 类占位；所有关键字段名、动作名已显式写出。
- **Type consistency:** 全文统一使用 `rejection_category`、`recommended_action`、`ord_rej_reason`、`ord_rej_reason_detail`，未引入同义异名。
