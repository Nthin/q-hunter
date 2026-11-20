"""模拟交易候选池 sub-service。

负责：
- 候选池粗筛（A 股列表 → selection_filters 解析 → liquidity 排序）。
- 策略组候选快照读写（`StrategyGroupCandidateSnapshot`）与盘中只读回退。
- session 级 runtime candidate manifest 更新。
- 横向分位 / 截面因子聚合（`build_cross_section_factors`）。
- 雪球 screener / hot stock 候选评分注入。
- 板块统计简化版（`compute_sector_stats_simple`）。
- 标的当日入场冷却判定（`is_symbol_in_entry_cooldown`）。
- frozen group / members 物化（避免运行期 group/member 行被改动）。

外部调用方（zero-shim 迁移后路径）：
- `service.candidates.materialize_frozen_group(...)`
- `service.candidates.materialize_frozen_members(...)`
- `service.candidates.get_execution_candidates(...)`
- `service.candidates.update_runtime_candidate_manifest(...)`
- `service.candidates.compute_sector_stats_simple(...)`
- `service.candidates.load_xueqiu_hot_stock(...)`
- `service.candidates.build_strategy_extra_context(...)`
- `service.candidates.build_cross_section_factors(...)`
- `service.candidates.is_symbol_in_entry_cooldown(...)`
- `service.candidates.warmup_enabled_group_candidate_snapshots(...)`

候选池指纹 `build_selection_filter_hash` 也归在本模块（候选语义），
被 `strategy_group_service.py` 直接 import 使用。
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

from app.db.models import (
    PaperTrade,
    PaperTradingSession,
    StrategyGroup,
    StrategyGroupCandidateSnapshot,
)
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.execution_prefilter import (
    build_phase_a_execution_candidates,
    resolve_execution_prefilter_rules,
)
from app.services.field_data_contracts import (
    build_field_contract_runtime_dict,
    summarize_contract_violation_audit,
    summarize_contract_violation_audit_matrix,
    summarize_field_contracts,
)
from app.services.paper_trading_base import (
    SERVICE_LAYER_L0_FOUNDATION,
    BasePaperSubService,
)
from app.services.paper_trading_helpers import (
    _PAPER_TRADING_FULL_UNIVERSE_LIMIT,
    _XUEQIU_SCORE_FETCH_DEFAULT,
)
from app.services.strategy_runtime import (
    build_trade_calendar_window_start,
    filter_coarse_candidates,
    is_symbol_in_cooldown,
    resolve_selection_filters_with_contracts,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 候选池配置指纹（被 strategy_group_service.py 直接 import）
# ---------------------------------------------------------------------------

# v3 (Phase B-9): execution_prefilter 阈值被解耦后，把生效阈值显式写入指纹载荷，
# 避免不同 selection_filters.execution_prefilter 配置共享同一份历史快照。
# v2: 移除 candidate_source / hs300 候选源；模拟盘统一走全 A 股 + selection_filters。
# v1: 历史 group_id 路由阈值版本（已下线）。
_CANDIDATE_FINGERPRINT_VERSION = "phase_a_v3_rule_aware_10d_liquidity"


def build_selection_filter_hash(
    selection_filters: dict[str, Any] | None,
    *,
    universe_scope: str | None = None,
) -> str:
    filters = dict(selection_filters or {})
    # 兼容历史配置：旧版本曾支持 selection_filters.candidate_source（hs300 候选源），
    # 该候选源已移除，模拟盘统一走全 A 股 + selection_filters。
    # 计算指纹时显式忽略此 legacy key，避免策略组配置中遗留的 `candidate_source` 字段影响快照复用。
    filters.pop("candidate_source", None)
    resolved_rules = resolve_execution_prefilter_rules(selection_filters)
    fingerprint_payload = {
        "version": _CANDIDATE_FINGERPRINT_VERSION,
        "selection_filters": filters,
        "universe_scope": universe_scope or "main_board_a_share",
        "execution_prefilter": {
            "phase": "A",
            "rules": ["main_board", "non_st", "recent_10d_turnover_amount"],
            # 把生效阈值写入指纹（保持 key 顺序固定 + 显式 float / int 类型）。
            "thresholds": {
                "min_avg_turnover_rate_10d": float(
                    resolved_rules["min_avg_turnover_rate_10d"]
                ),
                "min_turnover_pass_days_10d": int(
                    resolved_rules["min_turnover_pass_days_10d"]
                ),
            },
        },
    }
    payload = json.dumps(
        fingerprint_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_execution_contracts(execution_prefilter_status: str) -> list[dict[str, Any]]:
    runtime_status = (
        "ready"
        if execution_prefilter_status == "phase_a_liquidity_prefilter"
        else "degraded"
    )
    runtime_note = (
        "daily_bars 已可用于最近10日换手率/成交额执行预筛。"
        if runtime_status == "ready"
        else "daily_bars 当前不可用或覆盖不足，已降级为 selection_filters_only。"
    )
    items: list[dict[str, Any]] = []
    for field_key in ("daily_bars.turnover_rate", "daily_bars.amount"):
        item = build_field_contract_runtime_dict(
            field_key,
            runtime_status=runtime_status,
            runtime_note=runtime_note,
        )
        if item:
            items.append(item)
    return items


# ---------------------------------------------------------------------------
# CandidatePoolService
# ---------------------------------------------------------------------------


class CandidatePoolService(BasePaperSubService):
    """候选池 sub-service。

    Phase B-16 layering（差距报告 3.4）：L0 foundation。只读 facade 共享资源
    （db / provider / bridge / registry），不调用任何其它 sub-service。
    """

    SERVICE_LAYER = SERVICE_LAYER_L0_FOUNDATION
    ALLOWED_CROSS_CALLS = frozenset()

    # ---- frozen group / members 物化 ----------------------------------------

    def materialize_frozen_group(
        self,
        group_id: int,
        group_snapshot: dict[str, Any] | None,
        action_policy_snapshot: dict[str, Any] | None,
    ) -> Any:
        snap = group_snapshot or {}
        raw_max_pct = (
            snap.get("max_position_pct", 0.2) if "max_position_pct" in snap else 0.2
        )
        max_position_pct = None if raw_max_pct is None else float(raw_max_pct)
        return SimpleNamespace(
            id=group_id,
            name=snap.get("name", f"group_{group_id}"),
            universe_scope=snap.get("universe_scope", "main_board_a_share"),
            selection_filters=snap.get("selection_filters", {}),
            rebalance_schedule=snap.get("rebalance_schedule", "daily_close"),
            signal_threshold=float(snap.get("signal_threshold", 0.5)),
            weight_mode=snap.get("weight_mode", "triggered_relative"),
            risk_budget=snap.get("risk_budget", {}),
            max_positions=int(snap.get("max_positions", 10)),
            max_position_pct=max_position_pct,
            cooldown_days=int(snap.get("cooldown_days", 0)),
            avoid_policy=snap.get("avoid_policy", "block_only"),
            execution_constraints=snap.get("execution_constraints", {}),
            action_policy=(action_policy_snapshot or snap.get("action_policy") or {}),
        )

    def materialize_frozen_members(
        self,
        group_id: int,
        member_snapshots: list[dict[str, Any]] | None,
    ) -> list[Any]:
        result = []
        for idx, member in enumerate(member_snapshots or []):
            result.append(
                SimpleNamespace(
                    id=None,
                    group_id=group_id,
                    strategy_code=member.get("strategy_code", ""),
                    weight=float(member.get("weight", 1.0)),
                    params_override=member.get("params_override") or {},
                    role=member.get("role"),
                    notes=member.get("notes"),
                    display_order=int(member.get("display_order", idx * 10)),
                    mutex_group=member.get("mutex_group"),
                    enabled=bool(member.get("enabled", True)),
                )
            )
        return result

    # ---- 雪球候选评分注入 / 策略 extra_context -----------------------------

    @staticmethod
    def _resolve_candidate_limit(
        selection_filters: dict[str, Any] | None = None,
    ) -> int:
        """解析雪球 screener 拉取 size 的参考基数。

        注意：该值**不再用于候选池硬截断**（主链粗筛 default_limit
        已经是 ``_PAPER_TRADING_FULL_UNIVERSE_LIMIT=10000``），
        仅用于决定 ``_get_xueqiu_candidate_scores`` 向雪球请求多少条
        screener 记录。历史语义保留以便 selection_filters 显式传入
        ``candidate_limit`` / ``limit`` 时同步放大抓取规模。
        """
        filters = dict(selection_filters or {})
        raw_limit = filters.get("candidate_limit", filters.get("limit"))
        if raw_limit is None:
            return _XUEQIU_SCORE_FETCH_DEFAULT
        try:
            parsed = int(raw_limit)
        except (TypeError, ValueError):
            return _XUEQIU_SCORE_FETCH_DEFAULT
        return parsed if parsed > 0 else _XUEQIU_SCORE_FETCH_DEFAULT

    def load_xueqiu_hot_stock(self) -> ProviderResult:
        try:
            return self._service._get_xueqiu_provider().get_hot_stock_rank_map(size=100)
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info={"provider": "xueqiu", "endpoint": "hot_stock"},
                error_message=str(exc),
                degrade_reason="雪球 hot_stock 加载失败",
            )

    def _get_xueqiu_candidate_scores(
        self, selection_filters: dict[str, Any] | None = None
    ) -> dict[str, float]:
        fetch_size = min(
            500, max(200, self._resolve_candidate_limit(selection_filters) * 2)
        )
        try:
            result = self._service._get_xueqiu_provider().get_screener_rank_map(
                size=fetch_size
            )
        except Exception:
            logger.debug("雪球 screener 排序加载失败", exc_info=True)
            return {}
        if not result.available or not isinstance(result.data, dict):
            return {}
        score_by_symbol = result.data.get("score_by_symbol")
        return score_by_symbol if isinstance(score_by_symbol, dict) else {}

    def build_strategy_extra_context(
        self,
        symbol: str,
        *,
        quote_snapshot: dict[str, Any] | None = None,
        xueqiu_hot_stock: dict[str, Any] | None = None,
        cross_section_factors: dict[str, dict[str, float]] | None = None,
        money_flow_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        extra_context: dict[str, Any] = {}
        if xueqiu_hot_stock is not None:
            extra_context["xueqiu_hot_stock"] = xueqiu_hot_stock
        else:
            extra_context["xueqiu_hot_stock_loader"] = self.load_xueqiu_hot_stock
        if quote_snapshot is not None:
            extra_context["quote_snapshot"] = quote_snapshot
        if cross_section_factors is not None:
            extra_context["cross_section_factors"] = cross_section_factors
        # 日级批次注入的 money_flow payload（plan §5.5）：
        # 避免 N+1 单票查询；未注入时由 _with_money_flow_loader 兜底。
        if money_flow_payload is not None:
            extra_context["money_flow"] = money_flow_payload
        return extra_context

    def build_cross_section_factors(
        self,
        *,
        symbols: list[str],
        day_northbound: dict[str, float],
        day_dragon_tiger: list[dict[str, Any]],
        day_sector_stats: dict[str, dict[str, Any]] | None,
        industry_map: dict[str, Any] | None,
        daily_bars_cache: dict[str, Any],
        day_xueqiu_hot_stock: dict[str, Any] | None,
        day_money_flow_batch: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, float]]:
        """聚合当日候选池所有 symbol 的截面/单点因子值，供策略层做横向分位。

        覆盖 5 个截面因子：
        - northbound_flow（万元）
        - dragon_tiger_strength（净买入额，元；负值代表净卖出）
        - leader_strength（板块龙头分配的 strength，仅龙头 symbol 有非零值）
        - crowding_score（同 compute_crowding_score 公式按个股算一次）
        - money_flow_main（主力净流入，万元；StockDB MCP 镜像，plan §5.5）
        """
        from app.domain.factors.base import FactorContext
        from app.domain.factors.momentum import compute_crowding_score

        result: dict[str, dict[str, float]] = {
            "northbound_flow": {},
            "dragon_tiger_strength": {},
            "leader_strength": {},
            "crowding_score": {},
            "money_flow_main": {},
        }

        # 0) money_flow_main：镜像批量读取结果（一次 SQL，plan §5.5）。
        # 横截面 map 构建门禁（评审修订 P1-4）：剔除陈旧票后的有效覆盖 <90%
        # 或沪深覆盖率差 >5pct 时整张 map 不可用（有偏样本算出的分位是错误信号），
        # 不灌入 map → 策略侧 money_flow_main MISSING_DATA。
        if day_money_flow_batch is not None:
            stats = day_money_flow_batch.get("stats") or {}
            if stats.get("usable"):
                values = day_money_flow_batch.get("values") or {}
                for sym, val in values.items():
                    try:
                        result["money_flow_main"][sym] = float(val)
                    except (TypeError, ValueError):
                        continue
            else:
                logger.debug(
                    "money_flow 横截面 map 不可用：requested=%s fresh=%s "
                    "coverage=%s gap=%s（有偏样本，整张 map 弃用）",
                    stats.get("requested"),
                    stats.get("fresh"),
                    stats.get("coverage"),
                    stats.get("sh_sz_gap"),
                )

        # 1) northbound_flow：day_northbound 已经是 {symbol: value(万元)}
        for sym, val in (day_northbound or {}).items():
            try:
                result["northbound_flow"][sym] = float(val)
            except (TypeError, ValueError):
                continue

        # 2) dragon_tiger_strength：按 symbol 合并多条上榜记录的 net_buy
        dt_lookup: dict[str, float] = {}
        for entry in day_dragon_tiger or []:
            sym = entry.get("symbol", entry.get("code", ""))
            if not sym:
                continue
            try:
                dt_lookup[sym] = dt_lookup.get(sym, 0.0) + float(
                    entry.get("net_buy", entry.get("net_buy_amount", 0))
                )
            except (TypeError, ValueError):
                continue
        result["dragon_tiger_strength"] = dt_lookup

        # 3) leader_strength：从 day_sector_stats[industry].leader 取
        if day_sector_stats:
            for industry, stats in day_sector_stats.items():
                leader = stats.get("leader") if isinstance(stats, dict) else None
                if not leader:
                    continue
                sym = leader.get("symbol")
                strength = leader.get("strength")
                if sym and strength is not None:
                    try:
                        result["leader_strength"][sym] = float(strength)
                    except (TypeError, ValueError):
                        continue

        # 4) crowding_score：对每只候选股计算当日值
        for sym in symbols:
            bars = daily_bars_cache.get(sym)
            if bars is None or bars.empty:
                continue
            try:
                ctx = FactorContext(
                    symbol=sym,
                    trade_date="",
                    daily_bars=bars,
                    extra={"xueqiu_hot_stock": day_xueqiu_hot_stock}
                    if day_xueqiu_hot_stock is not None
                    else {},
                )
                cr = compute_crowding_score(ctx)
                if cr.ok and cr.value is not None:
                    result["crowding_score"][sym] = float(cr.value)
            except Exception:
                continue

        return result

    # ---- 候选池粗筛 ---------------------------------------------------------

    def _get_coarse_candidates(
        self,
        selection_filters: dict[str, Any] | None = None,
        *,
        trade_date: str | None = None,
    ) -> tuple[list[str], str, dict[str, Any], list[str], list[dict[str, Any]]]:
        """粗筛候选池。"""
        result = self._service.provider.security_master.get_stock_list()
        if not result.available or result.data is None:
            detail = (
                result.error_message
                or result.degrade_reason
                or "A 股列表 provider 不可用"
            )
            raise RuntimeError(
                f"模拟盘候选池加载失败 | provider_status={result.status.value} | detail={detail}"
            )

        selection_trade_dates = self._load_selection_trade_dates(
            selection_filters,
            trade_date=trade_date,
        )
        selection_resolution = resolve_selection_filters_with_contracts(
            result.data,
            selection_filters,
            db=self.db,
            trade_dates=selection_trade_dates,
            trade_date=trade_date,
        )
        candidates = filter_coarse_candidates(
            result.data,
            selection_filters=selection_resolution.effective_filters,
            trade_date=trade_date,
            default_limit=_PAPER_TRADING_FULL_UNIVERSE_LIMIT,
            candidate_scores=self._get_xueqiu_candidate_scores(selection_filters),
        )
        return (
            candidates,
            selection_resolution.status,
            dict(selection_resolution.market_cap_coverage_summary),
            list(selection_resolution.notes),
            list(selection_resolution.field_contracts),
        )

    def _load_selection_trade_dates(
        self,
        selection_filters: dict[str, Any] | None,
        *,
        trade_date: str | None,
    ) -> list[str] | None:
        threshold_raw = (selection_filters or {}).get("exclude_new_listing_days_lt")
        if threshold_raw in (None, "", False):
            return None
        try:
            threshold = int(threshold_raw)
        except (TypeError, ValueError):
            return None
        if threshold <= 0:
            return None

        end_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        start_date = build_trade_calendar_window_start(end_date, threshold)
        result = self._service.provider.bars.get_trade_calendar(start_date, end_date)
        if not result.available or not result.data:
            return None
        return [str(item)[:10] for item in result.data if str(item).strip()]

    def get_execution_candidates(
        self,
        group_id: int,
        selection_filters: dict[str, Any] | None = None,
        *,
        trade_date: str | None = None,
        prefer_snapshot: bool = False,
        snapshot_fallback_trade_days: int = 3,
        snapshot_only: bool = False,
        universe_scope: str | None = None,
    ) -> tuple[
        list[str],
        list[str],
        str,
        str,
        dict[str, Any],
        list[str],
        list[dict[str, Any]],
        str | None,
        bool,
    ]:
        selection_filter_hash = build_selection_filter_hash(
            selection_filters, universe_scope=universe_scope
        )
        if prefer_snapshot:
            snapshot = self._get_recent_group_candidate_snapshot(
                group_id,
                trade_date=trade_date,
                fallback_trade_days=snapshot_fallback_trade_days,
                selection_filter_hash=selection_filter_hash,
            )
            if snapshot is not None:
                return self._build_execution_candidates_from_snapshot(
                    snapshot, requested_trade_date=trade_date
                )
            if snapshot_only:
                requested_trade_date = (trade_date or "")[:10] or datetime.now(
                    ZoneInfo("Asia/Shanghai")
                ).date().isoformat()
                return (
                    [],
                    [],
                    "snapshot_missing",
                    "snapshot_missing_readonly",
                    {},
                    [
                        f"盘中只读：{requested_trade_date} 及近 3 个交易日无匹配候选快照，仅保留持仓用于退出/风控。"
                    ],
                    [],
                    None,
                    False,
                )

        (
            base_candidates,
            selection_filter_status,
            market_cap_coverage_summary,
            selection_filter_notes,
            field_contracts,
        ) = self._get_coarse_candidates(selection_filters, trade_date=trade_date)
        execution_candidates, execution_prefilter_status, _ = (
            build_phase_a_execution_candidates(
                self.db,
                base_candidates,
                group_id=group_id,
                selection_filters=selection_filters,
                trade_date=trade_date,
            )
        )
        return (
            base_candidates,
            execution_candidates,
            execution_prefilter_status,
            selection_filter_status,
            market_cap_coverage_summary,
            selection_filter_notes,
            [*field_contracts, *_build_execution_contracts(execution_prefilter_status)],
            None,
            False,
        )

    def _get_recent_group_candidate_snapshot(
        self,
        group_id: int,
        *,
        trade_date: str | None,
        fallback_trade_days: int = 3,
        selection_filter_hash: str | None = None,
    ) -> StrategyGroupCandidateSnapshot | None:
        requested_trade_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        query = self.db.query(StrategyGroupCandidateSnapshot).filter(
            StrategyGroupCandidateSnapshot.group_id == group_id,
            StrategyGroupCandidateSnapshot.trade_date <= requested_trade_date,
        )
        if selection_filter_hash:
            query = query.filter(
                StrategyGroupCandidateSnapshot.selection_filter_hash
                == selection_filter_hash
            )
        window_start = self._resolve_snapshot_window_start(
            requested_trade_date, fallback_trade_days=fallback_trade_days
        )
        if window_start:
            query = query.filter(
                StrategyGroupCandidateSnapshot.trade_date >= window_start
            )
        return query.order_by(StrategyGroupCandidateSnapshot.trade_date.desc()).first()

    def _resolve_snapshot_window_start(
        self, trade_date: str, *, fallback_trade_days: int
    ) -> str | None:
        if fallback_trade_days <= 0:
            return trade_date
        try:
            end_dt = datetime.fromisoformat(trade_date[:10]).date()
        except ValueError:
            return None
        calendar_start = (
            end_dt - timedelta(days=max(7, fallback_trade_days * 4))
        ).isoformat()
        try:
            result = self._service.provider.bars.get_trade_calendar(
                calendar_start, trade_date[:10]
            )
        except Exception:
            result = None
        if result is not None and result.available and result.data:
            dates = [
                str(item)[:10]
                for item in result.data
                if str(item)[:10] <= trade_date[:10]
            ]
            if dates:
                return dates[-min(fallback_trade_days, len(dates))]
        return (end_dt - timedelta(days=max(1, fallback_trade_days * 2))).isoformat()

    def _build_execution_candidates_from_snapshot(
        self,
        snapshot: StrategyGroupCandidateSnapshot,
        *,
        requested_trade_date: str | None,
    ) -> tuple[
        list[str],
        list[str],
        str,
        str,
        dict[str, Any],
        list[str],
        list[dict[str, Any]],
        str | None,
        bool,
    ]:
        candidate_symbols = [
            str(symbol).strip()
            for symbol in (snapshot.candidate_symbols or [])
            if str(symbol).strip()
        ]
        base_count = int(snapshot.base_coarse_count or 0)
        base_candidates = [
            f"__snapshot_base_count_only__{idx}" for idx in range(base_count)
        ]
        requested = (requested_trade_date or "")[:10]
        stale_snapshot = bool(requested and snapshot.trade_date != requested)
        notes = list(snapshot.selection_filter_notes or [])
        if stale_snapshot:
            notes.append(
                f"盘中只读回退：使用 {snapshot.trade_date} 候选快照，目标交易日 {requested} 暂无当日快照。"
            )
        return (
            base_candidates,
            candidate_symbols,
            snapshot.execution_prefilter_status or "selection_filters_only",
            "snapshot_readonly_stale" if stale_snapshot else "snapshot_readonly",
            dict(snapshot.market_cap_coverage_summary or {}),
            notes,
            list(snapshot.field_contracts or []),
            snapshot.trade_date,
            stale_snapshot,
        )

    # ---- 候选快照写入 / runtime manifest 更新 ------------------------------

    def warmup_enabled_group_candidate_snapshots(
        self, trade_date: str | None = None
    ) -> dict[str, Any]:
        """为所有启用策略组刷新日级 execution candidates 快照。"""
        target_trade_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        groups = (
            self.db.query(StrategyGroup)
            .filter(StrategyGroup.enabled.is_(True))
            .order_by(StrategyGroup.id.asc())
            .all()
        )
        summary: dict[str, Any] = {
            "trade_date": target_trade_date,
            "group_count": len(groups),
            "refreshed": 0,
            "errors": [],
        }
        for group in groups:
            try:
                selection_filter_hash = build_selection_filter_hash(
                    group.selection_filters, universe_scope=group.universe_scope
                )
                (
                    base_candidates,
                    execution_candidates,
                    execution_prefilter_status,
                    selection_filter_status,
                    market_cap_coverage_summary,
                    selection_filter_notes,
                    field_contracts,
                    _,
                    _,
                ) = self.get_execution_candidates(
                    group.id,
                    group.selection_filters,
                    trade_date=target_trade_date,
                    prefer_snapshot=False,
                    universe_scope=group.universe_scope,
                )
                self.upsert_group_candidate_snapshot(
                    group_id=group.id,
                    trade_date=target_trade_date,
                    selection_filter_hash=selection_filter_hash,
                    base_candidate_symbols=base_candidates,
                    execution_candidate_symbols=execution_candidates,
                    position_symbols=[],
                    execution_prefilter_status=execution_prefilter_status,
                    selection_filter_status=selection_filter_status,
                    market_cap_coverage_summary=market_cap_coverage_summary,
                    selection_filter_notes=selection_filter_notes,
                    field_contracts=field_contracts,
                    allow_fingerprint_overwrite=True,
                )
                self.db.commit()
                summary["refreshed"] = int(summary["refreshed"]) + 1
            except Exception as exc:
                self.db.rollback()
                summary["errors"].append(
                    f"group {group.id}: {type(exc).__name__}: {exc}"
                )
                logger.exception("策略组 %d 候选快照预热失败", group.id)
        return summary

    def update_runtime_candidate_manifest(
        self,
        session: PaperTradingSession,
        *,
        base_candidate_symbols: list[str],
        execution_candidate_symbols: list[str],
        position_symbols: list[str],
        execution_prefilter_status: str,
        selection_filter_status: str,
        market_cap_coverage_summary: dict[str, Any],
        selection_filter_notes: list[str],
        field_contracts: list[dict[str, Any]],
        candidate_trade_date: str | None = None,
        used_snapshot_trade_date: str | None = None,
        stale_snapshot: bool = False,
    ) -> None:
        manifest = dict(session.input_manifest or {})
        runtime_symbols = list(
            dict.fromkeys([*position_symbols, *execution_candidate_symbols])
        )
        field_contract_summary = summarize_field_contracts(field_contracts)
        contract_violation_audit_summary = summarize_contract_violation_audit(
            field_contracts
        )
        contract_violation_audit_matrix = summarize_contract_violation_audit_matrix(
            field_contracts
        )
        manifest.update(
            {
                "base_coarse_count": len(base_candidate_symbols),
                "execution_candidate_count": len(execution_candidate_symbols),
                "runtime_candidate_count": len(runtime_symbols),
                "runtime_position_count": len(
                    {symbol for symbol in position_symbols if symbol}
                ),
                "candidate_runtime_mode": "positions_plus_selection_filters",
                "selection_filter_status": selection_filter_status,
                "market_cap_coverage_summary": dict(market_cap_coverage_summary),
                "selection_filter_notes": list(selection_filter_notes),
                "execution_prefilter_status": execution_prefilter_status,
                "contract_violation_count": int(
                    field_contract_summary["degraded_count"]
                ),
                "field_contract_summary": field_contract_summary,
                "contract_violation_audit_summary": contract_violation_audit_summary,
                "contract_violation_audit_matrix": contract_violation_audit_matrix,
                "field_contracts": list(field_contracts),
                "candidate_trade_date": candidate_trade_date
                or used_snapshot_trade_date,
                "used_snapshot_trade_date": used_snapshot_trade_date,
                "stale_snapshot": stale_snapshot,
            }
        )
        session.input_manifest = manifest

    def upsert_group_candidate_snapshot(
        self,
        *,
        group_id: int,
        trade_date: str,
        selection_filter_hash: str | None,
        base_candidate_symbols: list[str],
        execution_candidate_symbols: list[str],
        position_symbols: list[str],
        execution_prefilter_status: str,
        selection_filter_status: str,
        market_cap_coverage_summary: dict[str, Any],
        selection_filter_notes: list[str],
        field_contracts: list[dict[str, Any]],
        allow_fingerprint_overwrite: bool = False,
    ) -> bool:
        if selection_filter_status.startswith("snapshot_readonly"):
            return False
        runtime_symbols = list(
            dict.fromkeys([*position_symbols, *execution_candidate_symbols])
        )
        held_symbols = [symbol for symbol in dict.fromkeys(position_symbols) if symbol]
        candidate_symbols = [
            symbol for symbol in dict.fromkeys(execution_candidate_symbols) if symbol
        ]
        field_contract_summary = summarize_field_contracts(field_contracts)
        contract_violation_audit_summary = summarize_contract_violation_audit(
            field_contracts
        )
        contract_violation_audit_matrix = summarize_contract_violation_audit_matrix(
            field_contracts
        )
        snapshot = (
            self.db.query(StrategyGroupCandidateSnapshot)
            .filter(
                StrategyGroupCandidateSnapshot.group_id == group_id,
                StrategyGroupCandidateSnapshot.trade_date == trade_date,
            )
            .first()
        )
        if snapshot is None:
            snapshot = StrategyGroupCandidateSnapshot(
                group_id=group_id,
                trade_date=trade_date,
            )
            self.db.add(snapshot)
        elif (
            snapshot.selection_filter_hash
            and selection_filter_hash
            and snapshot.selection_filter_hash != selection_filter_hash
            and not allow_fingerprint_overwrite
        ):
            selection_filter_notes = [
                *selection_filter_notes,
                "snapshot_fingerprint_conflict：同日已存在不同候选配置指纹快照，未覆盖旧 session 快照。",
            ]
            logger.warning(
                "策略组候选快照指纹冲突，跳过覆盖 | group_id=%s trade_date=%s existing=%s new=%s",
                group_id,
                trade_date,
                snapshot.selection_filter_hash,
                selection_filter_hash,
            )
            return False
        snapshot.selection_filter_hash = selection_filter_hash
        snapshot.base_coarse_count = len(base_candidate_symbols)
        snapshot.execution_candidate_count = len(candidate_symbols)
        snapshot.runtime_candidate_count = len(runtime_symbols)
        snapshot.held_symbol_count = len(held_symbols)
        snapshot.execution_prefilter_status = execution_prefilter_status
        snapshot.selection_filter_status = selection_filter_status
        snapshot.market_cap_coverage_summary = dict(market_cap_coverage_summary)
        snapshot.selection_filter_notes = list(selection_filter_notes)
        snapshot.field_contract_summary = field_contract_summary
        snapshot.contract_violation_count = int(
            field_contract_summary["degraded_count"]
        )
        snapshot.contract_violation_audit_summary = contract_violation_audit_summary
        snapshot.contract_violation_audit_matrix = contract_violation_audit_matrix
        snapshot.field_contracts = list(field_contracts)
        snapshot.candidate_symbols = candidate_symbols
        snapshot.held_symbols = held_symbols
        self.db.flush()
        return True

    # ---- 入场冷却 -----------------------------------------------------------

    def is_symbol_in_entry_cooldown(
        self,
        session_id: int,
        symbol: str,
        trade_date: str,
        group: StrategyGroup,
    ) -> bool:
        cooldown_days = int(getattr(group, "cooldown_days", 0) or 0)
        if cooldown_days <= 0:
            return False

        row = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.symbol == symbol,
                PaperTrade.direction == "buy",
                PaperTrade.order_status.in_(
                    ["filled", "submitted", "partially_filled"]
                ),
            )
            .order_by(PaperTrade.submitted_at.desc(), PaperTrade.created_at.desc())
            .first()
        )
        if row is None:
            return False

        last_trade_dt = row.submitted_at or row.created_at
        if last_trade_dt is None:
            return False

        last_trade_date = (
            last_trade_dt.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
        )
        return is_symbol_in_cooldown(trade_date, last_trade_date, cooldown_days)

    # ---- 板块统计简化版 -----------------------------------------------------

    def compute_sector_stats_simple(
        self,
        industry_map: dict[str, Any],
        day_northbound: dict[str, float],
        day_dragon_tiger: list[dict[str, Any]],
        realtime_returns: dict[str, float] | None = None,
        sym_ret_out: dict[str, float] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """简化版板块统计：通过 pytdx 或传入的涨跌幅计算。

        ``sym_ret_out`` 给定时回写本次取到的涨跌幅，供同一轮第二张板块图
        （如 THS 概念）复用，避免重复发起全市场 pytdx 批量快照。
        """
        sym_ret: dict[str, float] = {}
        if realtime_returns is not None:
            sym_ret = dict(realtime_returns)
        else:
            # 收集所有行业成分股，通过 pytdx 批量获取涨跌幅
            all_symbols: list[str] = []
            for symbols in industry_map.get("industry_to_symbols", {}).values():
                all_symbols.extend(symbols)
            all_symbols = list(set(all_symbols))
            if not all_symbols:
                return {}

            try:
                rmp = self._service._get_realtime_market_provider()
                if rmp.pytdx_enabled:
                    from app.services.data.pytdx_provider import PytdxProvider

                    pytdx = PytdxProvider()
                    snapshots = pytdx.batch_get_quote_snapshots(all_symbols)
                    for code, data in snapshots.items():
                        lp = data.get("last_price")
                        pc = data.get("prev_close")
                        if lp and pc and pc > 0:
                            sym_ret[str(code).strip().zfill(6)] = (lp - pc) / pc
                else:
                    logger.debug("板块统计: pytdx 未启用，跳过")
                    return {}
            except Exception:
                logger.debug("板块统计获取 pytdx 涨跌幅失败", exc_info=True)
                return {}

        if sym_ret_out is not None:
            sym_ret_out.update(sym_ret)

        if not sym_ret:
            return {}

        # 龙虎榜查找表
        dt_lookup: dict[str, float] = {}
        for entry in day_dragon_tiger:
            sym = entry.get("symbol", entry.get("code", ""))
            dt_lookup[sym] = dt_lookup.get(sym, 0.0) + float(
                entry.get("net_buy", entry.get("net_buy_amount", 0))
            )

        industry_to_symbols = industry_map.get("industry_to_symbols", {})
        stats: dict[str, dict[str, Any]] = {}

        for industry, symbols in industry_to_symbols.items():
            if len(symbols) < 3:
                continue
            rets = [(s, sym_ret[s]) for s in symbols if s in sym_ret]
            if not rets:
                continue

            rising = sum(1 for _, r in rets if r > 0.005)
            breadth = rising / len(rets)
            rets_sorted = sorted(rets, key=lambda x: x[1], reverse=True)

            leader = None
            best_score = -1.0
            for sym, ret in rets_sorted[:10]:
                score = max(0.0, ret) * 5.0
                if sym in dt_lookup and dt_lookup[sym] > 0:
                    score += min(1.0, dt_lookup[sym] / 50000000) * 3.0
                # 2026-08-03 方案 B（6.2b 第 7 条）：移除北向 +0.5——day_northbound
                # 日级恒空 dict、盘中无 ENABLED 策略声明 northbound lane，恒不触发的
                # 死分支（与 sector_leader_diffusion/intraday_execution_follow 同步清理）
                if score > best_score:
                    best_score = score
                    leader = {
                        "symbol": sym,
                        "ret": ret,
                        "strength": min(1.0, score / 5.0),
                        "has_dragon_tiger": sym in dt_lookup,
                    }

            stats[industry] = {
                "breadth": breadth,
                "leader": leader,
                "size": len(rets),
                "returns_sorted": rets_sorted,
            }
        return stats
