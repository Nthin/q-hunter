"""模拟交易 sub-service 共享基类。

每个 sub-service（lifecycle / candidates / reconciler / orders / snapshot / daily）
通过 `self._service` 持有 facade `PaperTradingService` 的反向引用，从而共享：
- `self._service.db`（SQLAlchemy Session）
- `self._service.bridge`（gmtrade bridge HTTP 适配器）
- `self._service.provider`（AkshareProvider facade）
- `self._service.registry`（策略 registry）
- `self._service._get_event_provider()` / `_get_baostock_provider()` /
  `_get_xueqiu_provider()` / `_get_realtime_market_provider()`（懒加载 provider）
- 跨域 sub-service 互访：`self._service.candidates.xxx` /
  `self._service.orders.xxx` / `self._service.reconciler.xxx` /
  `self._service.snapshot.xxx` / `self._service.lifecycle.xxx` /
  `self._service.daily.xxx`

这种 back-ref 模式与 akshare facade 的 `_ProviderCache` 共享方式同构：sub-service
之间通过 facade 协调状态共享，跨 facade 实例不共享。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.services.paper_trading_service import PaperTradingService


class BasePaperSubService:
    """所有 paper trading sub-service 的共享基类。"""

    def __init__(self, service: "PaperTradingService") -> None:
        self._service = service

    @property
    def db(self) -> "Session":
        return self._service.db
