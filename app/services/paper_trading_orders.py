"""模拟交易下单 sub-service。

负责：
- `place_buy_order` / `place_sell_order` 通过 bridge 下单并落库 PaperTrade。
- 卖出价格兜底链 `get_sell_fallback_price`（avg_cost → prev_close → bridge mv → 最近一日 close）。
- 收盘价 / 前收价工具 `get_close_price` / `get_prev_close`。
- bridge 响应原始 extra 抽取。

跨域调用：
- 卖单走 `service.reconciler.find_same_day_blocking_sell_trade(...)` 阻塞同日重试。
- 卖单成交后调 `service.reconciler.apply_trade_pnl_if_possible(...)` 回填 PnL。

调用方迁移路径（zero-shim）：
- `service.orders.place_buy_order(...)`
- `service.orders.place_sell_order(...)`
- `service.orders.get_close_price(...)` / `service.orders.get_prev_close(...)`
"""

from __future__ import annotations

import logging
import math
from datetime import date as date_type
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.db.models import PaperPosition, PaperTrade, PaperTradingSession
from app.services.order_notifier import OrderNotice, notify_order_placed
from app.services.paper_trading_accounting import normalize_execution_fees
from app.services.paper_trading_generation import get_session_generation
from app.services.paper_trading_base import (
    SERVICE_LAYER_L1_ATOMIC,
    BasePaperSubService,
)
from app.services.paper_trading_helpers import (
    ORDER_STATUS_SUBMISSION_UNKNOWN,
    RAW_EXECUTION_EXTRA_KEYS,
    _LIMIT_UP_BUY_HOLD_KEY,
    RETRY_ATTEMPT_KEY,
    RETRY_LAST_ATTEMPT_AT_KEY,
    RETRY_PARENT_TRADE_ID_KEY,
    RETRY_ROOT_TRADE_ID_KEY,
    RETRY_TRIGGER_REASON_KEY,
    _coerce_positive_int,
    _format_order_price_text,
    _is_limit_up_buy_price,
    _normalize_order_price,
    _quantize_internal_order_price,
    _resolve_retry_trigger_reason,
    _utc_now,
    _validate_price_limit,
    classify_trade_submission_result,
    make_retry_idempotency_key,
    make_trade_idempotency_prefix,
)

logger = logging.getLogger(__name__)


def _build_entry_thesis_extra_patch(
    entry_thesis: dict[str, Any] | None,
    parent_trade: PaperTrade | None,
) -> dict[str, Any]:
    """构造 ``PaperTrade.extra.entry_thesis`` patch（2026-08-31 委托行为修正 T5）。

    - 新单：直接使用传入的 thesis；
    - retry（``parent_trade`` 非空）：继承 parent 已冻结的 thesis，不重新解释
      当前信号；parent 无 thesis 时才退回传入值。
    """
    if parent_trade is not None:
        parent_extra = (
            parent_trade.extra if isinstance(parent_trade.extra, dict) else {}
        )
        inherited = parent_extra.get("entry_thesis")
        if isinstance(inherited, dict) and inherited:
            return {"entry_thesis": dict(inherited)}
    if isinstance(entry_thesis, dict) and entry_thesis:
        return {"entry_thesis": dict(entry_thesis)}
    return {}


class OrderPlacementService(BasePaperSubService):
    """下单 sub-service。

    Phase B-16 layering（差距报告 3.4）：L1 atomic。同层 peer 仅允许
    ``reconciler``（卖单阻塞 + PnL 回填）与 ``attribution``（归因写入）。
    不持有 L0 依赖（会话由调用方传入）。
    """

    SERVICE_LAYER = SERVICE_LAYER_L1_ATOMIC
    ALLOWED_CROSS_CALLS = frozenset({"reconciler", "attribution"})

    # ---- 价格 helper --------------------------------------------------------

    def _resolve_verified_prev_trade_date(
        self, trade_date: str, symbol: str | None = None
    ) -> tuple[bool, str | None]:
        """用局部交易日历证明解析 < trade_date 的真实前一交易日。

        返回 ``(supported, prev_date)``：当 provider 支持局部日历证明时 ``supported=True``
        （即使因日历缺失/截断无法证实而返回 ``prev_date=None``）。宽窗日历不可覆盖时，
        若指定了 ``symbol`` 且未复权缓存存在最近候选日，仍需局部日历证实中间无其他交易日。
        """
        bars = getattr(getattr(self._service, "provider", None), "bars", None)
        resolve_fn = getattr(bars, "_resolve_verified_adjacent_trade_date", None)
        if not callable(resolve_fn):
            return False, None
        target = trade_date[:10]
        shared_primary_fn = getattr(
            bars, "_resolve_shared_primary_prev_trade_date", None
        )
        if callable(shared_primary_fn):
            try:
                primary_prev = shared_primary_fn(target, direction=-1)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                primary_prev = None
            if (
                isinstance(primary_prev, str)
                and len(primary_prev) >= 10
                and primary_prev[:10] < target
            ):
                return True, primary_prev[:10]
        try:
            prev_td = resolve_fn(trade_date, direction=-1)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            prev_td = None
        cal_prev = (
            prev_td[:10] if isinstance(prev_td, str) and len(prev_td) >= 10 else None
        )
        if symbol:
            cached_raw_fn = getattr(
                bars, "_resolve_verified_prev_from_cached_raw", None
            )
            if callable(cached_raw_fn):
                try:
                    try:
                        cand_td = cached_raw_fn(
                            symbol, trade_date, after_date=cal_prev
                        )
                    except TypeError:
                        cand_td = cached_raw_fn(symbol, trade_date)
                except (AttributeError, RuntimeError, TypeError, ValueError):
                    cand_td = None
                if isinstance(cand_td, str) and len(cand_td) >= 10:
                    cand_norm = cand_td[:10]
                    if cand_norm < target and (
                        cal_prev is None or cand_norm > cal_prev
                    ):
                        return True, cand_norm
        return True, cal_prev

    def _resolve_verified_sell_dates(
        self, end_date: str, symbol: str | None = None
    ) -> tuple[bool, list[str] | None]:
        """与昨收共用局部日历证明，解析卖出兜底允许尝试的目标/前一交易日列表。"""
        bars = getattr(getattr(self._service, "provider", None), "bars", None)
        resolve_fn = getattr(bars, "_resolve_verified_sell_fallback_dates", None)
        if not callable(resolve_fn):
            return False, None
        target = end_date[:10]
        shared_primary_fn = getattr(
            bars, "_resolve_shared_primary_prev_trade_date", None
        )
        if callable(shared_primary_fn):
            try:
                primary_prev = shared_primary_fn(target, direction=-1)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                primary_prev = None
            if (
                isinstance(primary_prev, str)
                and len(primary_prev) >= 10
                and primary_prev[:10] < target
            ):
                return True, [target, primary_prev[:10]]
        try:
            dates = resolve_fn(end_date)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return True, None
        if isinstance(dates, list) and all(
            isinstance(d, str) and len(d) >= 10 for d in dates
        ):
            resolved = [d[:10] for d in dates]
            prev_in_resolved = max((d for d in resolved if d < target), default=None)
            if symbol:
                cached_raw_fn = getattr(
                    bars, "_resolve_verified_prev_from_cached_raw", None
                )
                if callable(cached_raw_fn):
                    try:
                        try:
                            cand_td = cached_raw_fn(
                                symbol, target, after_date=prev_in_resolved
                            )
                        except TypeError:
                            cand_td = cached_raw_fn(symbol, target)
                    except (AttributeError, RuntimeError, TypeError, ValueError):
                        cand_td = None
                    if isinstance(cand_td, str) and len(cand_td) >= 10:
                        cand_norm = cand_td[:10]
                        if cand_norm < target and (
                            prev_in_resolved is None or cand_norm > prev_in_resolved
                        ):
                            resolved = [d for d in resolved if d >= target]
                            resolved.append(cand_norm)
            return True, resolved
        return True, None

    @staticmethod
    def _extract_exact_date_close(result: Any, target_date: str) -> float | None:
        if result is None or not getattr(result, "available", False):
            return None
        df = getattr(result, "data", None)
        if df is None or df.empty or "close" not in df.columns:
            return None
        target = target_date[:10]
        try:
            date_col = "__bt_date_key" if "__bt_date_key" in df.columns else "date"
            if date_col in df.columns:
                matched = df[df[date_col].astype(str).str[:10] == target]
                if matched.empty:
                    return None
                val = float(matched["close"].iloc[-1])
            elif len(df) == 1:
                val = float(df["close"].iloc[-1])
            else:
                return None
            return val if math.isfinite(val) and val > 0 else None
        except (IndexError, TypeError, ValueError):
            return None

    def get_close_price(self, symbol: str, trade_date: str) -> float | None:
        """委托和持仓估值只使用目标交易日实际报价，不使用分析用的后复权价格。"""
        result = self._service.provider.bars.get_daily_bars(
            symbol, trade_date, trade_date, adjust="", persist_to_db=False
        )
        return self._extract_exact_date_close(result, trade_date)

    def get_prev_close(self, symbol: str, trade_date: str) -> float | None:
        """获取真实前一交易日未复权收盘价，用于涨跌停预校验。

        优先按局部已验证交易日历定位 ``< trade_date`` 的最近交易日（验证候选日至目标日
        之间无其他交易日即可，不被更早期 30/10 天历史覆盖缺失绑架）并精确取该日未复权收盘价：
        - 不依赖 ``trade_date`` 当日收盘发布（盘中或当日上游异常不影响已缓存昨收）；
        - 不要求 10/30 天历史全量覆盖，跨周末/长假均由日历证实，不猜节假日；
        - 前一交易日缺失或邻接无法证实时返回 None，不拿更早陈旧交易日冒充昨收。
        """
        td = date_type.fromisoformat(trade_date)
        supported, target_prev_date = self._resolve_verified_prev_trade_date(
            trade_date, symbol=symbol
        )
        if target_prev_date is not None:
            result = self._service.provider.bars.get_daily_bars(
                symbol,
                target_prev_date,
                target_prev_date,
                adjust="",
                persist_to_db=False,
            )
            return self._extract_exact_date_close(result, target_prev_date)

        # 日历不可验证或单测桩场景：仅当自然日前一日存在精确行情（间隔 1 自然日，中间不可能
        # 插入其他交易日）时采信前收；真实 provider 下绝不猜跨周末/节假日。
        if td.weekday() in (1, 2, 3, 4):
            yesterday = (td - timedelta(days=1)).isoformat()
            yest_result = self._service.provider.bars.get_daily_bars(
                symbol, yesterday, yesterday, adjust="", persist_to_db=False
            )
            yest_close = self._extract_exact_date_close(yest_result, yesterday)
            if yest_close is not None:
                return yest_close
        if supported:
            return None

        result = self._service.provider.bars.get_daily_bars(
            symbol,
            (td - timedelta(days=10)).isoformat(),
            trade_date,
            adjust="",
            persist_to_db=False,
        )
        if not result.available or result.data is None:
            return None
        df = result.data
        if df.empty or "close" not in df.columns:
            return None
        info = getattr(result, "query_info", None) or {}
        try:
            date_col = "__bt_date_key" if "__bt_date_key" in df.columns else "date"
            if date_col in df.columns:
                prev_df = df[df[date_col].astype(str).str[:10] < trade_date]
                if prev_df.empty:
                    return None
                prev_row_date = str(prev_df[date_col].iloc[-1])[:10]
                if (
                    info.get("coverage_complete") is not True
                    and (td - date_type.fromisoformat(prev_row_date)).days != 1
                ):
                    return None
                val = float(prev_df["close"].iloc[-1])
                return val if math.isfinite(val) and val > 0 else None
            if len(df) < 2:
                return None
            val = float(df["close"].iloc[-2])
            return val if math.isfinite(val) and val > 0 else None
        except (IndexError, TypeError, ValueError):
            return None

    def get_sell_fallback_price(
        self,
        session_id: int,
        symbol: str,
        prev_close: float | None,
        trade_date: str | None = None,
    ) -> float | None:
        """卖出价格兜底链：本地持仓 avg_cost → prev_close → bridge 持仓市价 → 最近一日收盘价。

        由内部记账均价或持仓市值/数量推导申报价时，按交易所分档（ROUND_HALF_UP）取整分，
        不修改持久持仓 avg_cost 与成交归因 cost_basis_at_fill。
        """
        # 1. 本地持仓 avg_cost（记账均价仅在构造申报价时取合法整分）
        pos = (
            self.db.query(PaperPosition)
            .filter(
                PaperPosition.session_id == session_id,
                PaperPosition.symbol == symbol,
            )
            .first()
        )
        if pos is not None and pos.avg_cost is not None and pos.avg_cost > 0:
            quantized = _quantize_internal_order_price(pos.avg_cost)
            if quantized is not None:
                return quantized
        # 2. 前收盘价
        if prev_close is not None and prev_close > 0:
            normalized = _normalize_order_price(prev_close)
            if normalized is not None:
                return normalized
        # 3. bridge 持仓推导市价（仅在构造申报价时取合法整分）
        if pos is not None and pos.market_value and pos.quantity and pos.quantity > 0:
            derived = pos.market_value / pos.quantity
            if derived > 0:
                quantized = _quantize_internal_order_price(derived)
                if quantized is not None:
                    return quantized

        # 4. 最近一日收盘价（与昨收共用局部日历证明，不拿多日陈旧缓存冒充）
        try:
            end_date = trade_date
            if end_date is None:
                end_date = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            parsed_end_date = date_type.fromisoformat(end_date)
            _, candidate_dates = self._resolve_verified_sell_dates(
                end_date, symbol=symbol
            )
            if candidate_dates is not None:
                for cand_date in candidate_dates:
                    daily_result = self._service.provider.bars.get_daily_bars(
                        symbol, cand_date, cand_date, adjust="", persist_to_db=False
                    )
                    close_price = self._extract_exact_date_close(
                        daily_result, cand_date
                    )
                    if close_price is not None:
                        return close_price
            else:
                cand_fallback = [end_date]
                if parsed_end_date.weekday() in (1, 2, 3, 4):
                    cand_fallback.append(
                        (parsed_end_date - timedelta(days=1)).isoformat()
                    )
                for cand_date in cand_fallback:
                    daily_result = self._service.provider.bars.get_daily_bars(
                        symbol, cand_date, cand_date, adjust="", persist_to_db=False
                    )
                    close_price = self._extract_exact_date_close(
                        daily_result, cand_date
                    )
                    if close_price is not None:
                        return close_price
        except Exception:
            logger.debug(
                "sell fallback failed when reading daily close: session_id=%s symbol=%s",
                session_id,
                symbol,
                exc_info=True,
            )

        logger.warning(
            "sell order skipped NEEDS_MANUAL_REVIEW: session_id=%s symbol=%s 无法获取任何可用卖出价格",
            session_id,
            symbol,
        )
        return None

    # ---- bridge 响应抽取 ----------------------------------------------------

    @staticmethod
    def _extract_bridge_raw_extra(resp: dict[str, Any]) -> dict[str, Any]:
        source_key_map = {"raw_error_message": "error"}
        return {
            key: resp.get(source_key_map.get(key, key))
            for key in sorted(RAW_EXECUTION_EXTRA_KEYS)
        }

    @staticmethod
    def _build_execution_fee_extra(
        resp: dict[str, Any], *, filled_quantity: int | float | None = None
    ) -> dict[str, Any]:
        patch = {
            "execution_fees": normalize_execution_fees(
                resp,
                filled_quantity=filled_quantity,
                source="bridge_order_response",
            )
        }
        # 只有 broker 明确提供全生命周期费用覆盖时才保留该声明；不由本地推测。
        for key in ("realized_fee_coverage", "realized_pnl_fee_total"):
            if resp.get(key) is not None:
                patch[key] = resp[key]
        return patch

    @staticmethod
    def _build_retry_extra_patch(
        parent_trade: PaperTrade | None,
        retry_attempt: int,
        now: datetime,
    ) -> dict[str, Any]:
        """构造 retry trade extra 的元数据 patch（首单返回空 dict）。"""
        if retry_attempt <= 0 or parent_trade is None:
            return {}
        parent_extra = (
            parent_trade.extra if isinstance(parent_trade.extra, dict) else {}
        )
        root_id = _coerce_positive_int(
            parent_extra.get(RETRY_ROOT_TRADE_ID_KEY)
        ) or _coerce_positive_int(parent_trade.id)
        trigger_reason = _resolve_retry_trigger_reason(parent_trade) or ""
        return {
            RETRY_ATTEMPT_KEY: int(retry_attempt),
            RETRY_PARENT_TRADE_ID_KEY: int(parent_trade.id),
            RETRY_ROOT_TRADE_ID_KEY: int(root_id) if root_id else None,
            RETRY_LAST_ATTEMPT_AT_KEY: now.isoformat(),
            RETRY_TRIGGER_REASON_KEY: trigger_reason,
        }

    # ---- 买单 ---------------------------------------------------------------

    def place_buy_order(
        self,
        session: PaperTradingSession,
        symbol: str,
        quantity: int,
        price: float,
        trade_date: str,
        trigger_code: str,
        prev_close: float | None = None,
        slot_label: str | None = None,
        *,
        retry_attempt: int = 0,
        parent_trade: PaperTrade | None = None,
        entry_thesis: dict[str, Any] | None = None,
        sizing_basis: dict[str, Any] | None = None,
        commit: bool = True,
    ) -> PaperTrade | None:
        """通过 bridge 下买单并记录本地 PaperTrade。

        retry 模式（``retry_attempt > 0`` 且 ``parent_trade`` 不为空）下：
        - idempotency_key 走 ``parent.idempotency_key + _retry{N}``，绕过原 key 防重；
        - extra 中追加 retry 元数据（attempt / parent / root / last_attempt_at / trigger）。

        ``entry_thesis``（2026-08-31 委托行为修正 T5）：新单直接冻结完整入场
        thesis 到 ``PaperTrade.extra.entry_thesis``；retry 继承 root/parent 已冻结的
        thesis，不重新解释当前信号（避免重报时信号已漂移导致口径不一致）。
        """
        if (
            retry_attempt > 0
            and parent_trade is not None
            and parent_trade.idempotency_key
        ):
            idempotency_key = make_retry_idempotency_key(
                parent_trade.idempotency_key, retry_attempt
            )
        else:
            slot_label = slot_label or trigger_code
            idempotency_key = (
                f"{make_trade_idempotency_prefix(session.id, trade_date, symbol)}_buy"
            )
            if slot_label:
                idempotency_key += f"_{slot_label}"
        existing_trade = (
            self.db.query(PaperTrade)
            .filter(PaperTrade.idempotency_key == idempotency_key)
            .first()
        )
        if existing_trade is not None:
            setattr(existing_trade, "_idempotent_replay", True)
            return existing_trade
        retry_extra_patch = self._build_retry_extra_patch(
            parent_trade, retry_attempt, _utc_now()
        )
        thesis_patch = _build_entry_thesis_extra_patch(entry_thesis, parent_trade)
        sizing_basis_patch = (
            {"sizing_basis": dict(sizing_basis)}
            if isinstance(sizing_basis, dict)
            else {}
        )
        normalized_price = _normalize_order_price(price)
        effective_price = normalized_price if normalized_price is not None else price

        limit_up_hold_extra = (
            {_LIMIT_UP_BUY_HOLD_KEY: True}
            if _is_limit_up_buy_price(symbol, effective_price, prev_close)
            else {}
        )

        # 涨跌停预校验
        valid, reason = _validate_price_limit(symbol, effective_price, prev_close)
        if not valid:
            logger.warning(
                "buy order price_rejected: symbol=%s price=%s reason=%s",
                symbol,
                _format_order_price_text(effective_price),
                reason,
            )
            rejection_category, recommended_action = classify_trade_submission_result(
                None,
                price_rejected=True,
            )
            trade = PaperTrade(
                session_id=session.id,
                symbol=symbol,
                direction="buy",
                idempotency_key=idempotency_key,
                quantity=quantity,
                submitted_price=effective_price,
                trigger_strategy_code=trigger_code,
                submitted_at=_utc_now(),
                order_status="price_rejected",
                extra={
                    "rejection_reason": reason,
                    "prev_close": prev_close,
                    "rejection_category": rejection_category,
                    "recommended_action": recommended_action,
                    "execution_fees": normalize_execution_fees(
                        {}, filled_quantity=0, source="price_rejected"
                    ),
                    "config_generation": get_session_generation(session),
                    **retry_extra_patch,
                    **thesis_patch,
                    **sizing_basis_patch,
                },
            )
            self.db.add(trade)
            self._finalize_buy_trade(trade, commit=commit)
            return trade

        resp = self._service.bridge.place_order(
            idempotency_key=idempotency_key,
            symbol=symbol,
            side="BUY",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=effective_price,
        )

        bridge_raw_extra = self._extract_bridge_raw_extra(resp)
        rejection_category, recommended_action = classify_trade_submission_result(
            resp,
            price_rejected=False,
        )
        trade_extra = {
            **bridge_raw_extra,
            **self._build_execution_fee_extra(
                resp, filled_quantity=resp.get("filled_quantity")
            ),
            "config_generation": get_session_generation(session),
            **sizing_basis_patch,
        }

        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction="buy",
            idempotency_key=idempotency_key,
            quantity=quantity,
            submitted_price=effective_price,
            trigger_strategy_code=trigger_code,
            submitted_at=_utc_now(),
            extra={
                **trade_extra,
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                **limit_up_hold_extra,
                **retry_extra_patch,
                **thesis_patch,
            },
        )

        submission = resp.get("submission_status")
        if submission == "accepted":
            trade.order_status = str(resp.get("order_status") or "submitted")
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.filled_quantity = int(resp.get("filled_quantity", 0))
            if resp.get("avg_fill_price"):
                trade.filled_price = float(resp["avg_fill_price"])
        elif submission == "broker_rejected":
            trade.order_status = "rejected"
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **trade_extra,
                "submission_status": "broker_rejected",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                "rejection_reason": (
                    resp.get("error")
                    or resp.get("ord_rej_reason_detail")
                    or resp.get("ord_rej_reason")
                ),
                **retry_extra_patch,
                **thesis_patch,
            }
        elif submission == "unknown":
            trade.order_status = ORDER_STATUS_SUBMISSION_UNKNOWN
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **trade_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": "unknown",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                **limit_up_hold_extra,
                **retry_extra_patch,
                **thesis_patch,
            }
        else:
            trade.order_status = "bridge_error"
            trade.extra = {
                **trade_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": resp.get("submission_status", "rejected"),
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                **retry_extra_patch,
                **thesis_patch,
            }

        # 通知快照必须在 commit 前构建：SessionLocal expire_on_commit=True，
        # 提交后读 ORM 属性会触发 DB 回源，违背通知旁路"发送线程无 DB"约束。
        self.db.add(trade)
        self._finalize_buy_trade(trade, commit=commit)
        return trade

    def _finalize_buy_trade(self, trade: PaperTrade, *, commit: bool) -> None:
        """flush 拿 id；默认 commit。``commit=False`` 供行锁调用方在同一事务收尾。"""
        notice = OrderNotice.from_trade(trade)
        if commit:
            self.db.commit()
            self._service.attribution.upsert_trade_attribution(trade.id)
            notify_order_placed(notice)
            return
        self.db.flush()

    # ---- 卖单 ---------------------------------------------------------------

    def place_sell_order(
        self,
        session: PaperTradingSession,
        symbol: str,
        quantity: int,
        trade_date: str,
        trigger_code: str,
        prev_close: float | None = None,
        price: float | None = None,
        slot_label: str | None = None,
        *,
        retry_attempt: int = 0,
        parent_trade: PaperTrade | None = None,
    ) -> PaperTrade | None:
        """通过 bridge 下卖单并记录本地 PaperTrade。

        retry 模式（``retry_attempt > 0`` 且 ``parent_trade`` 不为空）下：
        - idempotency_key 走 ``parent.idempotency_key + _retry{N}``；
        - 跳过 ``find_same_day_blocking_sell_trade`` 检查（父 trade 的"在途"语义已转移给 child）；
        - extra 中追加 retry 元数据。
        """
        if price is None or price <= 0:
            price = self.get_close_price(symbol, trade_date)
        if price is None or price <= 0:
            price = self.get_sell_fallback_price(
                session.id,
                symbol,
                prev_close,
                trade_date=trade_date,
            )
        if price is None or price <= 0:
            # 仅告警不推送：该分支不落库，reconciler 会对 None 下一轮重试，
            # 推送会随盘中重试周期形成重复通知风暴。
            return None

        cost_basis_at_fill: float | None = None
        position = (
            self.db.query(PaperPosition)
            .filter(
                PaperPosition.session_id == session.id,
                PaperPosition.symbol == symbol,
            )
            .first()
        )
        if (
            position is not None
            and position.avg_cost is not None
            and position.avg_cost > 0
        ):
            cost_basis_at_fill = float(position.avg_cost)

        trade_extra: dict[str, Any] = {
            "config_generation": get_session_generation(session),
        }
        if cost_basis_at_fill is not None:
            trade_extra["cost_basis_at_fill"] = cost_basis_at_fill

        is_retry = retry_attempt > 0 and parent_trade is not None
        if (
            retry_attempt > 0
            and parent_trade is not None
            and parent_trade.idempotency_key
        ):
            idempotency_key = make_retry_idempotency_key(
                parent_trade.idempotency_key, retry_attempt
            )
        else:
            slot_label = slot_label or trigger_code
            idempotency_key = (
                f"{make_trade_idempotency_prefix(session.id, trade_date, symbol)}_sell"
            )
            if slot_label:
                idempotency_key += f"_{slot_label}"
        existing_trade = (
            self.db.query(PaperTrade)
            .filter(PaperTrade.idempotency_key == idempotency_key)
            .first()
        )
        if existing_trade is not None:
            return existing_trade
        # retry 模式不走 same-day blocking 检查：被接管的父 trade 已在
        # _should_block_same_day_sell_retry 中通过 retry_terminated_by_child_trade_id
        # 跳过；retry child 自己代表唯一的"在途"卖单。
        if not is_retry:
            blocking_trade = self._service.reconciler.find_same_day_blocking_sell_trade(
                session.id, symbol, trade_date
            )
            if blocking_trade is not None:
                logger.warning(
                    "sell order blocked by same-day uncertain/rejected trade: session=%s symbol=%s blocking_trade_id=%s blocking_status=%s",
                    session.id,
                    symbol,
                    blocking_trade.id,
                    blocking_trade.order_status,
                )
                return blocking_trade

        retry_extra_patch = self._build_retry_extra_patch(
            parent_trade, retry_attempt, _utc_now()
        )
        if retry_extra_patch:
            trade_extra.update(retry_extra_patch)

        normalized_price = _normalize_order_price(price)
        effective_price = normalized_price if normalized_price is not None else price

        # 涨跌停预校验
        valid, reason = _validate_price_limit(symbol, effective_price, prev_close)
        if not valid:
            logger.warning(
                "sell order price_rejected: symbol=%s price=%s reason=%s",
                symbol,
                _format_order_price_text(effective_price),
                reason,
            )
            rejection_category, recommended_action = classify_trade_submission_result(
                None,
                price_rejected=True,
            )
            trade = PaperTrade(
                session_id=session.id,
                symbol=symbol,
                direction="sell",
                idempotency_key=idempotency_key,
                quantity=quantity,
                submitted_price=effective_price,
                trigger_strategy_code=trigger_code,
                submitted_at=_utc_now(),
                order_status="price_rejected",
                extra={
                    **trade_extra,
                    "execution_fees": normalize_execution_fees(
                        {}, filled_quantity=0, source="price_rejected"
                    ),
                    "rejection_reason": reason,
                    "prev_close": prev_close,
                    "rejection_category": rejection_category,
                    "recommended_action": recommended_action,
                },
            )
            self.db.add(trade)
            self.db.commit()
            return trade

        resp = self._service.bridge.place_order(
            idempotency_key=idempotency_key,
            symbol=symbol,
            side="SELL",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=effective_price,
        )

        bridge_raw_extra = self._extract_bridge_raw_extra(resp)
        rejection_category, recommended_action = classify_trade_submission_result(
            resp,
            price_rejected=False,
        )
        trade_extra = {
            **trade_extra,
            **bridge_raw_extra,
            **self._build_execution_fee_extra(
                resp, filled_quantity=resp.get("filled_quantity")
            ),
        }
        trade_extra["rejection_category"] = rejection_category
        trade_extra["recommended_action"] = recommended_action

        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction="sell",
            idempotency_key=idempotency_key,
            quantity=quantity,
            submitted_price=effective_price,
            trigger_strategy_code=trigger_code,
            submitted_at=_utc_now(),
            extra=trade_extra,
        )

        submission = resp.get("submission_status")
        if submission == "accepted":
            trade.order_status = str(resp.get("order_status") or "submitted")
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.filled_quantity = int(resp.get("filled_quantity", 0))
            if resp.get("avg_fill_price"):
                trade.filled_price = float(resp["avg_fill_price"])
        elif submission == "broker_rejected":
            trade.order_status = "rejected"
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **trade_extra,
                "submission_status": "broker_rejected",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
                "rejection_reason": (
                    resp.get("error")
                    or resp.get("ord_rej_reason_detail")
                    or resp.get("ord_rej_reason")
                ),
            }
        elif submission == "unknown":
            trade.order_status = ORDER_STATUS_SUBMISSION_UNKNOWN
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.extra = {
                **trade_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": "unknown",
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            }
        else:
            trade.order_status = "bridge_error"
            trade.extra = {
                **trade_extra,
                "client_order_id": idempotency_key,
                "submission_error": resp.get("error"),
                "submission_status": resp.get("submission_status", "rejected"),
                "rejection_category": rejection_category,
                "recommended_action": recommended_action,
            }

        # 立即成交时也必须先 flush 取得 trade.id，才能按与归因一致的 FIFO
        # 配对读取买单费用；pending 订单仍由后续 reconciler 补齐。
        self.db.add(trade)
        self.db.flush()
        self._service.reconciler.apply_trade_pnl_if_possible(trade)

        notice = OrderNotice.from_trade(trade)
        self.db.commit()
        # 任务 #6 - A：成交 trade 落库后写策略归因明细 + PnL 分摊。
        self._service.attribution.upsert_trade_attribution(trade.id)
        notify_order_placed(notice)
        return trade
