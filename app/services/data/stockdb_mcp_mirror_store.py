"""StockDB MCP 镜像表读写与新鲜度判定（stockdb-mcp-integration-plan-20260730 §4）。

镜像消费模式的边界层：
- 写入侧只被盘后批任务（``stockdb_mcp_mirror_service``）调用；
- 读取侧供因子/策略消费，按 ``data_asof_date`` 做新鲜度降级，
  超阈值一律 MISSING_DATA，不用陈旧值冒充新值。
"""

from __future__ import annotations

import json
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


def normalize_money_flow_row(
    row: dict[str, Any], symbol: str, source: str = MIRROR_SOURCE
) -> dict[str, Any] | None:
    trade_date = to_date(row.get("date") or row.get("trade_date") or row.get("day"))
    if trade_date is None:
        return None
    record: dict[str, Any] = {
        "symbol": str(row.get("sec_code") or row.get("code") or symbol)
        .strip()
        .split(".")[0][-6:]
        .zfill(6),
        "trade_date": trade_date,
        "data_asof_date": trade_date,
        "source": str(source or MIRROR_SOURCE),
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
    normalized = str(symbol).strip().split(".")[0][-6:].zfill(6)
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


def load_money_flow_batch(
    *,
    trade_date_upper: date,
    symbols: Iterable[str] | None = None,
    max_lag_days: int | None = None,
    db: Session | None = None,
) -> dict[str, Any]:
    """一次 SQL 批量读取候选池资金流镜像（plan §5.5，消除 N+1）。

    返回契约（日级批次横截面 + 逐 symbol 因子 payload 共用）：

    .. code-block:: text

        {
          "data_asof_date": "2026-07-31",
          "values": {symbol: net_amount_main},
          "by_symbol": {
            symbol: {
              "symbol": symbol,
              "source": "stockdb_mcp",
              "latest": {"ts": "2026-07-31", "main_net_inflow": ...}
            }
          },
          "stats": {"requested", "fresh", "coverage", "sh", "sz", "usable"}
        }

    ``trade_date_upper`` 是查询上界：历史补跑不读评估日之后的未来镜像。
    新鲜度采用**逐票判定**（评审修订 P1-3）：每 symbol 以其最新行 data_asof_date
    计算 lag，lag > 阈值即剔除该票；不得只按全局最新行放行整张 map。
    ``stats.usable`` 为横截面 map 构建门禁（coverage≥90% 且沪深差≤5pct），
    供消费方决定整张 map 是否可用。
    """
    threshold = (
        max_lag_days
        if max_lag_days is not None
        else settings.stockdb_mcp_money_flow_max_lag_days
    )
    symbol_set = {
        str(s).strip().split(".")[0][-6:].zfill(6)
        for s in (symbols or [])
        if s and str(s).strip()
    }
    owns_session = db is None
    session = db or SessionLocal()
    try:
        # SQL 下界：只扫描 lag 窗口内的行，避免随 money_flow_daily 累积退化成
        # 全历史扫描（评审修订 P1-3）。交易日 lag≈threshold 对应约 threshold×7 日历日。
        lower_bound = trade_date_upper - timedelta(days=max(30, threshold * 7 + 10))
        params: dict[str, Any] = {"ub": trade_date_upper, "lb": lower_bound}
        symbol_clause = ""
        if symbol_set:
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
                SELECT symbol, trade_date, net_amount_main, net_pct_main,
                       data_asof_date, source
                FROM money_flow_daily
                WHERE trade_date <= :ub
                  AND trade_date >= :lb
                  {symbol_clause}
                ORDER BY symbol, trade_date DESC
                """
                ),
                params,
            )
            .mappings()
            .all()
        )
    except Exception as exc:
        _rollback_if_owned(session, owns_session)
        logger.warning(
            "资金流镜像批量读取失败 | ub=%s", trade_date_upper, exc_info=True
        )
        if owns_session:
            session.close()
        # 异常路径与成功路径同构（评审修订 P2）：含 stats 键，消费方 .get("usable")
        # 稳定 fail-closed
        return {
            "data_asof_date": None,
            "values": {},
            "by_symbol": {},
            "error": str(exc),
            "stats": {
                "requested": len(symbol_set),
                "fresh": 0,
                "stale_symbols": [],
                "coverage": 0.0 if symbol_set else None,
                "sh": {"requested": 0, "covered": 0, "coverage": None},
                "sz": {"requested": 0, "covered": 0, "coverage": None},
                "sh_sz_gap": None,
                "single_market": False,
                "usable": False,
            },
        }

    try:
        # 逐票 lag 的交易日集合：一次查询（评审修订 P1-G，避免 1800 次 COUNT）
        trade_days: list[date] = []
        try:
            day_rows = (
                session.execute(
                    text(
                        """
                        SELECT DISTINCT trade_date FROM daily_bars
                        WHERE trade_date > :lb AND trade_date <= :ub
                        """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            trade_days = sorted(
                d
                for d in (to_date(r.get("trade_date")) for r in day_rows)
                if d is not None
            )
        except Exception:
            logger.debug(
                "daily_bars 交易日集合读取失败，回退工作日近似 | ub=%s",
                trade_date_upper,
                exc_info=True,
            )

        # 评审修订 P2-②（六轮）：_lag 按 asof 记忆化——脏数据路径（asof < lb）
        # 每票调一次 trade_day_lag 会退化为 N 次 COUNT(DISTINCT trade_date)，与
        # 第三轮 P1-G 消除的 N+1 同类；同 asof 只查一次（脏行 data_asof_date 通常
        # 来自同一旧批次，unique asof 极少）
        _lag_cache: dict[date, int] = {}

        def _lag(asof: date) -> int:
            """与 trade_day_lag 同语义：区间 (asof, ub] 的交易日数，无覆盖回退工作日近似。

            评审修订 P1-①：必须与单票 trade_day_lag 的 "counted > 0 才用" 判定一致——
            daily_bars 自身落后（当日 K 线未入库/补数据滞后）时 trade_days 内可能没有
            任何 d > asof，此时返回 0 会把陈旧票误判为 fresh，必须回退工作日近似。
            评审修订 P2-3：trade_days 查询带 > :lb 下界（防全历史扫描），asof < lb
            时计数会漏掉 (asof, lb] 的交易日造成低估。
            评审修订 P2-5（五轮）：asof < lb 分支复用单票 trade_day_lag（全量 COUNT
            无下界，节假日不再回退工作日近似），只传当前 session 不新开连接；脏数据
            路径按 unique asof 记忆化收敛（P2-②），非每票一条 COUNT。
            """
            cached = _lag_cache.get(asof)
            if cached is not None:
                return cached
            if asof >= trade_date_upper:
                _lag_cache[asof] = 0
                return 0
            if asof < lower_bound:
                lag = trade_day_lag(asof, trade_date_upper, db=session)
                _lag_cache[asof] = lag
                return lag
            if trade_days:
                counted = sum(1 for d in trade_days if d > asof)
                if counted > 0:
                    _lag_cache[asof] = counted
                    return counted
            lag = _weekday_lag(asof, trade_date_upper)
            _lag_cache[asof] = lag
            return lag

        # 每 symbol 取 trade_date <= ub 的最新一行
        latest_by_symbol: dict[str, dict[str, Any]] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().split(".")[0][-6:].zfill(6)
            if not symbol or symbol in latest_by_symbol:
                continue
            latest_by_symbol[symbol] = dict(row)

        values: dict[str, float] = {}
        by_symbol: dict[str, dict[str, Any]] = {}
        stale_symbols: list[str] = []
        for symbol, row in latest_by_symbol.items():
            main_net = to_float(row.get("net_amount_main"))
            if main_net is None:
                stale_symbols.append(symbol)
                continue
            asof = to_date(row.get("data_asof_date")) or to_date(row.get("trade_date"))
            if asof is None:
                stale_symbols.append(symbol)
                continue
            # 逐票新鲜度：该票最新行 lag 超阈值即剔除（评审修订 P1-3）
            if _lag(asof) > threshold:
                stale_symbols.append(symbol)
                continue
            values[symbol] = main_net
            by_symbol[symbol] = {
                "symbol": symbol,
                "source": str(row.get("source") or MIRROR_SOURCE),
                "unit": "万元",
                "latest": {
                    "main_net_inflow": main_net,
                    "main_net_pct": to_float(row.get("net_pct_main")),
                    "unit": "万元",
                    "ts": asof.isoformat(),
                },
            }

        requested = len(symbol_set)
        fresh = len(values)

        def _market(code: str) -> str:
            return (
                "sh"
                if code.startswith("6")
                else "sz"
                if code[:1] in ("0", "3")
                else "na"
            )

        sh_cands = sorted(s for s in symbol_set if _market(s) == "sh")
        sz_cands = sorted(s for s in symbol_set if _market(s) == "sz")
        sh_hit = len([s for s in sh_cands if s in values])
        sz_hit = len([s for s in sz_cands if s in values])
        sh_cov = round(sh_hit / len(sh_cands), 4) if sh_cands else None
        sz_cov = round(sz_hit / len(sz_cands), 4) if sz_cands else None
        coverage = round(fresh / requested, 4) if requested else None
        gap = (
            round(abs(sh_cov - sz_cov), 4)
            if sh_cov is not None and sz_cov is not None
            else None
        )
        # 评审修订 P1-B（裁决①）：单边市场（纯沪/纯深候选）忽略 gap 判定，
        # 与 shadow 侧 n/a 短路同口径——两侧必须同一实现（review 规则第三条）；
        # 单边时 coverage >= 0.9 仍必须保留
        single_market = bool(sh_cands) ^ bool(sz_cands)
        gap_ok = single_market or (gap is not None and gap <= 0.05)
        usable = bool(requested and coverage is not None and coverage >= 0.9 and gap_ok)
        asof_dates = [
            to_date(r.get("data_asof_date")) or to_date(r.get("trade_date"))
            for r in latest_by_symbol.values()
        ]
        asof_dates = [d for d in asof_dates if d is not None]
        # 评审修订 P2-7：SQL 查询失败走 except 显式 close + 返回错误结构；
        # 查询成功后处理逻辑在 try/finally 内，任一路径异常都兜底 close
        return {
            # 评审修订 P2：日期全不可解析时返回 None，不触发 None.isoformat()
            "data_asof_date": max(asof_dates).isoformat() if asof_dates else None,
            "values": values,
            "by_symbol": by_symbol,
            "stats": {
                "requested": requested,
                "fresh": fresh,
                "stale_symbols": stale_symbols,
                "coverage": coverage,
                "sh": {
                    "requested": len(sh_cands),
                    "covered": sh_hit,
                    "coverage": sh_cov,
                },
                "sz": {
                    "requested": len(sz_cands),
                    "covered": sz_hit,
                    "coverage": sz_cov,
                },
                "sh_sz_gap": gap,
                "single_market": single_market,
                "usable": usable,
            },
        }
    finally:
        # 评审修订 P2-8：查询/处理任一路径（含处理逻辑抛错）都关闭 session
        if owns_session:
            session.close()


# ---------------------------------------------------------------------------
# 龙虎榜镜像（影子比对期与 AkShare 并行）
# ---------------------------------------------------------------------------


def normalize_billboard_row(
    row: dict[str, Any], source: str = MIRROR_SOURCE
) -> dict[str, Any] | None:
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
        if str(row.get("rank") if row.get("rank") is not None else "").strip().isdigit()
        else 0,
        "buy_value": to_float(row.get("buy_value")),
        "buy_rate": to_float(row.get("buy_rate")),
        "sell_value": to_float(row.get("sell_value")),
        "sell_rate": to_float(row.get("sell_rate")),
        "net_value": to_float(row.get("net_value")),
        "amount": to_float(row.get("amount") or row.get("total_value")),
        "data_asof_date": trade_date,
        "source": str(row.get("source") or source or MIRROR_SOURCE),
    }


def replace_billboard_rows(
    trade_date: date, rows: Iterable[dict[str, Any]], db: Session | None = None
) -> int:
    """按交易日整体替换龙虎榜镜像（幂等重跑）。"""
    records = [r for r in rows if r]
    if not records:
        logger.warning("龙虎榜镜像拒绝空写，保留既有数据 | trade_date=%s", trade_date)
        return 0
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
                record["direction"],
                record["rank"],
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


# ---------------------------------------------------------------------------
# 持久化 checkpoint（plan §7.3：stockdb_mcp_task_checkpoints）
# ---------------------------------------------------------------------------


def _session_dialect_name(session: Session) -> str:
    bind = session.get_bind() if hasattr(session, "get_bind") else None
    if bind is None:
        bind = getattr(session, "bind", None)
    try:
        return str(bind.dialect.name) if bind is not None else "postgresql"
    except Exception:  # noqa: BLE001
        return "postgresql"


def _encode_payload_meta(payload_meta: dict[str, Any] | None) -> str:
    return json.dumps(payload_meta or {}, ensure_ascii=False)


def _decode_payload_meta(raw: Any) -> dict[str, Any]:
    """统一反序列化 payload_meta；兼容 dict / JSON 字符串 / 损坏值。

    SQLite 上 CAST(... AS jsonb) 曾把 JSON 文本变成整数 0；读回时不得静默成 {}
    掩盖写入错误——整数 0 / 空值仍归一为 {}，但字符串必须 json.loads。
    """
    if raw is None or raw == "" or raw is False:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        # 历史 SQLite CAST 损坏值
        return {}
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except Exception:  # noqa: BLE001
            return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _resolve_attempt_delta(attempt_count: int | None) -> int:
    """本写入对应的 attempt 增量。

    - None：默认 1（本写入代表一次实际调度/远程尝试）；
    - 显式 0：无远程调用（如空洞已为 0 直接 completed）；
    - 正整数：按该增量累加。
    """
    if attempt_count is None:
        return 1
    return max(0, int(attempt_count))


def _checkpoint_payload_sql(session: Session) -> str:
    """方言安全的 payload_meta 绑定表达式。

    PG 需 CAST 到 jsonb；SQLite 的 CAST(... AS jsonb) 会把 JSON 文本变成 0。
    """
    if _session_dialect_name(session) == "sqlite":
        return ":payload_meta"
    return "CAST(:payload_meta AS jsonb)"


def upsert_task_checkpoint(
    dimension: str,
    scope_key: str,
    data_date: date,
    *,
    status: str,
    attempt_count: int | None = None,
    rows_written: int | None = None,
    last_error_type: str | None = None,
    last_error_message: str | None = None,
    next_retry_at: datetime | None = None,
    payload_meta: dict[str, Any] | None = None,
    db: Session | None = None,
) -> None:
    """创建或更新一个镜像任务 checkpoint（幂等 upsert，唯一键见表定义）。

    写入失败抛异常（二轮评审修订）：checkpoint 是调度幂等的唯一凭证，失败必须
    fail-closed 让步骤级异常处理把整步标 retryable，不得伪装成幂等生效。

    attempt_count 语义 = **逻辑 provider 调用次数增量**（与 summary.actual_attempted
    同口径）：一次 get_xxx 计 1，不论内部 HTTP 退避重试几次。

    与 provider 预算增量的关系（§13.6.4 口径澄清）：
    - policy/429 等无重试路径：budget_delta ≈ actual_attempted；
    - 5xx/timeout 路径：单次逻辑调用可扣多次日预算，budget_delta 可 > actual_attempted，
      不得要求二者数值相等；验收时分别核对「逻辑调用」与「预算/HTTP 尝试」。

    - None：默认 1；
    - 正整数：按该次数累加；
    - 0：无远程调用，不推进 attempt_count，不刷新 last_attempt_at。
    """
    owns_session = db is None
    session = db or SessionLocal()
    attempt_delta = _resolve_attempt_delta(attempt_count)
    try:
        payload_expr = _checkpoint_payload_sql(session)
        # 无远程调用时 last_attempt_at 不伪造成“刚尝试”
        last_attempt_sql = "CURRENT_TIMESTAMP" if attempt_delta > 0 else "NULL"
        session.execute(
            text(
                f"""
                INSERT INTO stockdb_mcp_task_checkpoints (
                    dimension, scope_key, data_date, status, attempt_count,
                    rows_written, last_error_type, last_error_message,
                    last_attempt_at, completed_at, next_retry_at, payload_meta,
                    created_at, updated_at
                ) VALUES (
                    :dimension, :scope_key, :data_date, :status, :attempt_count,
                    :rows_written, :last_error_type, :last_error_message,
                    {last_attempt_sql},
                    -- 禁止在 CASE 中复用 status 绑定名（PG AmbiguousParameter）。
                    -- SQL 注释内不得出现冒号绑定名，否则 SA/SQLite 会多算占位符。
                    CASE WHEN :is_terminal THEN CURRENT_TIMESTAMP ELSE NULL END,
                    :next_retry_at, {payload_expr},
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                ON CONFLICT (dimension, scope_key, data_date) DO UPDATE SET
                    status = EXCLUDED.status,
                    attempt_count = stockdb_mcp_task_checkpoints.attempt_count
                        + EXCLUDED.attempt_count,
                    rows_written = EXCLUDED.rows_written,
                    last_error_type = EXCLUDED.last_error_type,
                    last_error_message = EXCLUDED.last_error_message,
                    last_attempt_at = CASE
                        WHEN EXCLUDED.attempt_count > 0 THEN CURRENT_TIMESTAMP
                        ELSE stockdb_mcp_task_checkpoints.last_attempt_at
                    END,
                    completed_at = EXCLUDED.completed_at,
                    next_retry_at = EXCLUDED.next_retry_at,
                    payload_meta = EXCLUDED.payload_meta,
                    updated_at = CURRENT_TIMESTAMP
                """
            ),
            {
                "dimension": str(dimension)[:32],
                "scope_key": str(scope_key)[:128],
                "data_date": data_date,
                "status": str(status)[:32],
                "is_terminal": str(status) in ("completed", "empty_completed"),
                "attempt_count": attempt_delta,
                "rows_written": int(rows_written or 0),
                "last_error_type": last_error_type,
                "last_error_message": last_error_message,
                "next_retry_at": next_retry_at,
                "payload_meta": _encode_payload_meta(payload_meta),
            },
        )
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        logger.error(
            "镜像 checkpoint upsert 失败（fail-closed，整步重试） | "
            "dimension=%s scope=%s date=%s err=%s",
            dimension,
            scope_key,
            data_date,
            exc,
            exc_info=True,
        )
        raise
    finally:
        if owns_session:
            session.close()


def load_due_task_checkpoints(
    *,
    dimension: str | None = None,
    now: datetime | None = None,
    db: Session | None = None,
) -> list[dict[str, Any]]:
    """读取本轮应执行的 checkpoint：pending / retryable_failed 且已到 next_retry_at。

    进程重启后 completed / empty_completed 不会被重跑（plan §7.3）。
    """
    reference = now or datetime.now(_CST)
    owns_session = db is None
    session = db or SessionLocal()
    try:
        params: dict[str, Any] = {"now": reference}
        dimension_clause = ""
        if dimension:
            params["dimension"] = dimension
            dimension_clause = "AND dimension = :dimension"
        rows = (
            session.execute(
                text(
                    f"""
                    SELECT dimension, scope_key, data_date, status, attempt_count,
                           rows_written, last_error_type, last_error_message,
                           last_attempt_at, completed_at, next_retry_at, payload_meta
                    FROM stockdb_mcp_task_checkpoints
                    WHERE status IN ('pending', 'retryable_failed')
                      AND (next_retry_at IS NULL OR next_retry_at <= :now)
                      {dimension_clause}
                    ORDER BY dimension, data_date, scope_key
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(
                {
                    "dimension": str(row.get("dimension") or ""),
                    "scope_key": str(row.get("scope_key") or ""),
                    "data_date": to_date(row.get("data_date")),
                    "status": str(row.get("status") or "pending"),
                    "attempt_count": int(row.get("attempt_count") or 0),
                    "rows_written": int(row.get("rows_written") or 0),
                    "last_error_type": row.get("last_error_type"),
                    "last_error_message": row.get("last_error_message"),
                    "last_attempt_at": row.get("last_attempt_at"),
                    "completed_at": row.get("completed_at"),
                    "next_retry_at": row.get("next_retry_at"),
                    "payload_meta": _decode_payload_meta(row.get("payload_meta")),
                }
            )
        return out
    except Exception:
        _rollback_if_owned(session, owns_session)
        logger.warning("镜像 checkpoint 读取失败", exc_info=True)
        return []
    finally:
        if owns_session:
            session.close()


def get_task_checkpoint(
    dimension: str,
    scope_key: str,
    data_date: date,
    db: Session | None = None,
) -> dict[str, Any] | None:
    """读取单个 checkpoint（供增量恢复/幂等判断）。"""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        row = (
            session.execute(
                text(
                    """
                    SELECT dimension, scope_key, data_date, status, attempt_count,
                           rows_written, last_error_type, last_error_message,
                           last_attempt_at, next_retry_at, payload_meta
                    FROM stockdb_mcp_task_checkpoints
                    WHERE dimension = :dimension AND scope_key = :scope_key
                      AND data_date = :data_date
                    """
                ),
                {
                    "dimension": str(dimension)[:32],
                    "scope_key": str(scope_key)[:128],
                    "data_date": data_date,
                },
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        return {
            "dimension": str(row.get("dimension") or ""),
            "scope_key": str(row.get("scope_key") or ""),
            "data_date": to_date(row.get("data_date")),
            "status": str(row.get("status") or "pending"),
            "attempt_count": int(row.get("attempt_count") or 0),
            "rows_written": int(row.get("rows_written") or 0),
            "last_error_type": row.get("last_error_type"),
            "last_error_message": row.get("last_error_message"),
            "last_attempt_at": row.get("last_attempt_at"),
            "next_retry_at": row.get("next_retry_at"),
            "payload_meta": _decode_payload_meta(row.get("payload_meta")),
        }
    except Exception:
        _rollback_if_owned(session, owns_session)
        return None
    finally:
        if owns_session:
            session.close()


def list_checkpoint_dimensions(data_date: date, db: Session | None = None) -> list[str]:
    """某目标日期已存在 checkpoint 的维度（调度器跳过已完成维度）。"""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        rows = session.execute(
            text(
                """
                SELECT DISTINCT dimension FROM stockdb_mcp_task_checkpoints
                WHERE data_date = :data_date
                """
            ),
            {"data_date": data_date},
        ).mappings()
        return sorted(str(row.get("dimension")) for row in rows if row.get("dimension"))
    except Exception:
        _rollback_if_owned(session, owns_session)
        return []
    finally:
        if owns_session:
            session.close()


# ---------------------------------------------------------------------------
# 龙虎榜镜像读取（plan §6.3：统一转换到 dragon_tiger 标准契约）
# ---------------------------------------------------------------------------


def load_billboard_daily(
    trade_date: date,
    *,
    db: Session | None = None,
) -> dict[str, Any]:
    """读取某交易日龙虎榜镜像并聚合为 dragon_tiger 标准契约。

    聚合规则（plan §6.3 步骤 2）：
    - 优先使用 ``direction='ALL'`` 汇总行（每 symbol 一条），禁止把 ALL 行与
      营业部 rank 行重复相加；
      - 缺少 ALL 行时才按去重后的 rank 行聚合（buy 累加买入、sell 累加卖出、
        net = buy - sell）；
      - 重复 abnormal/direction/rank 行不放大 ``net_buy``；席位行的 ``buy_rate`` / ``sell_rate`` 已统一为百分数。

    返回：``{"rows": [dragon_tiger 契约行], "unit_verified": False}``。
    ``unit_verified=False`` 表示金额虽按元契约落库，但尚未完成与 AkShare 的值级比对；
    消费方不得按数值大小猜测单位。横向分位消费不受单位影响，绝对阈值消费
    仍需按镜像治理的值级比对门槛后使用。
    """
    owns_session = db is None
    session = db or SessionLocal()
    try:
        rows = (
            session.execute(
                text(
                    """
                    SELECT symbol, abnormal_code, sales_depart_name, direction, rank,
                           buy_value, sell_value, net_value
                    FROM billboard_daily
                    WHERE trade_date = :trade_date
                    ORDER BY symbol, direction, rank
                    """
                ),
                {"trade_date": trade_date},
            )
            .mappings()
            .all()
        )
    except Exception as exc:
        _rollback_if_owned(session, owns_session)
        logger.warning("龙虎榜镜像读取失败 | trade_date=%s", trade_date, exc_info=True)
        return {"rows": [], "error": str(exc)}
    finally:
        if owns_session:
            session.close()

    # symbol → ALL 汇总行（优先）；无 ALL 时收集 rank 行聚合
    all_rows: dict[str, dict[str, Any]] = {}
    rank_buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().split(".")[0][-6:].zfill(6)
        if not symbol:
            continue
        direction = str(row.get("direction") or "ALL").strip().upper()
        if direction == "ALL" and str(row.get("sales_depart_name") or "").strip() == "":
            all_rows.setdefault(symbol, dict(row))
        else:
            rank_buckets.setdefault(symbol, []).append(dict(row))

    out_rows: list[dict[str, Any]] = []
    for symbol in sorted(all_rows.keys() | rank_buckets.keys()):
        if symbol in all_rows:
            r = all_rows[symbol]
            buy = to_float(r.get("buy_value"))
            sell = to_float(r.get("sell_value"))
            net = to_float(r.get("net_value"))
            if net is None and buy is not None and sell is not None:
                net = buy - sell
            out_rows.append(
                {
                    "symbol": symbol,
                    "code": symbol,
                    "name": "",
                    "net_buy": net,
                    "net_buy_amount": net,
                    "buy_amount": buy,
                    "sell_amount": sell,
                }
            )
            continue
        # 无 ALL 行：按存储唯一身份去重后聚合
        seen: set[tuple[str, str, str]] = set()
        buy_total = 0.0
        sell_total = 0.0
        has_buy = False
        has_sell = False
        for r in rank_buckets[symbol]:
            key = (
                str(r.get("abnormal_code") or ""),
                str(r.get("direction") or "").strip().upper(),
                str(r.get("rank") if r.get("rank") is not None else ""),
            )
            if key in seen:
                continue
            seen.add(key)
            buy_v = to_float(r.get("buy_value"))
            sell_v = to_float(r.get("sell_value"))
            if buy_v is not None:
                buy_total += buy_v
                has_buy = True
            if sell_v is not None:
                sell_total += sell_v
                has_sell = True
        if has_buy and has_sell:
            net = buy_total - sell_total
        elif has_buy:
            net = buy_total
        elif has_sell:
            net = -sell_total
        else:
            net = None
        out_rows.append(
            {
                "symbol": symbol,
                "code": symbol,
                "name": "",
                "net_buy": net,
                "net_buy_amount": net,
                "buy_amount": buy_total if has_buy else None,
                "sell_amount": sell_total if has_sell else None,
            }
        )

    return {
        "rows": out_rows,
        "unit_verified": False,
        "unit_note": "镜像金额单位未验证，禁止按数值猜测；需与 AkShare(元) 5 日值级比对",
    }


# ---------------------------------------------------------------------------
# 本地 StockDB 估值基础快照写入（plan §6.4：本地主源先行，MCP 只补空）
# ---------------------------------------------------------------------------


def upsert_basic_snapshot_rows(
    trade_date: date,
    rows: Iterable[dict[str, Any]],
    *,
    source: str,
    db: Session | None = None,
) -> dict[str, int]:
    """本地 StockDB 全市场截面 → daily_basic_snapshots 基础快照（先 INSERT）。

    与 ``get_daily_basic_batch`` 的雪球链路区分：本函数是本地主源，基础行
    必须先于 MCP valuation 存在；后续 MCP 只补空，不得覆盖本函数写入的
    非空值。``source`` 显式区分基础来源（如 ``stockdb_local``），
    避免用单一 source 掩盖混合来源（plan §6.4 步骤 7）。
    """
    records: list[dict[str, Any]] = []
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().split(".")[0][-6:]
        if not symbol:
            continue
        payload = {
            "symbol": symbol,
            "trade_date": trade_date,
            "pe_ttm": to_float(row.get("pe_ttm")),
            "pb": to_float(row.get("pb")),
            "ps_ttm": None,
            "total_shares": to_float(row.get("total_shares")),
            "float_shares": to_float(row.get("float_shares")),
            "source": str(source or "stockdb_local")[:50],
        }
        if not any(
            payload.get(f) is not None
            for f in ("pe_ttm", "pb", "total_shares", "float_shares")
        ):
            continue
        records.append(payload)
    if not records:
        return {"inserted": 0, "filled": 0}

    owns_session = db is None
    session = db or SessionLocal()
    inserted = 0
    filled = 0
    try:
        for record in records:
            result = session.execute(
                text(
                    """
                    INSERT INTO daily_basic_snapshots (
                        symbol, trade_date, pe_ttm, pb, ps_ttm,
                        total_shares, float_shares, source, fetched_at
                    ) VALUES (
                        :symbol, :trade_date, :pe_ttm, :pb, :ps_ttm,
                        :total_shares, :float_shares, :source, CURRENT_TIMESTAMP
                    )
                    ON CONFLICT (symbol, trade_date) DO UPDATE SET
                        pe_ttm = COALESCE(daily_basic_snapshots.pe_ttm, EXCLUDED.pe_ttm),
                        pb = COALESCE(daily_basic_snapshots.pb, EXCLUDED.pb),
                        total_shares = COALESCE(
                            daily_basic_snapshots.total_shares, EXCLUDED.total_shares
                        ),
                        float_shares = COALESCE(
                            daily_basic_snapshots.float_shares, EXCLUDED.float_shares
                        ),
                        fetched_at = CURRENT_TIMESTAMP
                    """
                ),
                record,
            )
            if result.rowcount:
                # ON CONFLICT DO UPDATE 无法区分 insert/update，按来源语义计数：
                # 本函数是基础快照主路径，写入即计入 inserted；补空计入 filled。
                inserted += 1
                filled += 1
        session.commit()
    except Exception:
        session.rollback()
        logger.warning(
            "本地估值基础快照写入失败 | trade_date=%s", trade_date, exc_info=True
        )
        raise
    finally:
        if owns_session:
            session.close()
    return {"inserted": inserted, "filled": filled}


def count_basic_snapshot_rows(trade_date: date, db: Session | None = None) -> int:
    """某交易日 daily_basic_snapshots 已有基础行数（valuation 前置门禁）。"""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        row = (
            session.execute(
                text(
                    "SELECT COUNT(*) AS n FROM daily_basic_snapshots "
                    "WHERE trade_date = :trade_date"
                ),
                {"trade_date": trade_date},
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


# ---------------------------------------------------------------------------
# 指数权重读取（plan §6.2：权重横截面分位增强）
# ---------------------------------------------------------------------------


def load_index_weights_for_dates(
    index_code: str,
    dates: Iterable[date],
    db: Session | None = None,
) -> dict[date, dict[str, float]]:
    """读取指定指数在若干月末日期的权重快照（当月/上月左连接用）。"""
    target_dates = sorted({to_date(d) for d in dates if to_date(d) is not None})
    if not target_dates:
        return {}
    owns_session = db is None
    session = db or SessionLocal()
    out: dict[date, dict[str, float]] = {}
    try:
        for target in target_dates:
            rows = session.execute(
                text(
                    """
                    SELECT symbol, weight FROM index_weight_snapshots
                    WHERE index_code = :index_code AND trade_date = :trade_date
                    """
                ),
                {"index_code": str(index_code), "trade_date": target},
            ).mappings()
            weights: dict[str, float] = {}
            for row in rows:
                symbol = (
                    str(row.get("symbol") or "").strip().split(".")[0][-6:].zfill(6)
                )
                w = to_float(row.get("weight"))
                if symbol and w is not None:
                    weights[symbol] = w
            out[target] = weights
    except Exception:
        _rollback_if_owned(session, owns_session)
        logger.warning("指数权重镜像读取失败 | index=%s", index_code, exc_info=True)
        return {}
    finally:
        if owns_session:
            session.close()
    return out


def upsert_task_checkpoints_batch(
    records: Iterable[dict[str, Any]],
    *,
    db: Session | None = None,
) -> int:
    """批量 upsert checkpoint（money_flow 逐票粒度使用；单事务 executemany）。

    ``records`` 元素字段与 :func:`upsert_task_checkpoint` 参数一致（单票粒度
    每轮数百~数千条，逐条独立事务开销不可接受）。
    写入失败抛异常（二轮评审修订）：params 构造与事务同处 try/finally，session
    不再泄漏；失败必须 fail-closed，不得静默吞掉伪装成幂等生效。
    """
    batch = [r for r in records if r and r.get("scope_key")]
    if not batch:
        return 0
    owns_session = db is None
    session = db or SessionLocal()
    try:
        params: list[dict[str, Any]] = []
        for r in batch:
            status = str(r.get("status") or "pending")[:32]
            data_date = to_date(r.get("data_date"))
            if data_date is None:
                continue
            # 批量项未显式传 attempt_count 时默认增量 1（一次远程尝试）
            attempt_delta = _resolve_attempt_delta(r.get("attempt_count"))
            params.append(
                {
                    "dimension": str(r.get("dimension") or "default")[:32],
                    "scope_key": str(r.get("scope_key") or "")[:128],
                    "data_date": data_date,
                    "status": status,
                    "attempt_count": attempt_delta,
                    "rows_written": int(r.get("rows_written") or 0),
                    "last_error_type": r.get("last_error_type"),
                    "last_error_message": r.get("last_error_message"),
                    "next_retry_at": r.get("next_retry_at"),
                    "payload_meta": _encode_payload_meta(
                        r.get("payload_meta")
                        if isinstance(r.get("payload_meta"), dict)
                        else None
                    ),
                    "is_terminal": status in ("completed", "empty_completed"),
                }
            )
        if not params:
            return 0
        payload_expr = _checkpoint_payload_sql(session)
        # 批量路径默认每条至少 1 次尝试；last_attempt_at 仅在 attempt>0 时刷新
        result = session.execute(
            text(
                f"""
                INSERT INTO stockdb_mcp_task_checkpoints (
                    dimension, scope_key, data_date, status, attempt_count,
                    rows_written, last_error_type, last_error_message,
                    last_attempt_at, completed_at, next_retry_at, payload_meta,
                    created_at, updated_at
                ) VALUES (
                    :dimension, :scope_key, :data_date, :status, :attempt_count,
                    :rows_written, :last_error_type, :last_error_message,
                    CASE WHEN :attempt_count > 0 THEN CURRENT_TIMESTAMP ELSE NULL END,
                    CASE WHEN :is_terminal THEN CURRENT_TIMESTAMP ELSE NULL END,
                    :next_retry_at, {payload_expr},
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                ON CONFLICT (dimension, scope_key, data_date) DO UPDATE SET
                    status = EXCLUDED.status,
                    attempt_count = stockdb_mcp_task_checkpoints.attempt_count
                        + EXCLUDED.attempt_count,
                    rows_written = EXCLUDED.rows_written,
                    last_error_type = EXCLUDED.last_error_type,
                    last_error_message = EXCLUDED.last_error_message,
                    last_attempt_at = CASE
                        WHEN EXCLUDED.attempt_count > 0 THEN CURRENT_TIMESTAMP
                        ELSE stockdb_mcp_task_checkpoints.last_attempt_at
                    END,
                    completed_at = EXCLUDED.completed_at,
                    next_retry_at = EXCLUDED.next_retry_at,
                    payload_meta = EXCLUDED.payload_meta,
                    updated_at = CURRENT_TIMESTAMP
                """
            ),
            params,
        )
        session.commit()
        return result.rowcount if result else 0
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        logger.error(
            "镜像 checkpoint 批量 upsert 失败（fail-closed） | err=%s",
            exc,
            exc_info=True,
        )
        raise
    finally:
        if owns_session:
            session.close()


def load_task_checkpoints(
    *,
    dimension: str,
    data_date: date,
    statuses: Iterable[str] | None = None,
    db: Session | None = None,
) -> list[dict[str, Any]]:
    """按 (dimension, data_date) 读取 checkpoint（money_flow 逐票粒度）。"""
    owns_session = db is None
    session = db or SessionLocal()
    status_filter = ""
    params: dict[str, Any] = {"dimension": str(dimension)[:32], "data_date": data_date}
    if statuses is not None:
        # 九轮评审 P2-④：tuple 化（生成器无 len）；空集合显式语义 = 不匹配任何行，
        # 防「想查这批状态却静默拿到全部」；None 才表示不过滤（保持既有调用方）
        statuses = tuple(statuses)
        if not statuses:
            return []
        keys = [f"st{i}" for i in range(len(statuses))]
        status_filter = "AND status IN (" + ", ".join(f":{k}" for k in keys) + ")"
        params.update({k: str(s) for k, s in zip(keys, statuses)})
    try:
        rows = session.execute(
            text(
                f"""
                SELECT dimension, scope_key, data_date, status, attempt_count,
                       rows_written, last_error_type, last_error_message,
                       next_retry_at, payload_meta
                FROM stockdb_mcp_task_checkpoints
                WHERE dimension = :dimension AND data_date = :data_date
                  {status_filter}
                """
            ),
            params,
        ).mappings()
        return [
            {
                "dimension": str(row.get("dimension") or ""),
                "scope_key": str(row.get("scope_key") or ""),
                "data_date": to_date(row.get("data_date")),
                "status": str(row.get("status") or "pending"),
                "attempt_count": int(row.get("attempt_count") or 0),
                "rows_written": int(row.get("rows_written") or 0),
                "last_error_type": row.get("last_error_type"),
                "last_error_message": row.get("last_error_message"),
                "next_retry_at": row.get("next_retry_at"),
                "payload_meta": _decode_payload_meta(row.get("payload_meta")),
            }
            for row in rows
        ]
    except Exception:
        _rollback_if_owned(session, owns_session)
        logger.warning(
            "镜像 checkpoint 读取失败 | dimension=%s", dimension, exc_info=True
        )
        return []
    finally:
        if owns_session:
            session.close()
