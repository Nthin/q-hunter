"""模拟交易会话生命周期 sub-service。

负责：
- 会话创建 / 暂停 / 恢复 / 关闭。
- `get_session` 公共加载器（替换原 `_get_session`）。
- `build_run_snapshots` 构建会话级 5 类运行快照。

跨域调用：
- `create_session` 通过 `self._build_run_snapshots(...)` 构建会话快照。
- `pause_session` / `resume_session` / `close_session` 仅访问 db，无跨域。
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import settings
from app.db.models import (
    PaperDailySnapshot,
    PaperTradingSession,
    StrategyGroup,
    StrategyGroupMember,
)
from app.domain.strategies.base import StrategyStatus
from app.services.field_data_contracts import (
    summarize_contract_violation_audit_matrix,
)
from app.services.paper_trading_base import (
    SERVICE_LAYER_L0_FOUNDATION,
    BasePaperSubService,
)
from app.services.paper_trading_generation import (
    build_behavior_config_payload,
    build_generation,
)
from app.services.paper_trading_helpers import _utc_now
from app.services.strategy_runtime import build_group_snapshot

logger = logging.getLogger(__name__)


class LifecycleService(BasePaperSubService):
    """会话生命周期 sub-service。

    Phase B-16 layering（差距报告 3.4）：L0 foundation。只读 facade 共享资源
    （db / bridge / provider / registry），不调用任何其它 sub-service。
    """

    SERVICE_LAYER = SERVICE_LAYER_L0_FOUNDATION
    ALLOWED_CROSS_CALLS = frozenset()

    def get_session(self, session_id: int) -> PaperTradingSession:
        session = self.db.get(PaperTradingSession, session_id)
        if session is None:
            raise ValueError(f"模拟交易会话 {session_id} 不存在")
        return session

    def create_session(
        self,
        group_id: int,
        max_loss_budget: float = 0.0,
    ) -> PaperTradingSession:
        """创建模拟交易会话。

        max_loss_budget: 最大可承受亏损额度，0 表示不限制。
        baseline_equity 和 current_cash 从掘金账户实时获取。
        """
        group = self.db.get(StrategyGroup, group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        existing_active = (
            self.db.query(PaperTradingSession)
            .filter(
                PaperTradingSession.status == "active",
                PaperTradingSession.group_id == group_id,
            )
            .first()
        )
        if existing_active is not None:
            raise ValueError(
                f"当前策略组 {group_id} 已有 active 模拟交易会话 {existing_active.id}，请先暂停或关闭后再创建新的会话"
            )

        members = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )
        if not members:
            raise ValueError(f"策略组 {group_id} 没有已启用的成员")
        registry = self._service.registry
        executable_members = [
            member
            for member in members
            if (
                (meta := registry.get_meta(member.strategy_code)) is not None
                and meta.status == StrategyStatus.ENABLED
                and registry.get_instance(member.strategy_code) is not None
            )
        ]
        if not executable_members:
            raise ValueError(f"策略组 {group_id} 当前没有可执行的正式模拟盘策略")

        # 从掘金账户获取基准快照
        bridge_snap = self._service.bridge.get_account_snapshot()
        if bridge_snap is None:
            raise ValueError("无法连接掘金 bridge，不能创建模拟交易会话")
        baseline_equity = float(bridge_snap.get("total_equity", 0))
        current_cash = float(bridge_snap.get("available_cash", 0))
        if baseline_equity <= 0:
            raise ValueError(
                f"掘金账户总资产为 {baseline_equity}，无法创建模拟交易会话"
            )

        snapshots = self.build_run_snapshots(group, members, max_loss_budget)

        session = PaperTradingSession(
            group_id=group_id,
            status="active",
            group_snapshot=snapshots["group_snapshot"],
            strategy_fingerprints=snapshots["strategy_fingerprints"],
            provider_manifest=snapshots["provider_manifest"],
            action_policy_snapshot=snapshots["action_policy_snapshot"],
            input_manifest=snapshots["input_manifest"],
            initial_cash=baseline_equity,
            max_loss_budget=max_loss_budget,
            baseline_equity=baseline_equity,
            current_cash=current_cash,
            started_at=_utc_now(),
        )
        generation_payload = build_behavior_config_payload(
            group_snapshot=session.group_snapshot,
            strategy_fingerprints=session.strategy_fingerprints,
            action_policy_snapshot=session.action_policy_snapshot,
            max_loss_budget=session.max_loss_budget,
            baseline_equity=session.baseline_equity,
        )
        manifest = dict(session.input_manifest or {})
        manifest["config_generation"] = build_generation(
            payload=generation_payload,
            sequence=1,
            effective_from=session.started_at,
            reason="session_created",
        )
        manifest["config_generation_history"] = []
        session.input_manifest = manifest
        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)
        return session

    def pause_session(self, session_id: int) -> PaperTradingSession:
        """暂停会话。只有 active 可暂停。"""
        session = self.get_session(session_id)
        if session.status != "active":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法暂停")
        session.status = "paused"
        self.db.commit()
        self.db.refresh(session)
        return session

    def resume_session(self, session_id: int) -> PaperTradingSession:
        """恢复会话。只有 paused 可恢复。"""
        session = self.get_session(session_id)
        if session.status != "paused":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法恢复")

        existing_active = (
            self.db.query(PaperTradingSession)
            .filter(
                PaperTradingSession.status == "active",
                PaperTradingSession.group_id == session.group_id,
                PaperTradingSession.id != session_id,
            )
            .first()
        )
        if existing_active is not None:
            raise ValueError(
                f"当前策略组 {session.group_id} 已有 active 模拟交易会话 {existing_active.id}，请先暂停或关闭后再恢复该会话"
            )

        session.status = "active"
        self.db.commit()
        self.db.refresh(session)
        return session

    def close_session(self, session_id: int) -> PaperTradingSession:
        """关闭会话。active/paused 可关闭。计算 total_return 和 max_drawdown。"""
        session = self.get_session(session_id)
        if session.status not in ("active", "paused"):
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法关闭")

        session.status = "closed"
        session.closed_at = _utc_now()

        # 计算 total_return / max_drawdown：若会话存在已登记外部现金流事件，不得把入金/返投
        # 当成投资收益或回撤修复写入闭合指标；保持为 None 并在 manifest 留痕说明。
        manifest = dict(session.input_manifest or {})
        capital_events = [
            ev
            for ev in (manifest.get("capital_events") or [])
            if isinstance(ev, dict)
        ]
        if capital_events:
            session.total_return = None
            session.max_drawdown = None
            manifest["closed_metrics_status"] = "external_cash_flows_unadjusted_omitted"
            session.input_manifest = manifest
        else:
            # 计算 total_return（基于 baseline_equity）；跳过 portfolio_value<=0 的异常快照
            baseline = session.baseline_equity
            snapshots = (
                self.db.query(PaperDailySnapshot)
                .filter(PaperDailySnapshot.session_id == session_id)
                .order_by(PaperDailySnapshot.trade_date)
                .all()
            )
            valid_snapshots = [s for s in snapshots if (s.portfolio_value or 0) > 0]
            if baseline > 0 and valid_snapshots:
                session.total_return = (
                    valid_snapshots[-1].portfolio_value - baseline
                ) / baseline

            # 计算 max_drawdown
            if valid_snapshots:
                peak = baseline if baseline > 0 else valid_snapshots[0].portfolio_value
                max_dd = 0.0
                for s in valid_snapshots:
                    if s.portfolio_value > peak:
                        peak = s.portfolio_value
                    dd = (peak - s.portfolio_value) / peak if peak > 0 else 0.0
                    if dd > max_dd:
                        max_dd = dd
                session.max_drawdown = max_dd

        self.db.commit()
        self.db.refresh(session)
        return session

    def build_run_snapshots(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        max_loss_budget: float,
    ) -> dict[str, Any]:
        """构建五类运行快照。"""
        group_snapshot, strategy_fingerprints = build_group_snapshot(
            group=group,
            members=members,
            registry=self._service.registry,
        )

        # itick 为东财逐笔能力启用标签：只读配置，创建会话时不发网络探测。
        try:
            from app.services.data.itick_provider import ITickProvider

            itick_status = ITickProvider().backend_status()
        except Exception:  # noqa: BLE001 — manifest 不得因 provider import 失败阻断建会话
            itick_status = "unavailable"
        provider_manifest = {
            "akshare": "active",
            "baostock": "active",
            "cninfo": "active",
            "event_provider": "active",
            "itick": itick_status,
            "pytdx": "active" if settings.pytdx_enabled else "disabled",
        }
        action_policy_snapshot = group.action_policy or {}
        input_manifest = {
            "max_loss_budget": max_loss_budget,
            "group_id": group.id,
            "mode": "paper_trading",
            "intraday_enabled": settings.paper_trading_intraday_enabled,
            "contract_violation_audit_matrix": summarize_contract_violation_audit_matrix(
                []
            ),
        }

        return {
            "group_snapshot": group_snapshot,
            "strategy_fingerprints": strategy_fingerprints,
            "provider_manifest": provider_manifest,
            "action_policy_snapshot": action_policy_snapshot,
            "input_manifest": input_manifest,
        }
