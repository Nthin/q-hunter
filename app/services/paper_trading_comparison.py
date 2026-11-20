"""多策略组（多 session）对比 sub-service（任务 #6 - B 部分）。

负责：
- `compare_sessions(session_ids)`：跨 session 净值曲线归一化 + KPI 计算。
- `compare_groups(group_ids)`：将 group_id 解析为该 group 当前 active|paused
  （可选 closed）session，再走 `compare_sessions`。

设计要点：
- 默认 `normalize='relative'`：每条 session 的 `normalized_value = portfolio_value / baseline_equity`
  （`baseline_equity <= 0` fallback 到 `initial_cash`，仍为 0 → warnings + 绝对值显示）。
- 共同期对齐：`align_start = max(session.started_at.date())`、
  `align_end = max(latest snapshot trade_date)`，按 trade_date 共同区间累积。
- closed session 默认排除（`include_closed=False`）；开启 flag 后纳入对比。
- KPI 全部封装为内部纯函数 `_compute_*`，便于单元测试且无 DB 依赖。

调用方：
- `app/api/paper_trading.py` 新增 `GET /comparison/sessions` / `GET /comparison/groups`
  两个端点直接调用本 service。
"""

from __future__ import annotations

import logging
import math
from datetime import date as _date
from typing import Any, Iterable

from sqlalchemy import or_

from app.db.models import (
    PaperDailySnapshot,
    PaperTradingSession,
    StrategyGroup,
)
from app.schemas.paper_trading import (
    AccountSweepProjectionDTO,
    AccountSweepProjectionPointDTO,
    ComparisonKPIRowDTO,
    ComparisonResponseDTO,
    ComparisonSessionPointDTO,
    ComparisonSessionSeriesDTO,
)
from app.services.paper_trading_base import (
    SERVICE_LAYER_L3_READONLY,
    BasePaperSubService,
)

logger = logging.getLogger(__name__)

_TRADING_DAYS_PER_YEAR = 252
_VALID_NORMALIZE_MODES = {"relative", "absolute"}
_ALLOWED_INCLUDED_STATUSES = {"active", "paused"}


# ---------------------------------------------------------------------------
# KPI 纯函数（无 DB 依赖，便于单元测试）
# ---------------------------------------------------------------------------


def _safe_div(num: float, den: float) -> float | None:
    if den == 0:
        return None
    return num / den


def compute_cumulative_return(values: list[float]) -> float | None:
    """累计收益率：(values[-1] - values[0]) / values[0]。values 取归一化序列。"""
    if not values or len(values) < 2:
        return None
    base = values[0]
    if base == 0:
        return None
    return (values[-1] - base) / base


def compute_annualized_return(
    values: list[float], trading_days: int | None = None
) -> float | None:
    """年化收益率：基于交易日数 252 折算。

    trading_days 为序列覆盖的交易日数；默认为 len(values)-1。
    """
    cumulative = compute_cumulative_return(values)
    if cumulative is None:
        return None
    n = trading_days if trading_days is not None else (len(values) - 1)
    if n <= 0:
        return None
    if 1.0 + cumulative <= 0:
        return None
    return (1.0 + cumulative) ** (_TRADING_DAYS_PER_YEAR / n) - 1.0


def compute_drawdown_series(values: list[float]) -> list[float]:
    """逐点回撤序列（peak-relative drawdown，正数）。"""
    if not values:
        return []
    out = []
    peak = values[0]
    for v in values:
        if v > peak:
            peak = v
        if peak <= 0:
            out.append(0.0)
        else:
            out.append((peak - v) / peak)
    return out


def compute_max_drawdown(values: list[float]) -> float | None:
    if not values or len(values) < 2:
        return None
    series = compute_drawdown_series(values)
    if not series:
        return None
    return max(series)


def compute_current_drawdown(values: list[float]) -> float | None:
    if not values or len(values) < 2:
        return None
    series = compute_drawdown_series(values)
    if not series:
        return None
    return series[-1]


def compute_daily_returns(values: list[float]) -> list[float]:
    """根据归一化序列计算日级简单收益率。values[i+1]/values[i] - 1."""
    if not values or len(values) < 2:
        return []
    out: list[float] = []
    for i in range(1, len(values)):
        prev = values[i - 1]
        cur = values[i]
        if prev == 0:
            out.append(0.0)
            continue
        out.append(cur / prev - 1.0)
    return out


def compute_sharpe(values: list[float], rf: float = 0.0) -> float | None:
    """日频 Sharpe（rf=0），年化（×sqrt(252)）。"""
    returns = compute_daily_returns(values)
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    std = math.sqrt(var)
    if std == 0:
        return None
    return (mean - rf) / std * math.sqrt(_TRADING_DAYS_PER_YEAR)


def compute_win_day_rate(values: list[float]) -> float | None:
    """日级正收益占比。"""
    returns = compute_daily_returns(values)
    if not returns:
        return None
    wins = sum(1 for r in returns if r > 0)
    return wins / len(returns)


def compute_calmar(
    values: list[float], trading_days: int | None = None
) -> float | None:
    """Calmar = annualized_return / max_drawdown."""
    annual = compute_annualized_return(values, trading_days=trading_days)
    mdd = compute_max_drawdown(values)
    if annual is None or mdd is None or mdd == 0:
        return None
    return annual / mdd


# ---------------------------------------------------------------------------
# Service 实现
# ---------------------------------------------------------------------------


class ComparisonService(BasePaperSubService):
    """多 session / 多 group 净值与 KPI 对比 sub-service。

    Phase B-16 layering（差距报告 3.4）：L3 readonly reporting。只读 DB，不
    调用任何其它 sub-service，也不写入任何表。
    """

    SERVICE_LAYER = SERVICE_LAYER_L3_READONLY
    ALLOWED_CROSS_CALLS = frozenset()

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------

    def compare_sessions(
        self,
        session_ids: list[int],
        *,
        normalize: str = "relative",
        include_closed: bool = False,
    ) -> ComparisonResponseDTO:
        """跨 session 净值对比 + KPI 计算。

        - normalize: 'relative' (默认) | 'absolute'。
        - include_closed: False 时即使 session_id 显式传入但 status='closed'
          也排除并写入 warnings。
        """
        normalize = (normalize or "relative").lower()
        if normalize not in _VALID_NORMALIZE_MODES:
            raise ValueError(
                f"无效的 normalize 取值 {normalize!r}，仅支持 {sorted(_VALID_NORMALIZE_MODES)}"
            )
        deduped_ids = self._dedupe_keep_order(session_ids)
        if not deduped_ids:
            raise ValueError("session_ids 不能为空")

        warnings: list[str] = []

        # 1) 加载 session 主体
        sessions = (
            self.db.query(PaperTradingSession)
            .filter(PaperTradingSession.id.in_(deduped_ids))
            .all()
        )
        sessions_map: dict[int, PaperTradingSession] = {s.id: s for s in sessions}
        missing_ids = [sid for sid in deduped_ids if sid not in sessions_map]
        if missing_ids:
            warnings.append(f"部分 session 不存在并被忽略：{missing_ids}")

        # 2) closed 过滤
        excluded_closed: list[int] = []
        kept_sessions: list[PaperTradingSession] = []
        for sid in deduped_ids:
            sess = sessions_map.get(sid)
            if sess is None:
                continue
            if sess.status == "closed" and not include_closed:
                excluded_closed.append(sid)
                continue
            kept_sessions.append(sess)
        if excluded_closed:
            warnings.append(
                f"已排除 {len(excluded_closed)} 个 closed session（include_closed=false）：{excluded_closed}"
            )

        if not kept_sessions:
            raise ValueError(
                "没有可对比的 session（全部不存在或被 include_closed=false 排除）"
            )

        # 3) 加载 group 名称
        group_ids = sorted({s.group_id for s in kept_sessions})
        groups = (
            self.db.query(StrategyGroup).filter(StrategyGroup.id.in_(group_ids)).all()
        )
        group_name_map: dict[int, str] = {g.id: g.name for g in groups}

        # 4) 加载每个选中 session 的日级 snapshot（同日多行按 time 确定排序）
        kept_ids = [s.id for s in kept_sessions]
        all_snaps = (
            self.db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.session_id.in_(kept_ids))
            .order_by(
                PaperDailySnapshot.session_id.asc(),
                PaperDailySnapshot.trade_date.asc(),
                PaperDailySnapshot.time.asc(),
            )
            .all()
        )
        snaps_by_session: dict[int, list[PaperDailySnapshot]] = {
            sid: [] for sid in kept_ids
        }
        for snap in all_snaps:
            snaps_by_session.setdefault(snap.session_id, []).append(snap)

        # 5) 共同期对齐
        align_start, align_end = self._compute_alignment_window(
            kept_sessions, snaps_by_session, warnings=warnings
        )

        # 6) 账户级投影不受勾选会话限制；以 comparison 对齐起点约束 hypertable 扫描范围。
        account_sweep_query = self.db.query(PaperDailySnapshot).filter(
            or_(
                PaperDailySnapshot.swept_profit.isnot(None),
                PaperDailySnapshot.sweep_increment.isnot(None),
                PaperDailySnapshot.trading_equity.isnot(None),
                PaperDailySnapshot.sweep_backing_gap.isnot(None),
                PaperDailySnapshot.sweep_realization_gap.isnot(None),
            )
        )
        if align_start is not None:
            account_sweep_query = account_sweep_query.filter(
                PaperDailySnapshot.trade_date >= align_start.isoformat()
            )
        account_sweep_snaps = account_sweep_query.order_by(
            PaperDailySnapshot.session_id.asc(),
            PaperDailySnapshot.trade_date.asc(),
            PaperDailySnapshot.time.asc(),
        ).all()
        # 同日各会话的冗余值仅取一份，禁止求和。
        sweep_projection, sweep_warnings = self._build_sweep_projection(
            account_sweep_snaps
        )
        warnings.extend(sweep_warnings)

        # 7) 构建 series + KPI
        series_list: list[ComparisonSessionSeriesDTO] = []
        kpi_rows: list[ComparisonKPIRowDTO] = []
        for sess in kept_sessions:
            snaps = snaps_by_session.get(sess.id, [])
            (
                normalized_values,
                points,
                baseline_used,
                point_warnings,
                cash_flow_status,
                comparable,
            ) = self._build_session_points(
                sess,
                snaps,
                align_start=align_start,
                align_end=align_end,
                normalize=normalize,
            )
            warnings.extend(point_warnings)

            series = ComparisonSessionSeriesDTO(
                session_id=sess.id,
                group_id=sess.group_id,
                group_name=group_name_map.get(sess.group_id),
                status=sess.status,
                baseline_equity=float(sess.baseline_equity or 0.0),
                initial_cash=float(sess.initial_cash or 0.0),
                started_at=sess.started_at,
                cash_flow_status=cash_flow_status,
                comparable=comparable,
                points=points,
            )
            series_list.append(series)

            kpi = self._build_kpi_row(
                session_id=sess.id,
                group_id=sess.group_id,
                group_name=group_name_map.get(sess.group_id),
                normalized_values=normalized_values,
                cash_flow_status=cash_flow_status,
                comparable=comparable,
            )
            kpi_rows.append(kpi)

        return ComparisonResponseDTO(
            align_start=align_start.isoformat() if align_start else None,
            align_end=align_end.isoformat() if align_end else None,
            normalize=normalize,
            series=series_list,
            kpis=kpi_rows,
            sweep_projection=sweep_projection,
            excluded_session_ids=excluded_closed,
            warnings=warnings,
        )

    def compare_groups(
        self,
        group_ids: list[int],
        *,
        normalize: str = "relative",
        include_closed: bool = False,
    ) -> ComparisonResponseDTO:
        """按 group_id 解析为 session 后再对比。

        每个 group 取 status in ('active', 'paused') 的 session（默认）；
        include_closed=True 时同时纳入 closed session。
        """
        deduped_group_ids = self._dedupe_keep_order(group_ids)
        if not deduped_group_ids:
            raise ValueError("group_ids 不能为空")

        statuses = set(_ALLOWED_INCLUDED_STATUSES)
        if include_closed:
            statuses.add("closed")

        sessions = (
            self.db.query(PaperTradingSession)
            .filter(
                PaperTradingSession.group_id.in_(deduped_group_ids),
                PaperTradingSession.status.in_(statuses),
            )
            .order_by(
                PaperTradingSession.group_id.asc(),
                PaperTradingSession.created_at.asc(),
            )
            .all()
        )

        resolved_session_ids = [s.id for s in sessions]
        if not resolved_session_ids:
            raise ValueError(
                f"指定 group_ids={deduped_group_ids} 下没有可对比的 session"
                f"（include_closed={include_closed}）"
            )
        return self.compare_sessions(
            resolved_session_ids,
            normalize=normalize,
            include_closed=include_closed,
        )

    # ------------------------------------------------------------------
    # Helpers（实例方法 - 与 DB 数据耦合的内部步骤）
    # ------------------------------------------------------------------

    @staticmethod
    def _dedupe_keep_order(ids: Iterable[int] | None) -> list[int]:
        if not ids:
            return []
        seen: set[int] = set()
        out: list[int] = []
        for i in ids:
            if i is None:
                continue
            try:
                iv = int(i)
            except (TypeError, ValueError):
                continue
            if iv in seen:
                continue
            seen.add(iv)
            out.append(iv)
        return out

    @staticmethod
    def _build_sweep_projection(
        snapshots: list[PaperDailySnapshot],
    ) -> tuple[AccountSweepProjectionDTO, list[str]]:
        """按最小 session_id、最早 time 去重账户级冗余快照并生成警告。"""
        snapshots = sorted(
            snapshots,
            key=lambda snap: (snap.session_id, snap.trade_date, snap.time),
        )
        by_date: dict[str, AccountSweepProjectionPointDTO] = {}
        warned_dates: set[str] = set()
        warnings: list[str] = []
        fields = (
            "swept_profit",
            "trading_equity",
            "sweep_increment",
            "sweep_backing_gap",
            "sweep_realization_gap",
        )
        for snap in snapshots:
            values = {field: getattr(snap, field) for field in fields}
            if all(value is None for value in values.values()):
                continue
            candidate = AccountSweepProjectionPointDTO(
                trade_date=snap.trade_date,
                **{
                    field: float(value) if value is not None else None
                    for field, value in values.items()
                },
            )
            existing = by_date.get(snap.trade_date)
            if existing is None:
                by_date[snap.trade_date] = candidate
                continue

            def differs(field: str) -> bool:
                left = getattr(existing, field)
                right = getattr(candidate, field)
                if left is None or right is None:
                    return left != right
                return not math.isclose(left, right, rel_tol=0.0, abs_tol=1e-6)

            if (
                any(differs(field) for field in fields)
                and snap.trade_date not in warned_dates
            ):
                warned_dates.add(snap.trade_date)
                warnings.append(
                    f"trade_date={snap.trade_date} 的账户级 sweep 投影在多个会话快照中不一致，已按最小 session_id、最早 time 保留首条；禁止加总。"
                )
        return (
            AccountSweepProjectionDTO(
                points=[by_date[key] for key in sorted(by_date)],
            ),
            warnings,
        )

    @staticmethod
    def _compute_alignment_window(
        sessions: list[PaperTradingSession],
        snaps_by_session: dict[int, list[PaperDailySnapshot]],
        *,
        warnings: list[str],
    ) -> tuple[_date | None, _date | None]:
        """共同期对齐窗口。

        - align_start = max(session.started_at.date()) 但不晚于 max(min snapshot trade_date)
          —— 取所有 session 中最晚的 started_at（共同起点）。
        - align_end = max(latest snapshot trade_date) —— 所有 session 中最新一个 snapshot。
        无可用 started_at / 全部 session 缺 snapshot → 返回 (None, None) + warnings。
        """
        started_dates: list[_date] = []
        for s in sessions:
            if s.started_at is not None:
                started_dates.append(s.started_at.date())
        if not started_dates:
            warnings.append("所有 session 均无 started_at，无法对齐共同期起点")
            return None, None
        align_start = max(started_dates)

        last_dates: list[_date] = []
        for sid, snaps in snaps_by_session.items():
            if not snaps:
                continue
            last_str = snaps[-1].trade_date
            d = _parse_iso_date(last_str)
            if d is not None:
                last_dates.append(d)
        if not last_dates:
            warnings.append("所有 session 均无 daily snapshot，无法计算共同期")
            return align_start, None
        align_end = max(last_dates)

        if align_end < align_start:
            warnings.append(
                f"共同期窗口为空：align_end={align_end.isoformat()} 早于 align_start={align_start.isoformat()}"
            )
        return align_start, align_end

    @staticmethod
    def _extract_capital_events(session: PaperTradingSession) -> list[dict[str, Any]]:
        manifest = session.input_manifest if isinstance(session.input_manifest, dict) else {}
        raw = manifest.get("capital_events")
        if not isinstance(raw, list):
            return []
        events = [dict(ev) for ev in raw if isinstance(ev, dict)]
        events.sort(
            key=lambda ev: (
                str(
                    ev.get("effective_after_snapshot_trade_date")
                    or ev.get("applied_after_snapshot_trade_date")
                    or ev.get("effective_date")
                    or ""
                ),
                str(ev.get("applied_at") or ""),
            )
        )
        return events

    @staticmethod
    def _event_taken_effect_for_date(ev: dict[str, Any], trade_date: str) -> bool:
        anchor = str(
            ev.get("effective_after_snapshot_trade_date")
            or ev.get("applied_after_snapshot_trade_date")
            or ""
        ).strip()[:10]
        eff = str(ev.get("effective_date") or "").strip()[:10]
        if anchor and (not eff or eff <= anchor):
            return trade_date > anchor
        if eff:
            return trade_date >= eff
        return False

    @classmethod
    def _principal_for_date(
        cls,
        session: PaperTradingSession,
        trade_date: str,
        capital_events: list[dict[str, Any]],
        fallback_baseline: float,
    ) -> float:
        if not capital_events:
            return fallback_baseline
        first_before = capital_events[0].get("principal_before")
        try:
            principal = float(first_before) if first_before is not None else float(session.initial_cash or fallback_baseline)
        except (TypeError, ValueError):
            principal = fallback_baseline
        if principal <= 0:
            principal = fallback_baseline
        for ev in capital_events:
            if cls._event_taken_effect_for_date(ev, trade_date):
                try:
                    after_val = float(ev.get("principal_after") or 0.0)
                except (TypeError, ValueError):
                    after_val = 0.0
                if after_val > 0:
                    principal = after_val
        return principal

    @classmethod
    def _build_session_points(
        cls,
        session: PaperTradingSession,
        snaps: list[PaperDailySnapshot],
        *,
        align_start: _date | None,
        align_end: _date | None,
        normalize: str,
    ) -> tuple[
        list[float],
        list[ComparisonSessionPointDTO],
        float,
        list[str],
        str,
        bool,
    ]:
        """根据共同期窗口截取点 + 归一化（含外部现金流隔离与历史本金保护）。

        返回：(normalized_value 序列, ComparisonSessionPointDTO 序列, baseline_used,
               warnings, cash_flow_status, comparable)
        """
        point_warnings: list[str] = []
        capital_events = cls._extract_capital_events(session)
        baseline = float(session.baseline_equity or 0.0)
        baseline_used_label = "baseline_equity"
        if baseline <= 0:
            fallback = float(session.initial_cash or 0.0)
            if fallback > 0:
                baseline = fallback
                baseline_used_label = "initial_cash"
                point_warnings.append(
                    f"session_id={session.id} baseline_equity<=0，已使用 initial_cash={fallback} 作为归一化基准"
                )
            else:
                baseline = 0.0
                baseline_used_label = "absolute"
                point_warnings.append(
                    f"session_id={session.id} baseline_equity 与 initial_cash 都不可用，"
                    "归一化退化为绝对值"
                )

        points: list[ComparisonSessionPointDTO] = []
        normalized_values: list[float] = []
        skipped_invalid = 0
        crossed_event_ids: set[str] = set()
        seen_pre_by_event: dict[str, bool] = {}
        seen_post_by_event: dict[str, bool] = {}

        for snap in snaps:
            d = _parse_iso_date(snap.trade_date)
            if d is None:
                continue
            if align_start is not None and d < align_start:
                continue
            if align_end is not None and d > align_end:
                continue
            pv = float(snap.portfolio_value or 0.0)
            if pv <= 0:
                # 异常快照点（bridge 退化写入的 0/负值）会把 max_drawdown 等
                # KPI 拉到失真水平，跳过并告警。
                skipped_invalid += 1
                continue

            for idx, ev in enumerate(capital_events):
                eid = str(ev.get("event_id") or f"ev_{idx}")
                if cls._event_taken_effect_for_date(ev, snap.trade_date):
                    seen_post_by_event[eid] = True
                else:
                    seen_pre_by_event[eid] = True

            # 存在已登记外部现金流时，严格按当日对应历史本金做分母，禁止用新本金回套旧历史曲线。
            denom = cls._principal_for_date(
                session, snap.trade_date, capital_events, baseline
            )
            if normalize == "absolute" or denom <= 0:
                norm = pv
            else:
                norm = pv / denom
            normalized_values.append(norm)
            points.append(
                ComparisonSessionPointDTO(
                    trade_date=snap.trade_date,
                    portfolio_value=pv,
                    normalized_value=norm,
                )
            )

        for idx, ev in enumerate(capital_events):
            eid = str(ev.get("event_id") or f"ev_{idx}")
            if seen_pre_by_event.get(eid) and seen_post_by_event.get(eid):
                crossed_event_ids.add(eid)

        if skipped_invalid:
            point_warnings.append(
                f"session_id={session.id} 跳过 {skipped_invalid} 个 portfolio_value<=0 的异常快照点"
            )

        cash_flow_status = "no_external_cash_flow"
        comparable = True
        if crossed_event_ids:
            cash_flow_status = "unadjusted_not_comparable"
            comparable = False
            point_warnings.append(
                f"session_id={session.id} 共同期跨越外部资金流事件 {sorted(crossed_event_ids)}，"
                "历史曲线已按各自时点本金分别归一化且未重算旧日快照；跨现金流百分比 KPI 已置空并标为不可直接对比。"
            )
        elif capital_events:
            cash_flow_status = "single_capital_segment"

        # baseline_used_label 当前未在 DTO 中暴露，仅作为内部标记驱动 warning。
        del baseline_used_label
        return (
            normalized_values,
            points,
            baseline,
            point_warnings,
            cash_flow_status,
            comparable,
        )

    @staticmethod
    def _build_kpi_row(
        *,
        session_id: int,
        group_id: int,
        group_name: str | None,
        normalized_values: list[float],
        cash_flow_status: str = "no_external_cash_flow",
        comparable: bool = True,
    ) -> ComparisonKPIRowDTO:
        """基于归一化序列计算 KPI 排名行（跨外部现金流窗口不输出伪收益率/伪回撤）。"""
        n = len(normalized_values)
        if not comparable:
            return ComparisonKPIRowDTO(
                session_id=session_id,
                group_id=group_id,
                group_name=group_name,
                cumulative_return=None,
                annualized_return=None,
                max_drawdown=None,
                current_drawdown=None,
                sharpe=None,
                win_day_rate=None,
                calmar=None,
                point_count=n,
                cash_flow_status=cash_flow_status,
                comparable=False,
            )
        cumulative = compute_cumulative_return(normalized_values) if n >= 2 else None
        annualized = (
            compute_annualized_return(normalized_values, trading_days=n - 1)
            if n >= 2
            else None
        )
        max_dd = compute_max_drawdown(normalized_values) if n >= 2 else None
        cur_dd = compute_current_drawdown(normalized_values) if n >= 2 else None
        sharpe = compute_sharpe(normalized_values) if n >= 3 else None
        win_rate = compute_win_day_rate(normalized_values) if n >= 2 else None
        calmar = (
            compute_calmar(normalized_values, trading_days=n - 1) if n >= 2 else None
        )
        return ComparisonKPIRowDTO(
            session_id=session_id,
            group_id=group_id,
            group_name=group_name,
            cumulative_return=cumulative,
            annualized_return=annualized,
            max_drawdown=max_dd,
            current_drawdown=cur_dd,
            sharpe=sharpe,
            win_day_rate=win_rate,
            calmar=calmar,
            point_count=n,
            cash_flow_status=cash_flow_status,
            comparable=True,
        )


def _parse_iso_date(text: str | None) -> _date | None:
    if not text:
        return None
    try:
        return _date.fromisoformat(text)
    except (TypeError, ValueError):
        return None
