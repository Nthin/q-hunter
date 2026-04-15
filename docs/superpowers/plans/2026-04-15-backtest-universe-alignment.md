# Backtest Universe Alignment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Align backtest universe handling with paper-trading defaults so that backtest `scope="all"`, board filters, stock filters, and catalog output only include沪深主板 (`sh_main`, `sz_main`).

**Architecture:** Reuse the existing board-classification and coarse-candidate filtering semantics from `strategy_runtime.py`, expose the main-board allowlist as a shared constant, and tighten all backtest universe entry points to that shared allowlist. Add a focused unit test file that characterizes catalog filtering and universe resolution behavior before touching implementation.

**Tech Stack:** Python 3.13, FastAPI service layer, SQLAlchemy service objects, pandas DataFrame inputs, pytest via uv.

---

## File Map

- Modify: `pyproject.toml`
  - Add `pytest` as a dev dependency so the new focused unit test can run under the existing `uv` workflow.
- Modify: `uv.lock`
  - Refresh lockfile after adding the dev dependency.
- Modify: `app/services/strategy_runtime.py`
  - Promote the default main-board allowlist to a shared exported constant reused by both coarse filtering and backtest universe parsing.
- Modify: `app/services/backtest_service.py`
  - Tighten `get_universe_catalog()` and `_resolve_universe_symbols()` so all backtest universe paths filter to the shared main-board allowlist.
- Create: `tests/services/test_backtest_universe_alignment.py`
  - Add focused tests for catalog output, `scope="all"`, and manual `boards` / `stocks` filtering.

### Task 1: Add a focused regression test for backtest universe alignment

**Files:**
- Modify: `pyproject.toml`
- Modify: `uv.lock`
- Create: `tests/services/test_backtest_universe_alignment.py`

- [ ] **Step 1: Add pytest as a dev dependency**

Update `pyproject.toml` to include a dev dependency section like this:

```toml
[dependency-groups]
dev = [
    "pytest>=8.3.0",
]
```

If `pyproject.toml` already has a `[dependency-groups]` section by the time you execute this plan, append `pytest>=8.3.0` to the existing `dev` group instead of creating a duplicate section.

- [ ] **Step 2: Refresh the lockfile**

Run:

```bash
uv lock
```

Expected: `uv.lock` is updated with pytest and its transitive dev dependencies, with no resolver error.

- [ ] **Step 3: Write the failing regression test file**

Create `tests/services/test_backtest_universe_alignment.py` with this content:

```python
import pandas as pd

from app.services.backtest_service import BacktestService
from app.services.data.provider_base import ProviderResult, ProviderStatus


class StubProvider:
    provider_name = "stub"

    def __init__(self, stock_df: pd.DataFrame) -> None:
        self._stock_df = stock_df

    def get_stock_list(self) -> ProviderResult:
        return ProviderResult(status=ProviderStatus.OK, data=self._stock_df)


def _make_stock_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"code": "600000", "name": "浦发银行"},
            {"code": "000001", "name": "平安银行"},
            {"code": "300750", "name": "宁德时代"},
            {"code": "688001", "name": "华兴源创"},
            {"code": "430001", "name": "北交样本"},
        ]
    )


def _make_service() -> BacktestService:
    return BacktestService(db=None, provider=StubProvider(_make_stock_df()))


def test_get_universe_catalog_only_returns_main_board_symbols() -> None:
    catalog = _make_service().get_universe_catalog()

    assert [item["code"] for item in catalog] == ["000001", "600000"]
    assert {item["board"] for item in catalog} == {"sh_main", "sz_main"}


def test_resolve_universe_symbols_scope_all_only_keeps_main_board() -> None:
    service = _make_service()
    symbols = service._resolve_universe_symbols({"scope": "all"}, _make_stock_df())

    assert symbols == ["000001", "600000"]


def test_resolve_universe_symbols_drops_non_main_board_boards_and_stocks() -> None:
    service = _make_service()
    symbols = service._resolve_universe_symbols(
        {
            "scope": "custom",
            "boards": ["chinext", "bse"],
            "stocks": ["300750", "688001", "600000"],
        },
        _make_stock_df(),
    )

    assert symbols == ["600000"]
```

- [ ] **Step 4: Run the focused test to verify it fails before the code change**

Run:

```bash
uv run pytest tests/services/test_backtest_universe_alignment.py -q
```

Expected: FAIL. At least these assertions should fail before implementation:
- catalog currently still includes `300750`, `688001`, and `430001`
- `scope="all"` currently returns all recognized boards
- custom `stocks` currently still allow non-main-board symbols through

- [ ] **Step 5: Commit the red test baseline**

Run:

```bash
git add pyproject.toml uv.lock tests/services/test_backtest_universe_alignment.py
git commit -m "test: cover backtest universe alignment"
```

Expected: commit succeeds with only dependency/test scaffolding staged.

### Task 2: Tighten backtest universe parsing to the shared main-board allowlist

**Files:**
- Modify: `app/services/strategy_runtime.py`
- Modify: `app/services/backtest_service.py`
- Test: `tests/services/test_backtest_universe_alignment.py`

- [ ] **Step 1: Expose the shared main-board allowlist from `strategy_runtime.py`**

Update the top of `app/services/strategy_runtime.py` from:

```python
DEFAULT_COARSE_CANDIDATE_LIMIT = 300
_DEFAULT_ALLOWED_BOARDS = {"sh_main", "sz_main"}
_SELECTION_FILTER_BOARD_KEYS = {
    "sh_main",
    "sz_main",
    "chinext",
    "star",
    "bse",
}
```

to:

```python
DEFAULT_COARSE_CANDIDATE_LIMIT = 300
DEFAULT_ALLOWED_BOARDS = frozenset({"sh_main", "sz_main"})
_SELECTION_FILTER_BOARD_KEYS = {
    "sh_main",
    "sz_main",
    "chinext",
    "star",
    "bse",
}
```

and update the later coarse-filter assignment from:

```python
allowed_boards = selected_boards or _DEFAULT_ALLOWED_BOARDS
```

to:

```python
allowed_boards = selected_boards or DEFAULT_ALLOWED_BOARDS
```

This keeps current coarse filtering behavior unchanged while making the default supported board set reusable from backtest code.

- [ ] **Step 2: Import the shared allowlist in `backtest_service.py`**

Update the `app.services.strategy_runtime` import block in `app/services/backtest_service.py` from:

```python
from app.services.strategy_runtime import (
    build_group_snapshot,
    classify_board,
    compute_sector_stats,
    compute_reserved_cash,
    evaluate_symbol_strategies,
    extract_stock_entries,
    filter_coarse_candidates,
    is_symbol_in_cooldown,
    resolve_strategy_data_requirements,
)
```

to:

```python
from app.services.strategy_runtime import (
    DEFAULT_ALLOWED_BOARDS,
    build_group_snapshot,
    classify_board,
    compute_sector_stats,
    compute_reserved_cash,
    evaluate_symbol_strategies,
    extract_stock_entries,
    filter_coarse_candidates,
    is_symbol_in_cooldown,
    resolve_strategy_data_requirements,
)
```

and update the board-key constant from:

```python
_UNIVERSE_BOARD_KEYS: set[str] = {
    "sh_main",
    "sz_main",
    "chinext",
    "star",
    "bse",
}
```

to:

```python
_UNIVERSE_BOARD_KEYS: set[str] = set(DEFAULT_ALLOWED_BOARDS)
```

This makes the backtest universe entry points share the same supported-board source of truth as the coarse candidate filter.

- [ ] **Step 3: Filter catalog output to the supported main-board set**

Update `get_universe_catalog()` in `app/services/backtest_service.py` from:

```python
        for code, name in extract_stock_entries(result.data):
            board = classify_board(code)
            if board is None:
                continue
            catalog.append({"code": code, "name": name, "board": board})
```

to:

```python
        for code, name in extract_stock_entries(result.data):
            board = classify_board(code)
            if board is None or board not in _UNIVERSE_BOARD_KEYS:
                continue
            catalog.append({"code": code, "name": name, "board": board})
```

This ensures the catalog only exposes symbols that the backtest engine will actually accept.

- [ ] **Step 4: Tighten `_resolve_universe_symbols()` for `scope="all"` and manual `stocks`**

Replace the body of `_resolve_universe_symbols()` in `app/services/backtest_service.py` with this version:

```python
    def _resolve_universe_symbols(
        self, universe: dict[str, Any], stock_df: Any
    ) -> list[str]:
        """将 universe 选择解析为最终 symbol 列表。"""
        entries = extract_stock_entries(stock_df)
        code_to_board: dict[str, str] = {}
        for code, _ in entries:
            board = classify_board(code)
            if board is not None:
                code_to_board[code] = board

        scope = str(universe.get("scope") or "all").lower()
        selected_boards = {
            str(board).strip().lower()
            for board in (universe.get("boards") or [])
            if str(board).strip().lower() in _UNIVERSE_BOARD_KEYS
        }
        selected_stocks: set[str] = set()
        for stock in universe.get("stocks") or []:
            raw = str(stock).strip()
            if not raw:
                continue
            normalized = raw.zfill(6)
            if (
                len(normalized) == 6
                and normalized.isdigit()
                and code_to_board.get(normalized) in _UNIVERSE_BOARD_KEYS
            ):
                selected_stocks.add(normalized)

        if scope == "all":
            return sorted(
                code
                for code, board in code_to_board.items()
                if board in _UNIVERSE_BOARD_KEYS
            )

        symbols: set[str] = set()
        if selected_boards:
            symbols.update(
                code
                for code, board in code_to_board.items()
                if board in selected_boards
            )
        symbols.update(selected_stocks)
        return sorted(symbols)
```

This preserves the current method contract while tightening every backtest universe input path to沪深主板 only.

- [ ] **Step 5: Run the focused regression test and make it pass**

Run:

```bash
uv run pytest tests/services/test_backtest_universe_alignment.py -q
```

Expected: PASS with `3 passed`.

- [ ] **Step 6: Commit the implementation**

Run:

```bash
git add app/services/strategy_runtime.py app/services/backtest_service.py tests/services/test_backtest_universe_alignment.py pyproject.toml uv.lock
git commit -m "fix: align backtest universe with paper trading"
```

Expected: commit succeeds with the shared allowlist export, tighter backtest filtering, and the regression test.

### Task 3: Do final static verification and document the industry research output in the handoff

**Files:**
- Modify: none
- Test: `tests/services/test_backtest_universe_alignment.py`

- [ ] **Step 1: Run focused static diagnostics on the touched Python files**

Run:

```bash
python -m py_compile app/services/strategy_runtime.py app/services/backtest_service.py tests/services/test_backtest_universe_alignment.py
```

Expected: no output and zero exit status.

- [ ] **Step 2: Run workspace diagnostics**

Run the editor/LSP diagnostics check for:

```text
app/services/strategy_runtime.py
app/services/backtest_service.py
tests/services/test_backtest_universe_alignment.py
```

Expected: no new errors introduced by the universe-alignment change.

- [ ] **Step 3: Re-run the focused test one more time after diagnostics**

Run:

```bash
uv run pytest tests/services/test_backtest_universe_alignment.py -q
```

Expected: still PASS with `3 passed`.

- [ ] **Step 4: Capture the industry research summary in the execution handoff**

Include these points in the final handoff message after implementation:

```text
行业常见做法不是“全市场逐 tick 全量扫描”，而是：
1. 粗筛 -> 精筛两阶段股票池（QuantConnect、Zipline Pipeline）
2. 定时刷新 universe，而不是每个 tick 重算（QuantConnect、JoinQuant、RiceQuant）
3. 只订阅少量优先级股票的实时流，其余股票走轮询或离线筛选（vn.py、Alpaca、自建系统）
4. 对高成本数据做缓存、限流、异步队列和降级处理
5. 通过指数成分股、流动性白名单、观察池先收缩范围，再进入盘中评估
```

This step is complete only when the execution handoff explicitly connects those industry patterns back to the current q-hunter risk profile.

- [ ] **Step 5: Commit the verification checkpoint**

Run:

```bash
git add app/services/strategy_runtime.py app/services/backtest_service.py tests/services/test_backtest_universe_alignment.py pyproject.toml uv.lock
git commit -m "chore: verify backtest universe alignment"
```

Expected: final verification commit succeeds if the workflow requires a separate checkpoint commit; if the repository convention prefers a single implementation commit, skip this step and note that Task 2 already produced the final commit.

## Self-Review Checklist

- Spec coverage: this plan covers shared board semantics, `scope="all"`, `universe/options`, `boards`, `stocks`, and post-change verification.
- Placeholder scan: no `TODO` / `TBD` placeholders remain; every code-edit step contains concrete snippets.
- Type consistency: `DEFAULT_ALLOWED_BOARDS`, `_UNIVERSE_BOARD_KEYS`, `get_universe_catalog()`, and `_resolve_universe_symbols()` use one consistent naming and responsibility split.
