"""StockDB MCP 镜像表读写与新鲜度判定（stockdb-mcp-integration-plan-20260730 §4）。

镜像消费模式的边界层：
- 写入侧只被盘后批任务（``stockdb_mcp_mirror_service``）调用；
- 读取侧供因子/策略消费，按 ``data_asof_date`` 做新鲜度降级，
  超阈值一律 MISSING_DATA，不用陈旧值冒充新值。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.stockdb_mcp_mirror")
_CST = ZoneInfo("Asia/Shanghai")

MIRROR_SOURCE = "stockdb_mcp"


def today_cst() -> date:
    return datetime.now(_CST).date()


def to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    digits = raw.replace("-", "").replace("/", "")[:8]
    if len(digits) != 8 or not digits.isdigit():
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
    except ValueError:
        return None


def to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rollback_if_owned(session: Session, owns_session: bool) -> None:
    """只回滚自己开的 session：调用方传入的 session 可能有未提交的工作。"""
    if owns_session:
        session.rollback()


def _weekday_lag(data_date: date, ref_date: date) -> int:
    """无日历时的保守近似：统计 (data_date, ref_date] 区间工作日数。"""
    lag = 0
    cursor = data_date + timedelta(days=1)
    while cursor <= ref_date:
        if cursor.weekday() < 5:
            lag += 1
        cursor += timedelta(days=1)
    return lag


def trade_day_lag(
    data_date: date, ref_date: date | None = None, db: Session | None = None
) -> int:
    """data_date 距参考日的交易日 lag；优先用 daily_bars 实际交易日，否则按工作日近似。

    关键：``daily_bars`` 在该区间**无覆盖**时 COUNT 返回 0，与"零 lag"不可区分。
    此时必须回退工作日近似，否则半年前的镜像会被判为新鲜（新鲜度护栏静默失效）。
    """
    ref = ref_date or today_cst()
    if data_date >= ref:
        return 0
    owns_session = db is None
    session = db or SessionLocal()
    try:
        row = (
            session.execute(
                text(
                    """
                SELECT COUNT(DISTINCT trade_date) AS n
                FROM daily_bars
                WHERE trade_date > :data_date AND trade_date <= :ref_date
                """
                ),
                {"data_date": data_date, "ref_date": ref},
            )
            .mappings()
            .first()
        )
        counted = int(row["n"]) if row is not None and row.get("n") is not None else 0
        if counted > 0:
            return counted
    except Exception:
        logger.debug("daily_bars 交易日 lag 计算失败，回退工作日近似", exc_info=True)
    finally:
        if owns_session:
            session.close()
    return _weekday_lag(data_date, ref)


# ---------------------------------------------------------------------------
# 资金流镜像
# ---------------------------------------------------------------------------

# MCP get_money_flow 字段（qh 2026-07-30 实测 11 字段口径）；镜像列同名。
# 单位：net_amount_* 为**万元**（聚宽口径），net_pct_* 为百分数。
_MONEY_FLOW_COLUMNS = (
    "net_amount_main",
    "net_pct_main",
    "net_amount_xl",
    "net_pct_xl",
    "net_amount_l",
    "net_pct_l",
    "net_amount_m",
    "net_pct_m",
    "net_amount_s",
    "net_pct_s",
    "change_pct",
)


def normalize_money_flow_row(row: dict[str, Any], symbol: str) -> dict[str, Any] | None:
    trade_date = to_date(row.get("date") or row.get("trade_date") or row.get("day"))
    if trade_date is None:
        return None
    record: dict[str, Any] = {
        "symbol": str(row.get("sec_code") or row.get("code") or symbol)
        .strip()
        .split(".")[0][-6:],
        "trade_date": trade_date,
        "data_asof_date": trade_date,
        "source": MIRROR_SOURCE,
    }
    for column in _MONEY_FLOW_COLUMNS:
        record[column] = to_float(row.get(column))
    return record


def upsert_money_flow_rows(
    rows: Iterable[dict[str, Any]], db: Session | None = None
) -> int:
    """写入资金流镜像（同 symbol+trade_date 覆盖为最新拉取值）。"""
    records = [r for r in rows if r]
    if not records:
        return 0
    owns_session = db is None
    session = db or SessionLocal()
    written = 0
    try:
        for record in records:
            session.execute(
                text(
                    "DELETE FROM money_flow_daily WHERE symbol = :symbol "
                    "AND trade_date = :trade_date"
                ),
                {"symbol": record["symbol"], "trade_date": record["trade_date"]},
            )
            session.execute(
                text(
                    """
                    INSERT INTO money_flow_daily (
                        symbol, trade_date,
                        net_amount_main, net_pct_main,
                        net_amount_xl, net_pct_xl,
                        net_amount_l, net_pct_l,
                        net_amount_m, net_pct_m,
                        net_amount_s, net_pct_s,
                        change_pct, data_asof_date, source, fetched_at
                    ) VALUES (
                        :symbol, :trade_date,
                        :net_amount_main, :net_pct_main,
                        :net_amount_xl, :net_pct_xl,
                        :net_amount_l, :net_pct_l,
                        :net_amount_m, :net_pct_m,
                        :net_amount_s, :net_pct_s,
                        :change_pct, :data_asof_date, :source, CURRENT_TIMESTAMP
                    )
                    """
                ),
                record,
            )
            written += 1
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("资金流镜像写入失败", exc_info=True)
        raise
    finally:
        if owns_session:
            session.close()
    return written


def load_money_flow_latest(
    symbol: str,
    *,
    ref_date: date | None = None,
    max_lag_days: int | None = None,
    db: Session | None = None,
) -> ProviderResult:
    """读取单票最新资金流镜像；lag 超阈值按 MISSING_DATA 降级。

    返回契约与 ``compute_money_flow_main`` 消费口径一致：
    ``{"symbol", "source", "latest": {"main_net_inflow", "ts", ...}}``。
    """
    normalized = str(symbol).strip().split(".")[0][-6:]
    threshold = (
        max_lag_days
        if max_lag_days is not None
        else settings.stockdb_mcp_money_flow_max_lag_days
    )
    owns_session = db is None
    session = db or SessionLocal()
    try:
        # ref_date 同时作为查询上界：历史补跑/回测时禁止读到评估日之后的行（未来数据穿越）
        ref_clause = "AND trade_date <= :ref" if ref_date is not None else ""
        params: dict[str, Any] = {"symbol": normalized}
        if ref_date is not None:
            params["ref"] = ref_date
        row = (
            session.execute(
                text(
                    f"""
                SELECT symbol, trade_date, net_amount_main, net_pct_main,
                       data_asof_date, source
                FROM money_flow_daily
                WHERE symbol = :symbol
                  {ref_clause}
                ORDER BY trade_date DESC
                LIMIT 1
                """
                ),
                params,
            )
            .mappings()
            .first()
        )
    except Exception as exc:
        _rollback_if_owned(session, owns_session)
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={"provider": "stockdb_mcp_mirror", "symbol": normalized},
            error_message=f"资金流镜像读取失败: {exc}",
        )
    else:
        if row is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={"provider": "stockdb_mcp_mirror", "symbol": normalized},
                degrade_reason="资金流镜像无该标的记录",
            )
        asof = to_date(row.get("data_asof_date")) or to_date(row.get("trade_date"))
        lag = trade_day_lag(asof, ref_date, db=session) if asof else None
        if lag is None or lag > threshold:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    "provider": "stockdb_mcp_mirror",
                    "symbol": normalized,
                    "data_asof_date": asof.isoformat() if asof else None,
                    "lag_days": lag,
                    "max_lag_days": threshold,
                    "degrade_stage": "mirror_lag_too_large",
                },
                degrade_reason=(f"资金流镜像陈旧：lag={lag} > {threshold} 交易日"),
            )
        main_net = to_float(row.get("net_amount_main"))
        if main_net is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={"provider": "stockdb_mcp_mirror", "symbol": normalized},
                degrade_reason="资金流镜像 net_amount_main 缺失",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "symbol": normalized,
                "source": str(row.get("source") or MIRROR_SOURCE),
                # 单位契约：net_amount_* 为万元（聚宽口径），与东财"元"口径差 1e4 倍；
                # 消费方调参（如 money_flow_confirm_min）必须按此口径设定
                "unit": "万元",
                "latest": {
                    "main_net_inflow": main_net,
                    "main_net_pct": to_float(row.get("net_pct_main")),
                    "unit": "万元",
                    "ts": asof.isoformat() if asof else None,
                },
            },
            query_info={
                "provider": "stockdb_mcp_mirror",
                "symbol": normalized,
                "unit": "万元",
                "data_asof_date": asof.isoformat() if asof else None,
                "lag_days": lag,
            },
        )
    finally:
        if owns_session:
            session.close()


# ---------------------------------------------------------------------------
# listed_date 补空（GM 仍为主源，镜像只补空不覆盖）
# ---------------------------------------------------------------------------


def fill_missing_listed_dates(
    listed_dates: dict[str, str], db: Session | None = None
) -> int:
    """仅填充 security_instruments.listed_date 为 NULL 的行。"""
    if not listed_dates:
        return 0
    owns_session = db is None
    session = db or SessionLocal()
    updated = 0
    try:
        for symbol, listed_date in listed_dates.items():
            if not symbol or not listed_date:
                continue
            result = session.execute(
                text(
                    """
                    UPDATE security_instruments
                    SET listed_date = :listed_date,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE symbol = :symbol
                      AND listed_date IS NULL
                    """
                ),
                {"symbol": symbol, "listed_date": listed_date},
            )
            updated += int(result.rowcount or 0)
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("listed_date 补空失败", exc_info=True)
        raise
    finally:
        if owns_session:
            session.close()
    return updated


def count_missing_listed_dates(db: Session | None = None) -> int:
    owns_session = db is None
    session = db or SessionLocal()
    try:
        row = (
            session.execute(
                text(
                    "SELECT COUNT(*) AS n FROM security_instruments WHERE listed_date IS NULL"
                )
            )
            .mappings()
            .first()
        )
        return int(row["n"]) if row and row.get("n") is not None else 0
    except Exception:
        _rollback_if_owned(session, owns_session)
        return 0
    finally:
        if owns_session:
            session.close()


def load_missing_listed_date_symbols(
    limit: int = 50, db: Session | None = None
) -> list[str]:
    """仍缺 listed_date 的标的（供单票兜底，限量以避免逐票扫描）。"""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        rows = session.execute(
            text(
                """
                SELECT symbol FROM security_instruments
                WHERE listed_date IS NULL
                ORDER BY symbol
                LIMIT :limit
                """
            ),
            {"limit": int(limit)},
        ).mappings()
        return [str(row["symbol"]) for row in rows if row.get("symbol")]
    except Exception:
        _rollback_if_owned(session, owns_session)
        return []
    finally:
        if owns_session:
            session.close()


def load_mirrored_money_flow_symbols(
    trade_date: date, db: Session | None = None
) -> set[str]:
    """已镜像该交易日资金流的标的；宽窗重试时用于增量补拉，避免全量重刷预算。"""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        rows = session.execute(
            text("SELECT DISTINCT symbol FROM money_flow_daily WHERE trade_date = :d"),
            {"d": trade_date},
        ).mappings()
        return {str(row["symbol"]) for row in rows}
    except Exception:
        _rollback_if_owned(session, owns_session)
        return set()
    finally:
        if owns_session:
            session.close()


# ---------------------------------------------------------------------------
# 龙虎榜镜像（影子比对期与 AkShare 并行）
# ---------------------------------------------------------------------------


def normalize_billboard_row(row: dict[str, Any]) -> dict[str, Any] | None:
    trade_date = to_date(row.get("day") or row.get("date") or row.get("trade_date"))
    symbol_raw = row.get("code") or row.get("symbol") or row.get("sec_code")
    if trade_date is None or not symbol_raw:
        return None
    return {
        "symbol": str(symbol_raw).strip().split(".")[0][-6:],
        "trade_date": trade_date,
        "abnormal_code": str(row.get("abnormal_code") or "")[:32],
        "abnormal_name": (
            str(row.get("abnormal_name"))[:128] if row.get("abnormal_name") else None
        ),
        "sales_depart_name": str(row.get("sales_depart_name") or "")[:256],
        "direction": str(row.get("direction") or "ALL")[:8],
        "rank": int(row["rank"])
        if str(row.get("rank") or "").strip().isdigit()
        else None,
        "buy_value": to_float(row.get("buy_value")),
        "buy_rate": to_float(row.get("buy_rate")),
        "sell_value": to_float(row.get("sell_value")),
        "sell_rate": to_float(row.get("sell_rate")),
        "net_value": to_float(row.get("net_value")),
        "amount": to_float(row.get("amount") or row.get("total_value")),
        "data_asof_date": trade_date,
        "source": MIRROR_SOURCE,
    }


def replace_billboard_rows(
    trade_date: date, rows: Iterable[dict[str, Any]], db: Session | None = None
) -> int:
    """按交易日整体替换龙虎榜镜像（幂等重跑）。"""
    records = [r for r in rows if r]
    owns_session = db is None
    session = db or SessionLocal()
    written = 0
    try:
        session.execute(
            text("DELETE FROM billboard_daily WHERE trade_date = :trade_date"),
            {"trade_date": trade_date},
        )
        seen: set[tuple[Any, ...]] = set()
        for record in records:
            key = (
                record["symbol"],
                record["trade_date"],
                record["abnormal_code"],
                record["sales_depart_name"],
                record["direction"],
            )
            if key in seen:
                continue
            seen.add(key)
            session.execute(
                text(
                    """
                    INSERT INTO billboard_daily (
                        symbol, trade_date, abnormal_code, abnormal_name,
                        sales_depart_name, direction, rank,
                        buy_value, buy_rate, sell_value, sell_rate,
                        net_value, amount, data_asof_date, source, fetched_at
                    ) VALUES (
                        :symbol, :trade_date, :abnormal_code, :abnormal_name,
                        :sales_depart_name, :direction, :rank,
                        :buy_value, :buy_rate, :sell_value, :sell_rate,
                        :net_value, :amount, :data_asof_date, :source,
                        CURRENT_TIMESTAMP
                    )
                    """
                ),
                record,
            )
            written += 1
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("龙虎榜镜像写入失败", exc_info=True)
        raise
    finally:
        if owns_session:
            session.close()
    return written


# ---------------------------------------------------------------------------
# 指数权重 / 成分调仓事件（唯一源=主源）
# ---------------------------------------------------------------------------


def replace_index_weights(
    index_code: str,
    trade_date: date,
    rows: Iterable[dict[str, Any]],
    db: Session | None = None,
) -> int:
    records: list[dict[str, Any]] = []
    for row in rows:
        code = row.get("code") or row.get("symbol")
        if not code:
            continue
        records.append(
            {
                "index_code": index_code,
                "trade_date": trade_date,
                "symbol": str(code).strip().split(".")[0][-6:],
                "weight": to_float(row.get("weight")),
                "display_name": (
                    str(row.get("display_name"))[:64]
                    if row.get("display_name")
                    else None
                ),
                "data_asof_date": trade_date,
                "source": MIRROR_SOURCE,
            }
        )
    owns_session = db is None
    session = db or SessionLocal()
    written = 0
    try:
        session.execute(
            text(
                "DELETE FROM index_weight_snapshots WHERE index_code = :index_code "
                "AND trade_date = :trade_date"
            ),
            {"index_code": index_code, "trade_date": trade_date},
        )
        seen: set[str] = set()
        for record in records:
            if record["symbol"] in seen:
                continue
            seen.add(record["symbol"])
            session.execute(
                text(
                    """
                    INSERT INTO index_weight_snapshots (
                        index_code, trade_date, symbol, weight, display_name,
                        data_asof_date, source, fetched_at
                    ) VALUES (
                        :index_code, :trade_date, :symbol, :weight, :display_name,
                        :data_asof_date, :source, CURRENT_TIMESTAMP
                    )
                    """
                ),
                record,
            )
            written += 1
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("指数权重镜像写入失败", exc_info=True)
        raise
    finally:
        if owns_session:
            session.close()
    return written


def diff_index_constituents(
    prev_symbols: Iterable[str], current_symbols: Iterable[str]
) -> list[tuple[str, str]]:
    """成分 diff → [(symbol, action)]，action ∈ add/remove。"""
    prev = {str(s).strip().split(".")[0][-6:] for s in prev_symbols if s}
    current = {str(s).strip().split(".")[0][-6:] for s in current_symbols if s}
    events = [(symbol, "add") for symbol in sorted(current - prev)]
    events.extend((symbol, "remove") for symbol in sorted(prev - current))
    return events


def replace_index_constituent_events(
    index_code: str,
    prev_date: date,
    effective_date: date,
    events: Iterable[tuple[str, str]],
    db: Session | None = None,
) -> int:
    owns_session = db is None
    session = db or SessionLocal()
    written = 0
    try:
        session.execute(
            text(
                "DELETE FROM index_constituent_events WHERE index_code = :index_code "
                "AND effective_date = :effective_date"
            ),
            {"index_code": index_code, "effective_date": effective_date},
        )
        for symbol, action in events:
            session.execute(
                text(
                    """
                    INSERT INTO index_constituent_events (
                        index_code, prev_date, effective_date, symbol, action,
                        data_asof_date, source, fetched_at
                    ) VALUES (
                        :index_code, :prev_date, :effective_date, :symbol, :action,
                        :data_asof_date, :source, CURRENT_TIMESTAMP
                    )
                    """
                ),
                {
                    "index_code": index_code,
                    "prev_date": prev_date,
                    "effective_date": effective_date,
                    "symbol": symbol,
                    "action": action,
                    "data_asof_date": effective_date,
                    "source": MIRROR_SOURCE,
                },
            )
            written += 1
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("指数调仓事件写入失败", exc_info=True)
        raise
    finally:
        if owns_session:
            session.close()
    return written


def load_index_constituent_events(
    *,
    trade_date: date,
    symbols: Iterable[str] | None = None,
    lookback_days: int = 10,
    lookforward_days: int = 0,
    db: Session | None = None,
) -> list[dict[str, Any]]:
    """读取指数调仓镜像事件，供 index_rebalance 事件链路消费。

    窗口：``effective_date ∈ [trade_date - lookback_days, trade_date + lookforward_days]``。
    默认 lookback=10（对齐 holding_period 5-10d）、lookforward=0（禁止读取评估日之后
    的未来事件，避免历史重跑穿越）。返回行字段：index_code / prev_date /
    effective_date / symbol / action / source。
    """
    symbol_set = {
        str(s).strip().split(".")[0][-6:].zfill(6)
        for s in (symbols or [])
        if s and str(s).strip()
    }
    start = trade_date - timedelta(days=max(0, int(lookback_days)))
    end = trade_date + timedelta(days=max(0, int(lookforward_days)))
    owns_session = db is None
    session = db or SessionLocal()
    try:
        params: dict[str, Any] = {"start": start, "end": end}
        symbol_clause = ""
        if symbol_set:
            # 命名绑定展开：避免空 IN 与驱动差异
            placeholders = []
            for i, sym in enumerate(sorted(symbol_set)):
                key = f"sym_{i}"
                placeholders.append(f":{key}")
                params[key] = sym
            symbol_clause = f"AND symbol IN ({', '.join(placeholders)})"
        rows = (
            session.execute(
                text(
                    f"""
                SELECT index_code, prev_date, effective_date, symbol, action, source
                FROM index_constituent_events
                WHERE effective_date BETWEEN :start AND :end
                  {symbol_clause}
                ORDER BY effective_date DESC, index_code, symbol, action
                """
                ),
                params,
            )
            .mappings()
            .all()
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().split(".")[0][-6:].zfill(6)
            action = str(row.get("action") or "").strip().lower()
            if not symbol or action not in {"add", "remove"}:
                continue
            eff = to_date(row.get("effective_date"))
            prev = to_date(row.get("prev_date"))
            out.append(
                {
                    "index_code": str(row.get("index_code") or "").strip(),
                    "prev_date": prev.isoformat() if prev else None,
                    "effective_date": eff.isoformat() if eff else None,
                    "symbol": symbol,
                    "action": action,
                    "source": str(row.get("source") or MIRROR_SOURCE),
                }
            )
        return out
    except Exception:
        _rollback_if_owned(session, owns_session)
        logger.warning(
            "指数调仓事件读取失败 | trade_date=%s lookback=%s lookforward=%s",
            trade_date.isoformat(),
            lookback_days,
            lookforward_days,
            exc_info=True,
        )
        return []
    finally:
        if owns_session:
            session.close()


# ---------------------------------------------------------------------------
# 估值补源（daily_basic_snapshots；与雪球 screener 并列主源）
# ---------------------------------------------------------------------------


def upsert_valuation_rows(
    trade_date: date, rows: Iterable[dict[str, Any]], db: Session | None = None
) -> dict[str, int]:
    """估值补源：**只补空、只更新已存在行**（source 保持原值）。

    刻意不 INSERT 新行：``akshare_security_master_provider.get_daily_basic_batch``
    命中 ``daily_basic_snapshots`` 任意非 legacy 行即跳过雪球 Screener，
    插新行会让 MCP 未覆盖的字段永久留空（抢占雪球链路）。
    """
    owns_session = db is None
    session = db or SessionLocal()
    updated = 0
    skipped = 0
    # source 保持原值（其余字段仍归属原来源），因此按字段计数 MCP 实际补空量，
    # 否则影子比对无法从 by_source 里识别任何 MCP 贡献
    filled_fields = {
        "pe_ttm": 0,
        "pb": 0,
        "ps_ttm": 0,
        "total_shares": 0,
        "float_shares": 0,
    }
    # ps_ttm 被 MCP 补写的标的：影子抽样必须排除，否则变成 MCP 与自身比对
    ps_ttm_filled_symbols: list[str] = []
    try:
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().split(".")[0][-6:]
            if not symbol:
                continue
            payload = {
                "symbol": symbol,
                "trade_date": trade_date,
                "pe_ttm": to_float(row.get("pe_ratio")),
                "pb": to_float(row.get("pb_ratio")),
                "ps_ttm": to_float(row.get("ps_ratio")),
                # 聚宽 valuation 的 capitalization / circulating_cap 单位为**万股**，
                # 而本列契约（含雪球 Screener 来源）为**股**，必须换算。
                "total_shares": _wan_to_unit(row.get("capitalization")),
                "float_shares": _wan_to_unit(row.get("circulating_cap")),
            }
            existing = (
                session.execute(
                    text(
                        """
                    SELECT pe_ttm, pb, ps_ttm, total_shares, float_shares
                    FROM daily_basic_snapshots
                    WHERE symbol = :symbol AND trade_date = :trade_date
                    """
                    ),
                    {"symbol": symbol, "trade_date": trade_date},
                )
                .mappings()
                .first()
            )
            if existing is None:
                skipped += 1
                continue
            # 只有实际会从 NULL 补入的字段才值得 UPDATE / 计数：
            # 宽窗重试后一轮字段全非空，若按 SQL 匹配行数计 updated，
            # 跨轮合并会把 800 个基础行虚增成数万次"更新"
            fills = [
                field
                for field in filled_fields
                if existing.get(field) is None and payload.get(field) is not None
            ]
            if not fills:
                continue
            session.execute(
                text(
                    """
                    UPDATE daily_basic_snapshots
                    SET pe_ttm = COALESCE(pe_ttm, :pe_ttm),
                        pb = COALESCE(pb, :pb),
                        ps_ttm = COALESCE(ps_ttm, :ps_ttm),
                        total_shares = COALESCE(total_shares, :total_shares),
                        float_shares = COALESCE(float_shares, :float_shares)
                    WHERE symbol = :symbol AND trade_date = :trade_date
                    """
                ),
                payload,
            )
            updated += 1
            for field in fills:
                filled_fields[field] += 1
                if field == "ps_ttm":
                    ps_ttm_filled_symbols.append(symbol)
        session.commit()
    except Exception:
        session.rollback()
        logger.warning("估值补源写入失败", exc_info=True)
        raise
    finally:
        if owns_session:
            session.close()
    return {
        "updated": updated,
        "skipped_no_base_row": skipped,
        "filled_fields": filled_fields,
        "ps_ttm_filled_symbols": ps_ttm_filled_symbols,
    }


def _wan_to_unit(value: Any) -> float | None:
    """万股 → 股。"""
    parsed = to_float(value)
    return None if parsed is None else parsed * 10_000.0
