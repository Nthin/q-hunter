"""security_instruments 股本字段低频补空服务。"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services.data.provider_base import ProviderStatus
from app.services.data.xueqiu_provider import XueqiuProvider

logger = logging.getLogger("security.shares_backfill")
_CST = ZoneInfo("Asia/Shanghai")

_stockdb_provider_instance = None


def _get_stockdb_provider():
    """延迟初始化 StockDBProvider，避免默认未启用时产生额外依赖。"""
    global _stockdb_provider_instance
    if _stockdb_provider_instance is None:
        from app.services.data.stockdb_provider import StockDBProvider

        _stockdb_provider_instance = StockDBProvider()
    return _stockdb_provider_instance


class SecurityShareBackfillService:
    """通过低频数据源补齐 security_instruments 缺失股本字段。"""

    def __init__(self, *, xueqiu_provider: XueqiuProvider | None = None) -> None:
        self._xueqiu = xueqiu_provider or XueqiuProvider()

    def _backfill_missing_from_stockdb(self, summary: dict[str, Any]) -> None:
        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT symbol
                    FROM security_instruments
                    WHERE total_shares IS NULL
                       OR float_shares IS NULL
                    ORDER BY updated_at ASC
                    LIMIT 200
                    """
                )
            ).mappings()
            symbols = [str(row.get("symbol") or "").strip() for row in rows]
        except Exception as exc:
            db.rollback()
            summary["errors"] = int(summary.get("errors") or 0) + 1
            summary["error_samples"].append(f"stockdb_query_missing_failed: {exc}")
            return
        finally:
            db.close()

        symbols = [symbol for symbol in symbols if symbol]
        summary["stockdb_candidates"] = len(symbols)
        if not symbols:
            summary["stockdb_hits"] = 0
            return

        try:
            provider = _get_stockdb_provider()
            records = provider.batch_get_share_info(
                symbols,
                datetime.now(_CST).date().isoformat(),
            )
            metrics = getattr(provider, "last_batch_metrics", None)
            if isinstance(metrics, dict):
                summary["stockdb_requested"] = metrics.get("requested")
                summary["stockdb_hit"] = metrics.get("hit")
                summary["stockdb_missing"] = metrics.get("missing")
                summary["stockdb_error"] = metrics.get("error")
                summary["stockdb_seconds"] = metrics.get("seconds")
                summary["stockdb_mode"] = metrics.get("mode")
        except Exception as exc:
            summary["errors"] = int(summary.get("errors") or 0) + 1
            summary["error_samples"].append(f"stockdb_fetch_failed: {exc}")
            summary["stockdb_hits"] = 0
            return

        summary["stockdb_hits"] = len(records)
        if not records:
            return

        db = SessionLocal()
        try:
            for record in records.values():
                total_result = db.execute(
                    text(
                        """
                        UPDATE security_instruments
                        SET total_shares = :total_shares,
                            source = COALESCE(source, :source),
                            cached_at = NOW(),
                            updated_at = NOW()
                        WHERE symbol = :symbol
                          AND total_shares IS NULL
                        """
                    ),
                    record,
                )
                float_result = db.execute(
                    text(
                        """
                        UPDATE security_instruments
                        SET float_shares = :float_shares,
                            source = COALESCE(source, :source),
                            cached_at = NOW(),
                            updated_at = NOW()
                        WHERE symbol = :symbol
                          AND float_shares IS NULL
                        """
                    ),
                    record,
                )
                summary["updated_total_shares"] += int(total_result.rowcount or 0)
                summary["updated_float_shares"] += int(float_result.rowcount or 0)
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("StockDB 股本补空落库失败", exc_info=True)
            summary["errors"] = int(summary.get("errors") or 0) + 1
            summary["error_samples"].append(str(exc))
        finally:
            db.close()

    def backfill_missing_from_xueqiu_screener(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "pages": 0,
            "fetched_rows": 0,
            "valid_records": 0,
            "skipped": 0,
            "updated_total_shares": 0,
            "updated_float_shares": 0,
            "errors": 0,
            "error_samples": [],
        }

        if settings.stockdb_enabled and settings.stockdb_share_info_enabled:
            self._backfill_missing_from_stockdb(summary)

        result = self._xueqiu.get_screener_share_records()
        if isinstance(result.data, dict):
            provider_summary = result.data.get("summary")
            if isinstance(provider_summary, dict):
                summary.update(
                    {
                        "pages": int(provider_summary.get("pages") or 0),
                        "fetched_rows": int(provider_summary.get("fetched_rows") or 0),
                        "valid_records": int(
                            provider_summary.get("valid_records") or 0
                        ),
                        "skipped": int(provider_summary.get("skipped") or 0),
                    }
                )
                summary["errors"] = int(summary.get("errors") or 0) + int(
                    provider_summary.get("errors") or 0
                )
                summary["error_samples"].extend(
                    list(provider_summary.get("error_samples") or [])
                )

        if result.status != ProviderStatus.OK or not isinstance(result.data, dict):
            message = result.error_message or result.degrade_reason or "unknown_error"
            summary["errors"] = int(summary.get("errors") or 0) + 1
            summary["error_samples"].append(message)
            summary["error_samples"] = summary["error_samples"][:10]
            return summary

        records = result.data.get("records")
        if not isinstance(records, list) or not records:
            return summary

        db = SessionLocal()
        try:
            for record in records:
                if not isinstance(record, dict):
                    continue
                total_result = db.execute(
                    text(
                        """
                        UPDATE security_instruments
                        SET total_shares = :total_shares,
                            source = COALESCE(source, :source),
                            cached_at = NOW(),
                            updated_at = NOW()
                        WHERE symbol = :symbol
                          AND total_shares IS NULL
                        """
                    ),
                    record,
                )
                float_result = db.execute(
                    text(
                        """
                        UPDATE security_instruments
                        SET float_shares = :float_shares,
                            source = COALESCE(source, :source),
                            cached_at = NOW(),
                            updated_at = NOW()
                        WHERE symbol = :symbol
                          AND float_shares IS NULL
                        """
                    ),
                    record,
                )
                summary["updated_total_shares"] += int(total_result.rowcount or 0)
                summary["updated_float_shares"] += int(float_result.rowcount or 0)
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("雪球 screener 股本补空落库失败", exc_info=True)
            summary["errors"] = int(summary.get("errors") or 0) + 1
            summary["error_samples"].append(str(exc))
        finally:
            db.close()

        if len(summary["error_samples"]) > 10:
            summary["error_samples"] = summary["error_samples"][:10]
            summary["errors_truncated"] = True
        return summary
