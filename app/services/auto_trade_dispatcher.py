from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from app.db.base import SessionLocal, ensure_runtime_schema
from app.db.models import (
    BrokerSimulatorConfig,
    BrokerSimulatorOrder,
    EventInstance,
    PaperTrade,
    TRADING_MODE_AUTO,
    TRADING_MODE_MANUAL,
    TRADING_MODE_PAPER,
)


class AutoTradeDispatchResult:
    """Result of a dispatch operation."""

    def __init__(
        self,
        *,
        success: bool,
        trading_mode: str,
        route: str,
        message: str,
        event_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.success = success
        self.trading_mode = trading_mode
        self.route = route
        self.message = message
        self.event_id = event_id
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "trading_mode": self.trading_mode,
            "route": self.route,
            "message": self.message,
            "event_id": self.event_id,
            "detail": self.detail,
        }


class AutoTradeDispatcher:
    """根据当前 trading_mode 自动路由策略触发的模拟交易。

    - manual: 将事件标记为待确认，在模拟交易控制台"待确认"Tab 中展示
    - auto:   安全阈值校验后自动调用 submit_event 提交到 MyQuant
    - paper:  自动调用 PaperTradingService 做本地模拟
    """

    def dispatch(self, event_id: int) -> AutoTradeDispatchResult:
        ensure_runtime_schema()
        with SessionLocal() as session:
            config = self._get_preferred_config(session)
            trading_mode = config.trading_mode if config else TRADING_MODE_MANUAL

            event = session.get(EventInstance, event_id)
            if event is None:
                return AutoTradeDispatchResult(
                    success=False,
                    trading_mode=trading_mode,
                    route="none",
                    message=f"事件 {event_id} 不存在。",
                    event_id=event_id,
                )

            if trading_mode == TRADING_MODE_MANUAL:
                return self._route_manual(session, config, event)
            elif trading_mode == TRADING_MODE_AUTO:
                return self._route_auto(session, config, event)
            elif trading_mode == TRADING_MODE_PAPER:
                return self._route_paper(session, config, event)
            else:
                return AutoTradeDispatchResult(
                    success=False,
                    trading_mode=trading_mode,
                    route="unknown",
                    message=f"未知的交易模式：{trading_mode}",
                    event_id=event_id,
                )

    def _route_manual(
        self, session, config, event: EventInstance
    ) -> AutoTradeDispatchResult:
        """manual 模式：确认事件有对应的 PaperTrade，在待确认列表中展示。"""
        trade = session.execute(
            select(PaperTrade).where(PaperTrade.event_id == event.id)
        ).scalar_one_or_none()

        if trade is None:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_MANUAL,
                route="manual",
                message="当前事件暂无策略快照，无法加入待确认队列。",
                event_id=event.id,
            )

        already_submitted = session.execute(
            select(BrokerSimulatorOrder).where(
                BrokerSimulatorOrder.event_id == event.id
            )
        ).scalar_one_or_none()
        if already_submitted is not None:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_MANUAL,
                route="manual",
                message="当前事件已提交到外部模拟盘，无需重复操作。",
                event_id=event.id,
            )

        return AutoTradeDispatchResult(
            success=True,
            trading_mode=TRADING_MODE_MANUAL,
            route="manual",
            message="事件已加入待确认队列，请在模拟交易控制台中确认提交。",
            event_id=event.id,
            detail={"symbol": trade.symbol, "quantity": trade.quantity},
        )

    def _route_auto(
        self, session, config, event: EventInstance
    ) -> AutoTradeDispatchResult:
        """auto 模式：安全阈值校验 + 自动提交到 MyQuant。"""
        if config is None or not config.enabled:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_AUTO,
                route="auto",
                message="自动模式需要先启用仿真交易接入并配置 MyQuant 连接。",
                event_id=event.id,
            )

        trade = session.execute(
            select(PaperTrade).where(PaperTrade.event_id == event.id)
        ).scalar_one_or_none()
        if trade is None or trade.trade_status != "closed" or trade.quantity <= 0:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_AUTO,
                route="auto",
                message="当前事件未形成可提交的模拟盘委托。",
                event_id=event.id,
            )

        # 安全阈值校验
        threshold_error = self._check_auto_thresholds(session, config, trade)
        if threshold_error:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_AUTO,
                route="auto",
                message=threshold_error,
                event_id=event.id,
            )

        # 通过校验，调用 SimulatorIntegrationService.submit_event
        from app.services.simulator_integration_service import SimulatorIntegrationService

        try:
            svc = SimulatorIntegrationService()
            result = svc.submit_event(event.id)
            return AutoTradeDispatchResult(
                success=True,
                trading_mode=TRADING_MODE_AUTO,
                route="auto",
                message=f"事件 {event.id} 已自动提交到 MyQuant 外部模拟盘。",
                event_id=event.id,
                detail={"simulator_message": result.message},
            )
        except ValueError as exc:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_AUTO,
                route="auto",
                message=f"自动提交失败：{exc}",
                event_id=event.id,
            )

    def _route_paper(
        self, session, config, event: EventInstance
    ) -> AutoTradeDispatchResult:
        """paper 模式：本地纸面交易模拟。"""
        trade = session.execute(
            select(PaperTrade).where(PaperTrade.event_id == event.id)
        ).scalar_one_or_none()

        if trade is not None:
            return AutoTradeDispatchResult(
                success=True,
                trading_mode=TRADING_MODE_PAPER,
                route="paper",
                message="纸面交易记录已存在，可在收益评估中查看。",
                event_id=event.id,
                detail={
                    "symbol": trade.symbol,
                    "quantity": trade.quantity,
                    "pnl": trade.pnl,
                },
            )

        # 触发 PaperTradingService 重建（简化处理：对单个事件生成交易记录）
        from app.services.paper_trading_service import PaperTradingService

        svc = PaperTradingService()
        created = svc.rebuild_from_events(session)
        session.commit()

        trade = session.execute(
            select(PaperTrade).where(PaperTrade.event_id == event.id)
        ).scalar_one_or_none()

        if trade is None:
            return AutoTradeDispatchResult(
                success=False,
                trading_mode=TRADING_MODE_PAPER,
                route="paper",
                message="纸面交易模拟未能为当前事件生成交易记录。",
                event_id=event.id,
            )

        return AutoTradeDispatchResult(
            success=True,
            trading_mode=TRADING_MODE_PAPER,
            route="paper",
            message="纸面交易模拟已完成。",
            event_id=event.id,
            detail={
                "symbol": trade.symbol,
                "quantity": trade.quantity,
                "pnl": trade.pnl,
            },
        )

    def _check_auto_thresholds(
        self, session, config: BrokerSimulatorConfig, trade: PaperTrade
    ) -> str | None:
        """安全阈值校验，返回 None 表示通过，否则返回错误信息。"""
        # 单笔金额上限
        if config.auto_max_amount is not None and trade.entry_price and trade.quantity:
            order_amount = trade.entry_price * trade.quantity
            if order_amount > config.auto_max_amount:
                return (
                    f"委托金额 {order_amount:.2f} 超过自动交易单笔上限 "
                    f"{config.auto_max_amount:.2f}，请手动确认。"
                )

        # 每日交易次数上限
        if config.auto_max_daily_trades is not None:
            today_start = datetime.now(timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            today_count = (
                session.execute(
                    select(BrokerSimulatorOrder)
                    .where(BrokerSimulatorOrder.submitted_at >= today_start)
                )
                .scalars()
                .all()
            )
            if len(today_count) >= config.auto_max_daily_trades:
                return (
                    f"今日已提交 {len(today_count)} 笔，达到每日上限 "
                    f"{config.auto_max_daily_trades} 笔。"
                )

        return None

    @staticmethod
    def _get_preferred_config(session) -> BrokerSimulatorConfig | None:
        return session.execute(
            select(BrokerSimulatorConfig).order_by(
                BrokerSimulatorConfig.id.desc()
            )
        ).scalar_one_or_none()
