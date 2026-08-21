"""镜像表读取与新鲜度判定（多源共用读取层）。

StockDB 公共 MCP 于 2026-08-20 退役（docs/datasource/stockdb-mcp-retirement-plan-20260820.md）：
- 原 ``stockdb_mcp_mirror_store`` 拆分：仅保留仍被消费的**读取**函数与
  日期/新鲜度工具；全部 MCP 镜像**写入**路径（money_flow/billboard/index/
  valuation/checkpoint）随 mirror service 一并删除。
- ``money_flow_daily`` / ``index_constituent_events`` / ``index_weight_snapshots``
  自此无写入方，存量数据只读；读取按 ``data_asof_date`` 新鲜度降级，
  超阈值一律 MISSING_DATA，不用陈旧值冒充新值（保持原边界语义）。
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


# ---- 日期工具 -------------------------------------------------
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
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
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


