"""security_instruments 股本字段低频补空服务。"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

from app.db.engine import SessionLocal
from app.services.data.provider_base import ProviderStatus
from app.services.data.xueqiu_provider import XueqiuProvider

logger = logging.getLogger("security.shares_backfill")


class SecurityShareBackfillService:
    """通过低频数据源补齐 security_instruments 缺失股本字段。"""

    def __init__(self, *, xueqiu_provider: XueqiuProvider | None = None) -> None:
        self._xueqiu = xueqiu_provider or XueqiuProvider()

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
                        "errors": int(provider_summary.get("errors") or 0),
                        "error_samples": list(
                            provider_summary.get("error_samples") or []
                        ),
                    }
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
