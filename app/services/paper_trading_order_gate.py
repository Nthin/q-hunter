"""账户级下单互斥门（order execution gate）。

为什么需要：账户级 profit sweep 结算会抬高 ``swept_total``（进而抬高 sizing 扣减
口径 ``capital_hold``），而日级买入循环在开始时只读一次 ``capital_hold``；反向地，
结算读 ``available_cash`` 时若正卡在"卖单已成交、买单还没下"的瞬间，会把马上要
花掉的现金当作自由现金锁进台账。两者必须互斥。

为什么不再用"daily worker 空闲"当门禁：那个粒度等于整个日级线程的生命周期，把
只读的评估段和收盘后纯缓存预热也算成"不能结算"，worker 一旦挂起当日结算会被永久
跳过；而 ``_recover_missed`` 的补执行下单又完全落在该门禁之外。本门只圈真正下单的
那几十秒，并覆盖所有下单入口。

行为约定：
- 下单侧 :meth:`hold_for_orders` 阻塞获取（结算只有秒级），超时后仍放行并告警——
  丢掉当日委托的代价远高于极窄的竞态窗口；
- 可重试的下单侧 :meth:`try_hold_for_orders` 拿不到门不放行：Phase 2 变现轮次由
  scheduler tick 内联调用且每轮都会重试，漏一轮无代价，既不能阻塞 tick 也不应强行
  放行；变现对账 / 人工强制关单同样只改写占用额度而非真正下单，短等后交给调用方
  报错重试；
- 结算侧 :meth:`try_hold_for_settlement` 非阻塞获取，拿不到即跳过，由后续
  scheduler tick 重试；
- 同线程可重入：scheduler 先圈住收盘对账，再进入 ``settle`` 内层获取同一把门；
- 持有超过 ``_STALE_SECONDS`` 视为持有线程挂死并强制回收，避免下单线程卡死把当日
  结算永久挡住（口径与 ``paper_trading_helpers._ExecutionGuard`` 一致）。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

# 持有超时：超过即视为持有线程挂死并强制回收
_STALE_SECONDS = 600.0
# 下单侧等待结算让出的上限；结算只有秒级，超时说明结算侧异常，此时放行下单
_ORDER_WAIT_SECONDS = 60.0
# 等待轮询上限，保证 stale 回收能被等待方及时感知
_WAIT_TICK_SECONDS = 1.0


class OrderExecutionGate:
    """账户级下单 / 结算互斥门（同线程可重入 + 持有超时自动回收）。"""

    def __init__(
        self, account_id: str, *, stale_seconds: float = _STALE_SECONDS
    ) -> None:
        self.account_id = account_id
        self._stale_seconds = stale_seconds
        self._cond = threading.Condition()
        self._owner_ident: int | None = None
        self._holder: str | None = None
        self._held_since: float = 0.0
        self._depth = 0
        self._orders_waited_seconds = 0.0
        self._orders_forced = 0
        self._orders_deferred = 0
        self._settlement_deferred = 0
        self._stale_reclaimed = 0
        self._last_holder: str | None = None

    # ---- 对外上下文 ---------------------------------------------------------

    @contextmanager
    def hold_for_orders(
        self, holder: str, *, wait_seconds: float = _ORDER_WAIT_SECONDS
    ) -> Iterator[float]:
        """下单段持有门，yield 实际等待秒数；拿不到也放行（只告警）。"""
        started = time.monotonic()
        acquired = self._acquire(holder, wait_seconds=wait_seconds)
        waited = time.monotonic() - started
        blocker = self._last_holder
        if not acquired:
            with self._cond:
                self._orders_forced += 1
            logger.error(
                "下单门等待 %.1fs 未获取（持有者=%s），仍继续下单 | account=%s holder=%s",
                waited,
                blocker,
                self.account_id,
                holder,
            )
        elif waited >= 1.0:
            with self._cond:
                self._orders_waited_seconds += waited
            logger.info(
                "下单门等待 %.1fs 后获取 | account=%s holder=%s",
                waited,
                self.account_id,
                holder,
            )
        try:
            yield waited
        finally:
            if acquired:
                self._release()

    @contextmanager
    def try_hold_for_orders(
        self, holder: str, *, wait_seconds: float = 0.0
    ) -> Iterator[bool]:
        """可重试的下单段持有门，yield 是否获取成功；失败方应跳过或报错重试。

        与 :meth:`hold_for_orders` 的区别是拿不到门**不放行**：适用于周期性触发、
        漏一轮无代价的下单入口（Phase 2 变现轮次），以及会改写占用额度的人工入口
        （变现对账 / 强制关单，由调用方短等后抛 409）。默认不阻塞调用线程。
        """
        blocker = self._last_holder
        acquired = self._acquire(holder, wait_seconds=wait_seconds)
        if not acquired:
            with self._cond:
                self._orders_deferred += 1
            logger.info(
                "可重试下单段让位（持有者=%s）| account=%s holder=%s",
                blocker,
                self.account_id,
                holder,
            )
        try:
            yield acquired
        finally:
            if acquired:
                self._release()

    @contextmanager
    def try_hold_for_settlement(self, holder: str) -> Iterator[bool]:
        """结算侧非阻塞持有门，yield 是否获取成功；失败方应跳过并等下一轮。"""
        blocker = self._last_holder
        acquired = self._acquire(holder, wait_seconds=0.0)
        if not acquired:
            with self._cond:
                self._settlement_deferred += 1
            logger.info(
                "结算让位于下单段（持有者=%s）| account=%s holder=%s",
                blocker,
                self.account_id,
                holder,
            )
        try:
            yield acquired
        finally:
            if acquired:
                self._release()

    # ---- 内部实现 -----------------------------------------------------------

    def _acquire(self, holder: str, *, wait_seconds: float) -> bool:
        ident = threading.get_ident()
        deadline = time.monotonic() + max(0.0, wait_seconds)
        with self._cond:
            while True:
                now = time.monotonic()
                if self._owner_ident == ident:
                    self._depth += 1
                    return True
                if self._owner_ident is None or self._reclaim_if_stale(now):
                    self._owner_ident = ident
                    self._holder = holder
                    self._held_since = now
                    self._depth = 1
                    self._last_holder = holder
                    return True
                remaining = deadline - now
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, _WAIT_TICK_SECONDS))

    def _reclaim_if_stale(self, now: float) -> bool:
        """判定并回收挂死持有者；调用方必须已持有 ``self._cond``。"""
        if self._held_since <= 0 or (now - self._held_since) < self._stale_seconds:
            return False
        logger.warning(
            "下单门已持有 %.0fs（>%.0fs）判定挂死，强制回收 | account=%s holder=%s",
            now - self._held_since,
            self._stale_seconds,
            self.account_id,
            self._holder,
        )
        self._stale_reclaimed += 1
        self._owner_ident = None
        self._holder = None
        self._held_since = 0.0
        self._depth = 0
        return True

    def _release(self) -> None:
        ident = threading.get_ident()
        with self._cond:
            if self._owner_ident != ident:
                # 已被 stale 回收或已被其它线程接管：不改状态
                return
            self._depth -= 1
            if self._depth > 0:
                return
            self._owner_ident = None
            self._holder = None
            self._held_since = 0.0
            self._depth = 0
            self._cond.notify_all()

    # ---- 观测 ---------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        with self._cond:
            held = self._owner_ident is not None
            return {
                "account_id": self.account_id,
                "held_by": self._holder if held else None,
                "held_seconds": (
                    round(time.monotonic() - self._held_since, 1)
                    if held and self._held_since > 0
                    else None
                ),
                "orders_waited_seconds": round(self._orders_waited_seconds, 1),
                "orders_forced": self._orders_forced,
                "orders_deferred": self._orders_deferred,
                "settlement_deferred": self._settlement_deferred,
                "stale_reclaimed": self._stale_reclaimed,
            }


_GATES_LOCK = threading.Lock()
_GATES: dict[str, OrderExecutionGate] = {}


def get_order_execution_gate(account_id: str) -> OrderExecutionGate:
    """按账户取单例门；``account_id`` 需由调用方用 ``resolve_account_id`` 归一。"""
    key = str(account_id or "default")
    with _GATES_LOCK:
        gate = _GATES.get(key)
        if gate is None:
            gate = OrderExecutionGate(key)
            _GATES[key] = gate
        return gate
