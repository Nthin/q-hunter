from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Sequence, cast

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import StrategySpec, StrategyVersion

from app.schemas.historical_eval import (
    HistoricalDashboardSummaryResponse,
    HistoricalEventDecisionResponse,
    HistoricalEventDetail,
    HistoricalEventListItem,
    HistoricalEventListResponse,
    HistoricalEventQueryParams,
    HistoricalBoard,
    HistoricalEventSubtype,
    HistoricalEventType,
    HistoricalStrategyPlan,
    HistoricalSummaryQueryParams,
    HistoricalSummaryScope,
)
from app.services.historical_event_detector import (
    HistoricalEventCandidate,
    ParsedEventKey,
    detect_events,
    build_source_fingerprint,
    parse_event_key,
)
from app.services.historical_market_data_service import (
    HistoricalEvalConfigError,
    HistoricalEvalValidationError,
    HistoricalBar,
    HistoricalQueryScope,
    build_query_scope,
    load_bars_by_symbol_for_scope,
    load_symbol_bars_with_boundaries,
)
from app.services.historical_replay_service import HistoricalReplayResult, replay_event
from app.services.historical_strategy_adapter import build_strategy_plan
from app.services.strategy_formula_engine import FormulaEngine


_BUILTIN_STRATEGY_KEY_BY_SUBTYPE = {
    "breakout": "breakout_follow_income",
    "reversal": "reversal_rebound_income",
    "volume_surge": "volume_surge_follow_income",
    "panic_oversold": "panic_oversold_income",
    "stat_arb_lag": "stat_arb_lag_income",
}

_LEGACY_EVENT_TYPE_TO_SUBTYPE = {
    "daily_breakout": "breakout",
    "daily_reversal": "reversal",
    "daily_volume_surge": "volume_surge",
}

_CACHED_FORMULA_ENGINE = tuple[FormulaEngine, str]


class HistoricalEvalNotFoundError(RuntimeError):
    pass


class HistoricalEvalSourceDriftError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _EvaluatedCandidate:
    candidate: HistoricalEventCandidate
    strategy_plan: HistoricalStrategyPlan
    replay_result: HistoricalReplayResult


class HistoricalEvalViewService:
    def list_events(self, params: HistoricalEventQueryParams) -> HistoricalEventListResponse:
        scope = self._build_list_scope(params)
        bars_by_symbol = load_bars_by_symbol_for_scope(scope)
        candidates = self._sort_candidates(detect_events(scope, bars_by_symbol))
        items = [self._to_list_item(candidate) for candidate in candidates[scope.offset : scope.offset + scope.limit]]
        return HistoricalEventListResponse(items=items, total=len(candidates))

    def get_event_detail(self, event_key: str) -> HistoricalEventDetail:
        evaluated = self._evaluate_event_key(event_key)
        return self._to_detail(evaluated.candidate, evaluated.strategy_plan, evaluated.replay_result)

    def get_event_decision(self, event_key: str) -> HistoricalEventDecisionResponse:
        evaluated = self._evaluate_event_key(event_key)
        return self._to_decision(evaluated.candidate, evaluated.strategy_plan, evaluated.replay_result)

    def get_summary(
        self,
        params: HistoricalSummaryQueryParams,
    ) -> HistoricalDashboardSummaryResponse:
        scope = self._build_summary_scope(params)
        bars_by_symbol = load_bars_by_symbol_for_scope(scope)
        candidates = self._sort_candidates(detect_events(scope, bars_by_symbol))
        formula_engine_cache: dict[str, _CACHED_FORMULA_ENGINE] = {}

        completed_results: list[HistoricalReplayResult] = []
        for candidate in candidates:
            _, replay_result = self._evaluate_candidate(
                candidate,
                cast(dict[str, Sequence[HistoricalBar]], bars_by_symbol),
                formula_engine_cache=formula_engine_cache,
            )
            if replay_result.trade_status == "completed":
                completed_results.append(replay_result)

        completed_count = len(completed_results)
        winning_count = sum(1 for result in completed_results if (result.net_pnl or 0.0) > 0)
        total_net_pnl = round(sum(float(result.net_pnl or 0.0) for result in completed_results), 2)
        avg_net_return_bps = (
            round(sum(float(result.net_return_bps or 0.0) for result in completed_results) / completed_count, 2)
            if completed_count
            else 0.0
        )
        max_drawdown_bps = (
            round(min(float(result.max_drawdown_bps or 0.0) for result in completed_results), 2)
            if completed_count
            else 0.0
        )

        summary_scope = HistoricalSummaryScope(
            start_date=scope.start_date,
            end_date=scope.end_date,
            as_of_date=scope.as_of_date,
            symbols=scope.symbols or [],
            event_type=cast(HistoricalEventType | None, scope.event_type),
            event_subtype=cast(HistoricalEventSubtype | None, scope.event_subtype),
            board=cast(HistoricalBoard | None, scope.board),
        )

        return HistoricalDashboardSummaryResponse(
            query_start_date=scope.start_date,
            query_end_date=scope.end_date,
            summary_scope=summary_scope,
            total_events=len(candidates),
            covered_symbols=len({candidate.symbol for candidate in candidates}),
            paper_trade_count=completed_count,
            winning_trade_count=winning_count,
            win_rate=round(winning_count / completed_count, 4) if completed_count else 0.0,
            total_net_pnl=total_net_pnl,
            avg_net_return_bps=avg_net_return_bps,
            max_drawdown_bps=max_drawdown_bps,
        )

    def _build_list_scope(self, params: HistoricalEventQueryParams) -> HistoricalQueryScope:
        return build_query_scope(
            start_date=params.start_date,
            end_date=params.end_date,
            as_of_date=params.as_of_date,
            symbols=params.symbols,
            event_type=params.event_type,
            event_subtype=params.event_subtype,
            board=params.board,
            limit=params.limit,
            offset=params.offset,
        )

    def _build_summary_scope(self, params: HistoricalSummaryQueryParams) -> HistoricalQueryScope:
        return build_query_scope(
            start_date=params.start_date,
            end_date=params.end_date,
            as_of_date=params.as_of_date,
            symbols=params.symbols,
            event_type=params.event_type,
            event_subtype=params.event_subtype,
            board=params.board,
            limit=1,
            offset=0,
        )

    def _evaluate_event_key(self, event_key: str) -> _EvaluatedCandidate:
        parsed = parse_event_key(event_key)
        try:
            boundary, symbol_bars = load_symbol_bars_with_boundaries(
                parsed.symbol,
                trade_date=parsed.trade_date,
                as_of_date=parsed.as_of_date,
            )
            if boundary.lookback_start_date is None or boundary.fingerprint_end_date is None or not symbol_bars:
                raise HistoricalEvalSourceDriftError("historical_source_drifted")

            current_source_fingerprint = build_source_fingerprint(symbol_bars)
            if current_source_fingerprint != parsed.source_fingerprint:
                raise HistoricalEvalSourceDriftError("historical_source_drifted")

            scope = self._build_scope_from_event_key(
                parsed.symbol,
                parsed.event_type,
                parsed.event_subtype,
                parsed.trade_date,
                parsed.as_of_date,
            )

            candidates = self._sort_candidates(detect_events(scope, {parsed.symbol: symbol_bars}))
            exact_candidate = self._find_candidate_for_event_key(candidates, event_key, parsed)
            if exact_candidate is not None:
                formula_engine_cache: dict[str, _CACHED_FORMULA_ENGINE] = {}
                strategy_plan, replay_result = self._evaluate_candidate(
                    exact_candidate,
                    cast(dict[str, Sequence[HistoricalBar]], {parsed.symbol: symbol_bars}),
                    formula_engine_cache=formula_engine_cache,
                )
                return _EvaluatedCandidate(
                    candidate=exact_candidate,
                    strategy_plan=strategy_plan,
                    replay_result=replay_result,
                )
        except HistoricalEvalValidationError as exc:
            raise HistoricalEvalSourceDriftError("historical_source_drifted") from exc

        if not candidates:
            raise HistoricalEvalNotFoundError("Historical event not found")

        same_core_candidates = [
            candidate
            for candidate in candidates
            if candidate.symbol == parsed.symbol
            and candidate.event_type == parsed.event_type
            and candidate.event_subtype == parsed.event_subtype
            and candidate.trade_date == parsed.trade_date
        ]
        if same_core_candidates:
            if any(candidate.source_fingerprint != parsed.source_fingerprint for candidate in same_core_candidates):
                raise HistoricalEvalSourceDriftError("historical_source_drifted")
            raise HistoricalEvalNotFoundError("Historical event not found")

        raise HistoricalEvalNotFoundError("Historical event not found")

    def _build_scope_from_event_key(
        self,
        symbol: str,
        event_type: HistoricalEventType,
        event_subtype: HistoricalEventSubtype,
        trade_date: str,
        as_of_date: str,
    ) -> HistoricalQueryScope:
        return build_query_scope(
            start_date=trade_date,
            end_date=trade_date,
            as_of_date=as_of_date,
            symbols=symbol,
            event_type=event_type,
            event_subtype=event_subtype,
            board=None,
            limit=1,
            offset=0,
        )

    @staticmethod
    def _resolve_builtin_strategy_key(event_subtype: str) -> str:
        strategy_key = _BUILTIN_STRATEGY_KEY_BY_SUBTYPE.get(event_subtype)
        if strategy_key is None:
            raise HistoricalEvalValidationError(f"invalid event_subtype: {event_subtype!r}")
        return strategy_key

    @staticmethod
    def _parse_compiler_payload(raw_payload: Any, *, strategy_key: str) -> dict[str, Any]:
        if isinstance(raw_payload, dict):
            return raw_payload

        if isinstance(raw_payload, str):
            try:
                parsed = json.loads(raw_payload)
            except (json.JSONDecodeError, TypeError) as exc:
                raise HistoricalEvalConfigError(
                    f"historical_eval strategy {strategy_key} has invalid compiler_payload json"
                ) from exc
            if isinstance(parsed, dict):
                return parsed

        raise HistoricalEvalConfigError(
            f"historical_eval strategy {strategy_key} missing valid compiler_payload"
        )

    @staticmethod
    def _resolve_binding_subtype(compiler_payload: dict[str, Any], *, strategy_key: str) -> str:
        event_binding = compiler_payload.get("event_binding")
        if not isinstance(event_binding, dict):
            raise HistoricalEvalConfigError(
                f"historical_eval strategy {strategy_key} missing valid compiler_payload.event_binding"
            )

        binding_event_type = event_binding.get("event_type")
        binding_event_subtype = event_binding.get("event_subtype")

        if binding_event_subtype is not None:
            if not isinstance(binding_event_type, str) or binding_event_type != "daily_kline":
                raise HistoricalEvalConfigError(
                    f"historical_eval strategy {strategy_key} has invalid canonical event_binding.event_type"
                )
            if not isinstance(binding_event_subtype, str) or binding_event_subtype not in _BUILTIN_STRATEGY_KEY_BY_SUBTYPE:
                raise HistoricalEvalConfigError(
                    f"historical_eval strategy {strategy_key} has invalid canonical event_binding.event_subtype"
                )
            return binding_event_subtype

        if isinstance(binding_event_type, str):
            legacy_subtype = _LEGACY_EVENT_TYPE_TO_SUBTYPE.get(binding_event_type)
            if legacy_subtype is not None:
                return legacy_subtype

        raise HistoricalEvalConfigError(
            f"historical_eval strategy {strategy_key} has invalid compiler_payload.event_binding"
        )

    @staticmethod
    def _load_formula_engine_for_candidate(
        candidate: HistoricalEventCandidate,
        *,
        formula_engine_cache: dict[str, _CACHED_FORMULA_ENGINE] | None = None,
    ) -> FormulaEngine:
        strategy_key = HistoricalEvalViewService._resolve_builtin_strategy_key(candidate.event_subtype)
        if formula_engine_cache is not None:
            cached = formula_engine_cache.get(strategy_key)
            if cached is not None:
                cached_formula_engine, cached_binding_subtype = cached
                if cached_binding_subtype != candidate.event_subtype:
                    raise HistoricalEvalConfigError(
                        "historical_eval cached strategy version event_binding subtype mismatch "
                        f"for strategy {strategy_key}: expected {candidate.event_subtype}, got {cached_binding_subtype}"
                    )
                return cached_formula_engine

        with SessionLocal() as session:
            spec = session.execute(select(StrategySpec).where(StrategySpec.code == strategy_key)).scalar_one_or_none()
            if spec is None:
                raise HistoricalEvalConfigError(
                    f"historical_eval strategy spec not found for subtype {candidate.event_subtype!r}"
                )

            active_version = session.execute(
                select(StrategyVersion)
                .where(
                    StrategyVersion.spec_id == spec.id,
                    StrategyVersion.is_active == True,  # noqa: E712
                )
                .order_by(StrategyVersion.version_no.desc())
                .limit(1)
            ).scalar_one_or_none()
            if active_version is None:
                raise HistoricalEvalConfigError(
                    f"historical_eval active strategy version not found for strategy {strategy_key}"
                )

            compiler_payload = HistoricalEvalViewService._parse_compiler_payload(
                active_version.compiler_payload,
                strategy_key=strategy_key,
            )
            binding_subtype = HistoricalEvalViewService._resolve_binding_subtype(
                compiler_payload,
                strategy_key=strategy_key,
            )
            if binding_subtype != candidate.event_subtype:
                raise HistoricalEvalConfigError(
                    "historical_eval active strategy version event_binding subtype mismatch "
                    f"for strategy {strategy_key}: expected {candidate.event_subtype}, got {binding_subtype}"
                )

        formula_engine = FormulaEngine(compiler_payload)
        if formula_engine_cache is not None:
            formula_engine_cache[strategy_key] = (formula_engine, binding_subtype)
        return formula_engine

    @staticmethod
    def _evaluate_candidate(
        candidate: HistoricalEventCandidate,
        bars_by_symbol: dict[str, Sequence[HistoricalBar]],
        *,
        formula_engine_cache: dict[str, _CACHED_FORMULA_ENGINE] | None = None,
    ) -> tuple[HistoricalStrategyPlan, HistoricalReplayResult]:
        formula_engine = HistoricalEvalViewService._load_formula_engine_for_candidate(
            candidate,
            formula_engine_cache=formula_engine_cache,
        )
        strategy_plan = build_strategy_plan(candidate, formula_engine=formula_engine)
        replay_result = replay_event(
            candidate,
            bars_by_symbol.get(candidate.symbol, []),
            strategy_plan,
            formula_engine=formula_engine,
        )
        return strategy_plan, replay_result

    @staticmethod
    def _base_event_fields(candidate: HistoricalEventCandidate) -> dict[str, Any]:
        return {
            "event_key": candidate.event_key,
            "symbol": candidate.symbol,
            "event_type": candidate.event_type,
            "event_subtype": candidate.event_subtype,
            "sector": None,
            "start_ts": candidate.start_ts,
            "end_ts": candidate.end_ts,
            "severity": candidate.severity,
            "baseline_score": None,
            "lob_score": None,
            "baseline_status": None,
            "lob_status": None,
            "top_features": candidate.top_features,
            "weak_label_hit": None,
            "data_quality_status": candidate.data_quality_status,
            "data_source": "historical_eval",
            "evaluation_mode": "historical",
            "as_of_date": candidate.as_of_date,
            "detector_version": candidate.detector_version,
            "parameter_hash": candidate.parameter_hash,
        }

    @staticmethod
    def _sort_candidates(candidates: Sequence[HistoricalEventCandidate]) -> list[HistoricalEventCandidate]:
        sorted_candidates = sorted(candidates, key=lambda item: item.event_key)
        sorted_candidates = sorted(sorted_candidates, key=lambda item: item.event_type)
        sorted_candidates = sorted(sorted_candidates, key=lambda item: item.symbol)
        return sorted(sorted_candidates, key=lambda item: item.trade_date, reverse=True)

    @staticmethod
    def _find_candidate_for_event_key(
        candidates: Sequence[HistoricalEventCandidate],
        event_key: str,
        parsed_event_key: ParsedEventKey | None = None,
    ) -> HistoricalEventCandidate | None:
        for candidate in candidates:
            if candidate.event_key == event_key:
                return candidate

        if parsed_event_key is None:
            return None

        for candidate in candidates:
            try:
                candidate_key = parse_event_key(candidate.event_key)
            except HistoricalEvalValidationError:
                continue
            if (
                candidate_key.symbol == parsed_event_key.symbol
                and candidate_key.event_type == parsed_event_key.event_type
                and candidate_key.event_subtype == parsed_event_key.event_subtype
                and candidate_key.trade_date == parsed_event_key.trade_date
                and candidate_key.detector_version == parsed_event_key.detector_version
                and candidate_key.parameter_hash == parsed_event_key.parameter_hash
                and candidate_key.replay_version == parsed_event_key.replay_version
                and candidate_key.as_of_date == parsed_event_key.as_of_date
                and candidate_key.source_fingerprint == parsed_event_key.source_fingerprint
            ):
                return candidate
        return None

    @staticmethod
    def _to_list_item(candidate: HistoricalEventCandidate) -> HistoricalEventListItem:
        return HistoricalEventListItem(**HistoricalEvalViewService._base_event_fields(candidate))

    @staticmethod
    def _to_detail(
        candidate: HistoricalEventCandidate,
        strategy_plan: HistoricalStrategyPlan,
        replay_result: HistoricalReplayResult,
    ) -> HistoricalEventDetail:
        completed = replay_result.trade_status == "completed"
        detail_fields = HistoricalEvalViewService._base_event_fields(candidate)
        detail_fields.update(
            {
                "trade_date": candidate.trade_date,
                "replay_version": replay_result.replay_version,
                "source_fingerprint": candidate.source_fingerprint,
                "strategy_name": strategy_plan.strategy_name,
                "strategy_action": strategy_plan.action,
                "paper_trade_status": replay_result.trade_status,
                "entry_date": replay_result.entry_date if completed else None,
                "exit_date": replay_result.exit_date if completed else None,
                "entry_price": replay_result.entry_price if completed else None,
                "exit_price": replay_result.exit_price if completed else None,
                "quantity": replay_result.quantity if completed else None,
                "holding_days": replay_result.holding_days if completed else None,
                "gross_pnl": replay_result.gross_pnl if completed else None,
                "net_pnl": replay_result.net_pnl if completed else None,
                "gross_return_bps": replay_result.gross_return_bps if completed else None,
                "net_return_bps": replay_result.net_return_bps if completed else None,
                "max_drawdown_bps": replay_result.max_drawdown_bps if completed else None,
            }
        )
        return HistoricalEventDetail(**detail_fields)

    @staticmethod
    def _to_decision(
        candidate: HistoricalEventCandidate,
        strategy_plan: HistoricalStrategyPlan,
        replay_result: HistoricalReplayResult,
    ) -> HistoricalEventDecisionResponse:
        return HistoricalEventDecisionResponse(
            event_key=candidate.event_key,
            symbol=candidate.symbol,
            data_source="historical_eval",
            evaluation_mode="historical",
            as_of_date=candidate.as_of_date,
            detector_version=candidate.detector_version,
            replay_version=replay_result.replay_version,
            source_fingerprint=candidate.source_fingerprint,
            paper_trade_status=replay_result.trade_status,
            strategy_plan=strategy_plan,
            replay_path=replay_result.replay_path,
            paper_trade=replay_result.paper_trade,
            portfolio_snapshot=replay_result.portfolio_snapshot,
        )
