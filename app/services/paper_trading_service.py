"""模拟交易服务 facade（T9）。

负责模拟交易会话的完整生命周期：创建 → 每日执行 → 持仓同步 → 订单对账
→ 暂停/恢复 → 关闭。gmtrade_bridge 是执行与账户状态唯一事实源，本服务
只做 tracking projection。

2026-05-07 起原 ~3670 行 `PaperTradingService` 上帝类按职责域拆为
1 base + 6 sub-service（lifecycle / candidates / reconciler / orders /
snapshot / daily）+ helpers 模块；本文件是聚合 facade，~120 行。

调用方使用：
- 实例化方式不变：`PaperTradingService(db)`。
- 访问 sub-service：`svc.lifecycle.create_session(...)` /
  `svc.daily.execute_daily(...)` / `svc.reconciler.sync_positions(...)` /
  `svc.candidates.warmup_enabled_group_candidate_snapshots(...)` /
  `svc.orders.place_buy_order(...)` / `svc.snapshot.create_daily_snapshot(...)`。
- `_get_event_provider` / `_get_baostock_provider` / `_get_xueqiu_provider`
  / `_get_realtime_market_provider` 仍是 facade 上的懒加载 provider 入口，
  供 sub-service 共用。

模块级 re-export：
- `build_selection_filter_hash` 从 `paper_trading_candidates` re-export，
  保持 `from app.services.paper_trading_service import build_selection_filter_hash`
  的兼容性（见 `strategy_group_service.py`）。
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.core.config import settings
from app.domain.strategies.registry import get_registry
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.akshare_provider import AkshareProvider
from app.services.paper_trading_attribution import AttributionService
from app.services.paper_trading_candidates import (
    CandidatePoolService,
    build_selection_filter_hash,
)
from app.services.paper_trading_comparison import ComparisonService
from app.services.paper_trading_daily import DailyRunService
from app.services.paper_trading_helpers import (  # re-exported helpers
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY,
    analyze_sellable_quantity_from_trade_log,
    classify_trade_submission_result,
    derive_trade_pnl_from_snapshot,
    estimate_sellable_quantity_from_trade_log,
    extract_trade_execution_outcome,
    make_trade_idempotency_prefix,
)
from app.services.paper_trading_lifecycle import LifecycleService
from app.services.paper_trading_orders import OrderPlacementService
from app.services.paper_trading_reconciler import OrderReconcilerService
from app.services.paper_trading_snapshot import DecisionSnapshotService

__all__ = [
    "PaperTradingService",
    "build_selection_filter_hash",
    # 公共 helper / 常量（被 api / intraday / 其他 service 直接 import）
    "ORDER_STATUS_SUBMISSION_UNKNOWN",
    "RECOMMENDED_ACTION_BLOCK_SYMBOL_TODAY",
    "analyze_sellable_quantity_from_trade_log",
    "classify_trade_submission_result",
    "derive_trade_pnl_from_snapshot",
    "estimate_sellable_quantity_from_trade_log",
    "extract_trade_execution_outcome",
    "make_trade_idempotency_prefix",
]


class PaperTradingService:
    """聚合 6 个职责域 sub-service 的 facade。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()
        self.registry = get_registry()
        self.bridge = BridgeAdapter(
            base_url=settings.gmtrade_bridge_base_url,
            bearer_token=settings.gmtrade_bridge_bearer_token,
            account_id=settings.gmtrade_bridge_account_id,
        )
        self._event_provider = None
        self._baostock_provider = None
        self._realtime_market_provider = None
        self._xueqiu_provider = None

        # Sub-services（顺序：被依赖者先行）
        self.lifecycle = LifecycleService(self)
        self.candidates = CandidatePoolService(self)
        self.reconciler = OrderReconcilerService(self)
        self.orders = OrderPlacementService(self)
        self.snapshot = DecisionSnapshotService(self)
        self.daily = DailyRunService(self)
        self.comparison = ComparisonService(self)
        self.attribution = AttributionService(self)

    # ------------------------------------------------------------------
    # 共享懒加载 provider 访问器（被各 sub-service 通过 self._service.* 调用）
    # ------------------------------------------------------------------

    def _get_event_provider(self):
        if self._event_provider is None:
            from app.services.data.event_provider import EventDataProvider

            self._event_provider = EventDataProvider()
        return self._event_provider

    def _get_baostock_provider(self):
        if self._baostock_provider is None:
            from app.services.data.baostock_provider import BaostockProvider

            self._baostock_provider = BaostockProvider()
        return self._baostock_provider

    def _get_xueqiu_provider(self):
        if self._xueqiu_provider is None:
            from app.services.data.xueqiu_provider import XueqiuProvider

            self._xueqiu_provider = XueqiuProvider()
        return self._xueqiu_provider

    def _get_realtime_market_provider(self):
        if self._realtime_market_provider is None:
            from app.services.data.realtime_market import RealtimeMarketDataProvider
            from app.services.data.sina_realtime_provider import SinaRealtimeProvider

            self._realtime_market_provider = RealtimeMarketDataProvider(
                bridge=self.bridge,
                akshare_provider=self.provider,
                baostock_factory=self._get_baostock_provider,
                sina_provider=SinaRealtimeProvider(),
            )
        return self._realtime_market_provider
