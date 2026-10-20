"""R9/X1 契约修订验证（2026-10-20，方案 §8.4 路径 b）。

背景：X3 修复后 time-stop/avoid 退出派单落在 HOLD/BLOCK_NEW_ENTRY 行，
`close_exit_dispatch` 旧行为只 merge dispatch、不链接卖单 → 当日 10 笔卖单
0 条 exit/reduce 行、A2x 空集通过（10-20 实测 X1）。

新契约：outcome ∈ {ordered, submission_unknown}（真实下单）且既有行
`final_action ∉ {exit,reduce}` 时，改写该行 final_action 并写 linked_trade_id，
dispatch payload 记录 `original_final_action`；blocked outcome 不改写。

用 FakeService/FakeSnapshot 复现四种场景（不连数据库）：
  1) ordered 落在 hold 行 → 改写 exit + 链接 + original_final_action；
  2) no_sellable_qty 落在 hold 行 → 保持 hold，不链接（不下单就不是退出决策）；
  3) ordered 无既有行 → 新建 exit 行；
  4) ordered 落在已有 exit 行 → 只补 dispatch，不改写、不重复链接。
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from app.services.paper_trading_helpers import (  # noqa: E402
    DISPATCH_OUTCOME_NO_SELLABLE_QTY,
    DISPATCH_OUTCOME_ORDERED,
    close_exit_dispatch,
)


class _Query:
    def __init__(self, decision: Any) -> None:
        self._decision = decision

    def filter(self, *_a: Any, **_kw: Any) -> "_Query":
        return self

    def order_by(self, *_a: Any) -> "_Query":
        return self

    def first(self) -> Any:
        return self._decision


class _DB:
    def __init__(self, decision: Any) -> None:
        self._decision = decision

    def query(self, *_a: Any) -> _Query:
        return _Query(self._decision)

    def rollback(self) -> None:
        pass


class _Snapshot:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def merge_decision_snapshot_extra(
        self,
        session_id: int,
        symbol: str,
        decision_time: Any,
        patch: dict[str, Any],
        *,
        create_if_missing: bool = False,
        final_action: str | None = None,
        commit: bool = True,
        linked_trade_id: int | None = None,
    ) -> bool:
        self.calls.append(
            {
                "patch": patch,
                "create_if_missing": create_if_missing,
                "final_action": final_action,
                "linked_trade_id": linked_trade_id,
            }
        )
        return True


class _Service:
    def __init__(self, decision: Any) -> None:
        self.db = _DB(decision)
        self.snapshot = _Snapshot()


class _Decision:
    def __init__(self, final_action: str) -> None:
        self.final_action = final_action


class _Trade:
    id = 15581


DT = datetime(2026, 10, 20, 1, 46, tzinfo=timezone.utc)


def _run(case: str, decision: Any, outcome: str, action: str = "exit") -> None:
    service = _Service(decision)
    ok = close_exit_dispatch(
        service,
        5,
        "002531",
        DT,
        action=action,
        outcome=outcome,
        trade=_Trade(),
    )
    call = service.snapshot.calls[-1]
    dispatch = call["patch"]["dispatch"]
    print(
        f"  {case}: ok={ok} final_action={call['final_action']!r} "
        f"linked={call['linked_trade_id']} original={dispatch.get('original_final_action')}"
    )
    return None


print("=== 1) ordered 落在 hold 行（10-20 002531 场景）===")
_run("hold+ordered", _Decision("hold"), DISPATCH_OUTCOME_ORDERED)

print("=== 2) no_sellable_qty 落在 hold 行（blocked 不改写）===")
_run("hold+blocked", _Decision("hold"), DISPATCH_OUTCOME_NO_SELLABLE_QTY)

print("=== 3) ordered 无既有行（新建 exit）===")
_run("missing+ordered", None, DISPATCH_OUTCOME_ORDERED)

print("=== 4) ordered 落在已有 exit 行（只补 dispatch）===")
_run("exit+ordered", _Decision("exit"), DISPATCH_OUTCOME_ORDERED)

print("\n=== 断言 ===")
svc = _Service(_Decision("hold"))
close_exit_dispatch(
    svc,
    5,
    "002531",
    DT,
    action="exit",
    outcome=DISPATCH_OUTCOME_ORDERED,
    trade=_Trade(),
)
c = svc.snapshot.calls[-1]
assert c["final_action"] == "exit", "hold 行真实下单必须改写为 exit"
assert c["linked_trade_id"] == 15581, "必须链接卖单"
assert c["patch"]["dispatch"]["original_final_action"] == "hold", "必须记录原动作"

svc = _Service(_Decision("hold"))
close_exit_dispatch(
    svc,
    5,
    "002531",
    DT,
    action="exit",
    outcome=DISPATCH_OUTCOME_NO_SELLABLE_QTY,
    trade=_Trade(),
)
c = svc.snapshot.calls[-1]
assert c["final_action"] is None, "blocked 不得改写 final_action"
assert c["linked_trade_id"] is None, "blocked 不得链接"
assert "original_final_action" not in c["patch"]["dispatch"], "blocked 不记录 original"

svc = _Service(_Decision("exit"))
close_exit_dispatch(
    svc,
    5,
    "002531",
    DT,
    action="exit",
    outcome=DISPATCH_OUTCOME_ORDERED,
    trade=_Trade(),
)
c = svc.snapshot.calls[-1]
assert c["final_action"] is None, "已是 exit 行不改写"
assert c["linked_trade_id"] == 15581, "已是 exit 行仍应补链接"
print("全部断言通过")
