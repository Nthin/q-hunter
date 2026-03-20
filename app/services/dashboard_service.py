from sqlalchemy import desc, func, select

from app.db.base import SessionLocal
from app.db.models import EventInstance
from app.schemas.dashboard import DashboardSummary


class DashboardService:
    def get_summary(self) -> DashboardSummary:
        with SessionLocal() as session:
            total_events = session.execute(
                select(func.count()).select_from(EventInstance)
            ).scalar_one()
            high_severity_events = session.execute(
                select(func.count())
                .select_from(EventInstance)
                .where(
                    EventInstance.severity.is_not(None), EventInstance.severity >= 0.75
                )
            ).scalar_one()
            covered_symbols = session.execute(
                select(func.count(func.distinct(EventInstance.symbol)))
            ).scalar_one()
            top_event_type_row = session.execute(
                select(
                    EventInstance.event_type_code,
                    func.count().label("event_count"),
                )
                .group_by(EventInstance.event_type_code)
                .order_by(desc("event_count"), EventInstance.event_type_code.asc())
                .limit(1)
            ).first()

        return DashboardSummary(
            total_events=total_events,
            high_severity_events=high_severity_events,
            covered_symbols=covered_symbols,
            top_event_type=top_event_type_row[0] if top_event_type_row else None,
            strategy_hint=_build_strategy_hint(
                total_events=total_events,
                high_severity_events=high_severity_events,
            ),
        )


def _build_strategy_hint(total_events: int, high_severity_events: int) -> str:
    if total_events == 0:
        return "先初始化演示数据，验证事件生成、检索和策略提示链路。"
    if high_severity_events >= 4:
        return "高风险事件偏多，建议优先验证降频、延后执行和风险拦截策略。"
    if high_severity_events >= 1:
        return "存在重点风险窗口，建议先查看事件详情与对应策略提示。"
    return "当前风险温和，可先验证事件检索、详情联动和信号展示。"
