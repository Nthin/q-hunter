"""模拟交易决策快照 sub-service。

负责：
- `create_daily_snapshot`：每日收盘后从 bridge 拉账户快照（不可用则用本地持仓 close_price 估算），
  生成 `PaperDailySnapshot`（含 cash / 总市值 / daily_return / drawdown / 持仓快照）。
- `link_decision_snapshot_to_trade`：将新生成的 PaperTrade 按 `(session, symbol,
  decision_time)` 精确回填到对应的 DecisionSnapshot（禁止按 trade_date 猜同日行）。
- `purge_expired_decision_snapshots`：按 retention_days 批次清理过期 DecisionSnapshot
  （Phase B-11：避免 timescaledb 单分区无界增长）。

跨域调用：
- `create_daily_snapshot` 调 `service.reconciler.load_local_positions(...)` +
  `service.orders.get_close_price(...)`（bridge 不可用时的本地估算分支）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, select

from app.core.config import settings
from app.db.models import (
    DecisionSnapshot,
    PaperDailySnapshot,
    PaperTrade,
    PaperTradingSession,
)
from app.services.decision_snapshot_helper import trade_datetime_cst
from app.services.paper_trading_accounting import extract_trusted_account_capital
from app.services.paper_trading_base import (
    SERVICE_LAYER_L1_ATOMIC,
    BasePaperSubService,
)

logger = logging.getLogger(__name__)


def _to_utc_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _capital_event_effective_after_date(ev: dict[str, Any]) -> str | None:
    raw = ev.get("effective_after_snapshot_trade_date") or ev.get(
        "applied_after_snapshot_trade_date"
    )
    text = str(raw or "").strip()[:10]
    return text or None


def _capital_event_effective_date(ev: dict[str, Any]) -> str | None:
    text = str(ev.get("effective_date") or "").strip()[:10]
    return text or None


def _capital_event_applies_between(
    ev: dict[str, Any],
    prev_trade_date: str | None,
    trade_date: str,
) -> bool:
    """判断已登记外部现金流是否落在 (prev_trade_date, trade_date] 区间内。

    同时兼容：
    - 当日收盘后入金 / 次日盘前延期登记（eff <= anchor）：落在 anchor 之后的首个快照区间；
    - 显式指定未来/次日生效日（eff > anchor）：落在 eff 所属快照区间。
    """
    td = str(trade_date or "").strip()[:10]
    prev_td = str(prev_trade_date or "").strip()[:10] or None
    anchor = _capital_event_effective_after_date(ev)
    eff = _capital_event_effective_date(ev)
    if anchor and (not eff or eff <= anchor):
        return (prev_td is None or prev_td <= anchor) and td > anchor
    if eff:
        return (prev_td is None or prev_td < eff) and td >= eff
    return False


def _capital_event_has_taken_effect_by(
    ev: dict[str, Any],
    trade_date: str,
) -> bool:
    td = str(trade_date or "").strip()[:10]
    anchor = _capital_event_effective_after_date(ev)
    eff = _capital_event_effective_date(ev)
    if anchor and (not eff or eff <= anchor):
        return td > anchor
    if eff:
        return td >= eff
    return False


def _registered_external_cash_flows_for_snapshot(
    db: Any,
    session: PaperTradingSession,
    prev_snap: PaperDailySnapshot | None,
    trade_date: str,
) -> tuple[float, bool]:
    """汇总 (prev_snap.trade_date, trade_date] 区间内已登记的外部现金净流入，及当日是否已存在外部现金流。"""
    manifest = session.input_manifest if isinstance(session.input_manifest, dict) else {}
    raw_events = manifest.get("capital_events")
    prev_td = prev_snap.trade_date if prev_snap is not None else None
    seen_event_ids: set[str] = set()
    net_flow = 0.0
    has_any_effective = False

    if isinstance(raw_events, list):
        for ev in raw_events:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("event_id") or "").strip()
            if eid:
                if eid in seen_event_ids:
                    continue
                seen_event_ids.add(eid)
            amount = float(
                ev.get("total_cash_inflow")
                if ev.get("total_cash_inflow") is not None
                else (
                    float(ev.get("new_principal_amount") or 0.0)
                    + float(ev.get("reinvested_withdrawn_amount") or 0.0)
                )
            )
            if abs(amount) <= 1e-9:
                continue
            if _capital_event_has_taken_effect_by(ev, trade_date):
                has_any_effective = True
            if _capital_event_applies_between(ev, prev_td, trade_date):
                net_flow += amount

    # 补充检查已登记的账户级 AccountSweepEvent（仅针对未出现在 capital_events 中的事件，
    # 防止重复计入；并按 session/时间边界隔离，避免污染非目标/历史会话）。
    try:
        from app.db.models import AccountSweepEvent

        sweep_events = (
            db.query(AccountSweepEvent)
            .filter(
                AccountSweepEvent.event_type.in_(
                    ["capital_alignment", "deposit_adjust", "withdrawal_confirmed"]
                )
            )
            .order_by(AccountSweepEvent.created_at.asc(), AccountSweepEvent.id.asc())
            .all()
        )
    except Exception:  # noqa: BLE001 — 精简测试环境可能未建 sweep 表
        sweep_events = []

    prev_created_utc = _to_utc_aware(prev_snap.created_at) if prev_snap is not None else None
    session_started_utc = _to_utc_aware(session.started_at)
    td = str(trade_date or "").strip()[:10]
    for ev in sweep_events:
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        ev_key = str(
            getattr(ev, "idempotency_key", None)
            or payload.get("event_id")
            or getattr(ev, "event_uid", "")
            or ""
        ).strip()
        if ev_key and ev_key in seen_event_ids:
            continue
        ev_type = str(getattr(ev, "event_type", "") or "")
        if ev_type == "capital_alignment":
            if payload.get("session_id") != session.id:
                continue
            cb = payload.get("cash_breakdown") if isinstance(payload.get("cash_breakdown"), dict) else {}
            amount = float(cb.get("expected_total_cash_delta") or 0.0)
            if abs(amount) <= 1e-9:
                continue
            synth_ev = {
                "effective_date": ev.trade_date or payload.get("effective_date"),
                "applied_after_snapshot_trade_date": prev_td
                if (
                    prev_created_utc is not None
                    and _to_utc_aware(ev.created_at) is not None
                    and _to_utc_aware(ev.created_at) > prev_created_utc
                )
                else None,
            }
            if _capital_event_has_taken_effect_by(synth_ev, td):
                has_any_effective = True
            if _capital_event_applies_between(synth_ev, prev_td, td):
                net_flow += amount
                if ev_key:
                    seen_event_ids.add(ev_key)
        elif ev_type in {"deposit_adjust", "withdrawal_confirmed"}:
            if session.status != "active":
                continue
            ev_created_utc = _to_utc_aware(ev.created_at)
            if (
                session_started_utc is not None
                and ev_created_utc is not None
                and ev_created_utc < session_started_utc
            ):
                continue
            raw_amt = payload.get("amount")
            try:
                signed_amt = float(raw_amt)
            except (TypeError, ValueError):
                continue
            if ev_type == "withdrawal_confirmed":
                signed_amt = -abs(signed_amt)
            if abs(signed_amt) <= 1e-9:
                continue
            ev_td = str(ev.trade_date or "").strip()[:10]
            if ev_td and ev_td <= td:
                has_any_effective = True
            if prev_snap is not None and prev_created_utc is not None and ev_created_utc is not None:
                if ev_created_utc > prev_created_utc and (not ev_td or ev_td <= td):
                    net_flow += signed_amt
            elif ev_td and (prev_td is None or prev_td < ev_td) and ev_td <= td:
                net_flow += signed_amt

    return round(net_flow, 6), has_any_effective


class DecisionSnapshotService(BasePaperSubService):
    """决策快照 sub-service。

    Phase B-16 layering（差距报告 3.4）：L1 atomic。同层 peer 允许
    ``reconciler`` + ``orders``（bridge 不可用时本地估算：加载持仓 + 取收盘价）。
    """

    SERVICE_LAYER = SERVICE_LAYER_L1_ATOMIC
    ALLOWED_CROSS_CALLS = frozenset({"reconciler", "orders"})

    def create_daily_snapshot(
        self,
        session: PaperTradingSession,
        trade_date: str,
    ) -> dict[str, Any]:
        """创建日快照（显式剔除已登记外部现金流对跳变守卫、日收益率与回撤的污染）。"""
        # 从 bridge 获取最新状态
        bridge_snap = self._service.bridge.get_account_snapshot()

        prev_snap = (
            self.db.query(PaperDailySnapshot)
            .filter(
                PaperDailySnapshot.session_id == session.id,
                PaperDailySnapshot.trade_date < trade_date,
            )
            .order_by(PaperDailySnapshot.trade_date.desc())
            .first()
        )
        prev_value = prev_snap.portfolio_value if prev_snap else session.baseline_equity
        net_external_cash_flow, has_registered_cash_flows = (
            _registered_external_cash_flows_for_snapshot(
                self.db, session, prev_snap, trade_date
            )
        )
        expected_base = (
            float(prev_value) + net_external_cash_flow
            if prev_value is not None
            else None
        )

        cash = session.current_cash
        positions_value = 0.0
        portfolio_value = 0.0
        pos_snapshot: dict[str, Any] = {}
        use_local_estimate = bridge_snap is None

        if not use_local_estimate:
            trusted_account = extract_trusted_account_capital(
                bridge_snap, require_positions=True
            )
            if not trusted_account.get("ok"):
                logger.warning(
                    "bridge 账户快照未通过严格校验，回退本地估值 | session_id=%s trade_date=%s "
                    "reason=%s detail=%s",
                    session.id,
                    trade_date,
                    trusted_account.get("reason"),
                    trusted_account.get("detail"),
                )
                use_local_estimate = True
            else:
                bridge_cash = float(trusted_account["available_cash"])
                bridge_positions_value = float(
                    trusted_account.get("holding_market_value", 0.0)
                )
                bridge_portfolio_value = float(trusted_account["total_equity"])
                # bridge 返回退化数据（HTTP 200 但总权益<=0 或异常跳变）会污染回撤/收益序列。
                # 比较基准须加上本区间已登记外部现金净流入，避免真实入金被误判退化。
                degraded = bridge_portfolio_value <= 0 or (
                    expected_base is not None
                    and expected_base > 0
                    and abs(bridge_portfolio_value - expected_base) / expected_base > 0.5
                )
                if degraded:
                    logger.warning(
                        "bridge 账户快照疑似退化，回退本地估值 | session_id=%s trade_date=%s "
                        "bridge_portfolio_value=%s prev_value=%s expected_base=%s net_external_cash_flow=%s",
                        session.id,
                        trade_date,
                        bridge_portfolio_value,
                        prev_value,
                        expected_base,
                        net_external_cash_flow,
                    )
                    use_local_estimate = True
                else:
                    cash = bridge_cash
                    positions_value = bridge_positions_value
                    portfolio_value = bridge_portfolio_value
                    for bp in trusted_account.get("positions", []):
                        sym = str(bp.get("symbol", "")).strip()
                        if sym:
                            pos_snapshot[sym] = {
                                "qty": int(bp.get("quantity") or 0),
                                "avg_cost": bp.get("avg_cost"),
                            }

        if use_local_estimate:
            # bridge 不可用或数据退化，从本地持仓估算
            pos_snapshot = {}
            positions_value = 0.0
            local_pos = self._service.reconciler.load_local_positions(session.id)
            for sym, p in local_pos.items():
                close_px = self._service.orders.get_close_price(sym, trade_date)
                mv = p.quantity * (close_px or p.avg_cost or 0)
                positions_value += mv
                pos_snapshot[sym] = {
                    "qty": p.quantity,
                    "avg_cost": p.avg_cost,
                }
            portfolio_value = cash + positions_value
            if portfolio_value <= 0 and prev_value is not None and prev_value > 0:
                logger.warning(
                    "本地估值 portfolio_value<=0，快照可能异常 | session_id=%s trade_date=%s",
                    session.id,
                    trade_date,
                )

        # 计算现金流调整后的日收益率（无外部现金流时 expected_base == prev_value，与原公式等价）
        daily_return = (
            (portfolio_value - expected_base) / expected_base
            if expected_base is not None and expected_base > 0
            else 0.0
        )

        if has_registered_cash_flows:
            # 存在已登记外部现金流时采用时间加权递推计算回撤，既不篡改历史行，
            # 也不把外部入金伪装成回撤修复或将新本金回套历史。
            if (
                prev_snap is not None
                and prev_snap.drawdown is not None
                and 0.0 <= float(prev_snap.drawdown) <= 1.0
            ):
                prev_dd = float(prev_snap.drawdown)
            else:
                prev_dd = 0.0
            today_rel_nav = max(0.0, (1.0 - prev_dd) * (1.0 + daily_return))
            drawdown = 0.0 if today_rel_nav >= 1.0 else max(0.0, 1.0 - today_rel_nav)
        else:
            history_values = [
                float(v)
                for (v,) in self.db.query(PaperDailySnapshot.portfolio_value)
                .filter(PaperDailySnapshot.session_id == session.id)
                .all()
            ]
            if session.baseline_equity is not None:
                history_values.append(float(session.baseline_equity))
            history_values.append(float(portfolio_value))
            peak = max(history_values) if history_values else 0.0
            drawdown = (peak - portfolio_value) / peak if peak > 0 else 0.0

        snap = PaperDailySnapshot(
            session_id=session.id,
            time=trade_datetime_cst(trade_date, 0, 0, 0),
            trade_date=trade_date,
            portfolio_value=portfolio_value,
            cash=cash,
            daily_return=daily_return,
            drawdown=drawdown,
            position_snapshot=pos_snapshot,
        )
        dialect = getattr(getattr(self.db, "bind", None), "dialect", None)
        if getattr(dialect, "name", "") == "sqlite" and snap.id is None:
            from sqlalchemy import func

            max_id = self.db.query(func.max(PaperDailySnapshot.id)).scalar() or 0
            snap.id = int(max_id) + 1
        self.db.add(snap)
        self.db.commit()

        return {
            "trade_date": trade_date,
            "portfolio_value": portfolio_value,
            "cash": cash,
            "daily_return": daily_return,
            "drawdown": drawdown,
            "net_external_cash_flow": net_external_cash_flow,
            "used_local_estimate": use_local_estimate,
        }

    def link_decision_snapshot_to_trade(
        self,
        session_id: int,
        trade: PaperTrade,
        decision_time: datetime | None,
        *,
        commit: bool = True,
    ) -> bool:
        """将新生成交易记录回填到决策快照 linked_trade_id。

        2026-08-31 委托行为修正 T4：必须按 ``(session, symbol, decision_time)``
        **精确**链接，禁止回退到同日其它分钟快照。

        2026-10-12 盘后 D2：``trade_date`` 形参与「同日最新未链接快照」回退分支
        **整段删除**——该回退会把**卖单**挂到买入侧决策行（10-12 ``decision
        2537411`` ← 卖单 ``15479``；09-07 ``decision 2090572`` ← 卖单 ``15166``）。
        删除后卖单不再占用任何买入侧决策行的链接；形参同时删除，避免留下被静默
        忽略的参数。返回是否成功写入 ``linked_trade_id``。
        """
        if decision_time is None:
            return False
        decision = (
            self.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.symbol == trade.symbol,
                DecisionSnapshot.decision_time == decision_time,
            )
            .order_by(DecisionSnapshot.id.desc())
            .first()
        )
        if decision is None:
            return False
        decision.linked_trade_id = trade.id
        if commit:
            self.db.commit()
        return True

    def merge_decision_snapshot_extra(
        self,
        session_id: int,
        symbol: str,
        decision_time: datetime | None,
        patch: dict[str, Any],
        *,
        create_if_missing: bool = False,
        final_action: str | None = None,
        commit: bool = True,
        linked_trade_id: int | None = None,
    ) -> bool:
        """在原值上 merge 顶层级 key 到 ``DecisionSnapshot.extra``。

        - 必须按 ``(session, symbol, decision_time)`` **精确**命中，命中多行时取最新
          （id 最大）的一行；
        - 2026-10-12 盘后 D2：``trade_date`` 形参与「同日最新一行」回退分支已整段删除
          ——该回退会把 time-stop 退出审计写到同日无关的 ADD 决策上（10-12
          ``decision 2537411``）；需要按交易定位时改用
          ``merge_decision_snapshot_extra_for_linked_trade``；
        - 每个 key 在已有 dict 上做**浅 merge**（禁止覆盖已有 extra），
          嵌套非 dict 值直接替换；
        - ``final_action`` 非 None 时**覆写**命中行的动作（R9/X1：真实下单的
          退出派单把 HOLD/BLOCK_NEW_ENTRY 行改写为 exit/reduce，原值保存在
          dispatch.original_final_action）；None 时保持原值；
        - 返回是否命中并写入。
        """
        if not patch or decision_time is None:
            return False
        decision = (
            self.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.symbol == symbol,
                DecisionSnapshot.decision_time == decision_time,
            )
            .order_by(DecisionSnapshot.id.desc())
            .first()
        )
        if decision is None:
            if not create_if_missing:
                return False
            decision = DecisionSnapshot(
                context_type="paper_trading",
                context_id=session_id,
                symbol=symbol,
                decision_time=decision_time,
                final_action=final_action,
                extra={},
            )
            self.db.add(decision)
        elif final_action is not None:
            decision.final_action = final_action
        current = decision.extra if isinstance(decision.extra, dict) else {}
        merged = dict(current)
        for key, value in patch.items():
            old = merged.get(key)
            if isinstance(old, dict) and isinstance(value, dict):
                merged[key] = {**old, **value}
            else:
                merged[key] = value
        decision.extra = merged
        if linked_trade_id is not None:
            decision.linked_trade_id = linked_trade_id
        if commit:
            self.db.commit()
        return True

    def merge_decision_snapshot_extra_for_linked_trade(
        self,
        session_id: int,
        linked_trade_id: int,
        patch: dict[str, Any],
        *,
        commit: bool = True,
    ) -> bool:
        """按 ``linked_trade_id`` 精确 merge 顶层级 key 到 ``DecisionSnapshot.extra``。

        2026-10-12 盘后 D2：退出路径（time-stop）的审计必须写到**入场决策行**
        ——入场行与买入成交 1:1（``linked_trade_id == entry_buy_trade_id``）。
        禁止按 ``(symbol, trade_date)`` 猜「同日最新一行」：那会把退出审计写到同日
        无关的 ADD 决策上（10-12 ``decision 2537411`` 被写入卖单 ``15479`` 所属
        lot 的 time_stop 审计）。返回是否命中并写入。
        """
        if not patch:
            return False
        decision = (
            self.db.query(DecisionSnapshot)
            .filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id == session_id,
                DecisionSnapshot.linked_trade_id == linked_trade_id,
            )
            .order_by(DecisionSnapshot.id.desc())
            .first()
        )
        if decision is None:
            return False
        current = decision.extra if isinstance(decision.extra, dict) else {}
        merged = dict(current)
        for key, value in patch.items():
            old = merged.get(key)
            if isinstance(old, dict) and isinstance(value, dict):
                merged[key] = {**old, **value}
            else:
                merged[key] = value
        decision.extra = merged
        if commit:
            self.db.commit()
        return True

    def purge_expired_decision_snapshots(
        self,
        *,
        retention_days: int | None = None,
        batch_size: int | None = None,
        keep_linked: bool | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """按 retention_days 批量清理过期的 DecisionSnapshot。

        参数：
        - `retention_days`：保留天数（默认读 `settings.decision_snapshot_retention_days`）；
          ≤ 0 表示禁用，直接返回 `{"status": "disabled", ...}`。
        - `batch_size`：单批最大删除行数（默认读 settings；防止长事务持锁）。
        - `keep_linked`：是否保留已 link 到 PaperTrade 的快照（默认读 settings）。
        - `now`：基准时间（用于测试）；默认 `datetime.now(UTC)`。

        返回：
        - `{"status": "disabled" | "ok" | "error", "deleted": int,
            "cutoff_iso": str, "batches": int, "retention_days": int,
            "keep_linked": bool, "error": str | None}`

        语义：
        - 删除条件：`decision_time < cutoff` 且（如 keep_linked=True）`linked_trade_id IS NULL`；
        - 单批最多 `batch_size` 行；分批迭代直到没有更多匹配；
        - 单批失败 → rollback + 返回 partial 结果，下次再跑可继续。
        """
        retention = (
            settings.decision_snapshot_retention_days
            if retention_days is None
            else retention_days
        )
        batch = (
            settings.decision_snapshot_retention_batch_size
            if batch_size is None
            else batch_size
        )
        keep_linked_flag = (
            settings.decision_snapshot_retention_keep_linked
            if keep_linked is None
            else keep_linked
        )

        report: dict[str, Any] = {
            "status": "disabled",
            "deleted": 0,
            "cutoff_iso": "",
            "batches": 0,
            "retention_days": int(retention),
            "keep_linked": bool(keep_linked_flag),
            "error": None,
        }

        if retention is None or int(retention) <= 0:
            return report
        if batch is None or int(batch) <= 0:
            batch = 5000

        anchor = now or datetime.now(timezone.utc)
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
        cutoff = anchor - timedelta(days=int(retention))
        report["cutoff_iso"] = cutoff.isoformat()
        report["status"] = "ok"

        total_deleted = 0
        batches = 0
        try:
            while True:
                # 用子查询取最多 batch 行 id，再按 id 删除：避免大表 ORDER BY
                # decision_time 全表扫描；DecisionSnapshot 已对 decision_time 建索引。
                conditions = [DecisionSnapshot.decision_time < cutoff]
                if keep_linked_flag:
                    conditions.append(DecisionSnapshot.linked_trade_id.is_(None))
                stmt = (
                    select(DecisionSnapshot.id)
                    .where(and_(*conditions))
                    .order_by(DecisionSnapshot.decision_time.asc())
                    .limit(int(batch))
                )
                ids = [row[0] for row in self.db.execute(stmt).all()]
                if not ids:
                    break
                batches += 1
                deleted_in_batch = (
                    self.db.query(DecisionSnapshot)
                    .filter(DecisionSnapshot.id.in_(ids))
                    .delete(synchronize_session=False)
                )
                total_deleted += int(deleted_in_batch or 0)
                self.db.commit()
                # 严防死循环：返回 0 行立刻退出
                if not deleted_in_batch:
                    break
            report["deleted"] = total_deleted
            report["batches"] = batches
        except Exception as exc:
            self.db.rollback()
            report["status"] = "error"
            report["error"] = f"{type(exc).__name__}: {exc}"
            report["deleted"] = total_deleted
            report["batches"] = batches
            logger.exception(
                "DecisionSnapshot retention 清理失败 | cutoff=%s deleted=%d batches=%d",
                cutoff.isoformat(),
                total_deleted,
                batches,
            )
        else:
            logger.info(
                "DecisionSnapshot retention 完成 | cutoff=%s deleted=%d batches=%d retention_days=%d keep_linked=%s",
                cutoff.isoformat(),
                total_deleted,
                batches,
                int(retention),
                bool(keep_linked_flag),
            )
        return report
