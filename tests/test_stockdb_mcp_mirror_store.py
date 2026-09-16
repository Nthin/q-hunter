"""StockDB 镜像表读取层测试（离线，SQLite）。

范围说明：StockDB 公共 MCP 已于 2026-08-20 整体退役
（docs/datasource/stockdb-mcp-retirement-plan-20260820.md）。镜像**写入**路径
（money_flow / billboard / index / valuation / checkpoint）与
``stockdb_mcp_mirror_service``、``StockDBMcpMirrorScheduler`` 一并删除。
本文件只覆盖退役后**仍被生产消费**的读取面：

- ``stockdb_mcp_mirror_store`` 的读取函数与日期 / 新鲜度工具
  （消费方：``strategy_runtime._with_money_flow_loader``、
  ``strategy_runtime`` 与 ``event_provider`` 的镜像读取点）；
- ``compute_money_flow_main`` 对 loader 降级结果的消费契约。

原 ``test_stockdb_mcp_mirror.py`` 中针对已删写入路径 / Scheduler 的用例
（41 个）随之删除，不在此保留。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.data import stockdb_mcp_mirror_store as store
from app.services.data.provider_base import ProviderResult, ProviderStatus

_TRADE_DATE = date(2026, 7, 30)


@pytest.fixture()
def mirror_db(in_memory_db: Session) -> Session:
    """补建 raw DDL 表（security_instruments / daily_bars 不在 ORM metadata 中）。"""
    in_memory_db.execute(
        text(
            """
            CREATE TABLE security_instruments (
                symbol VARCHAR(16) NOT NULL PRIMARY KEY,
                name VARCHAR(128) NULL,
                exchange VARCHAR(16) NULL,
                board VARCHAR(32) NULL,
                listed_date VARCHAR(16) NULL,
                total_shares DOUBLE PRECISION NULL,
                float_shares DOUBLE PRECISION NULL,
                source VARCHAR(32) NULL,
                cached_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    in_memory_db.execute(
        text(
            """
            CREATE TABLE daily_bars (
                symbol VARCHAR(16) NOT NULL,
                trade_date DATE NOT NULL,
                close DOUBLE PRECISION NULL,
                PRIMARY KEY (symbol, trade_date)
            )
            """
        )
    )
    in_memory_db.commit()
    return in_memory_db


def _seed_trade_days(db: Session, days: list[date]) -> None:
    for day in days:
        db.execute(
            text(
                "INSERT INTO daily_bars (symbol, trade_date, close) "
                "VALUES ('000001', :d, 10.0)"
            ),
            {"d": day},
        )
    db.commit()


def _seed_money_flow(db: Session, records: list[dict[str, Any] | None]) -> None:
    """raw INSERT 播种 ``money_flow_daily``。

    原播种路径 ``store.upsert_money_flow_rows`` 已随 MCP 写入面退役删除，
    测试只能直接写表；列口径与 ``store.normalize_money_flow_row`` 输出一致。
    ``fetched_at`` 是 Python 侧 default（非 DDL default），绕过 ORM 时必须显式给值。
    """
    for record in records:
        assert record is not None
        db.execute(
            text(
                "INSERT INTO money_flow_daily "
                "(symbol, trade_date, net_amount_main, net_pct_main, "
                " data_asof_date, source, fetched_at) "
                "VALUES (:symbol, :trade_date, :net_amount_main, :net_pct_main, "
                "        :data_asof_date, :source, :fetched_at)"
            ),
            {
                "symbol": record["symbol"],
                "trade_date": record["trade_date"],
                "net_amount_main": record["net_amount_main"],
                "net_pct_main": record["net_pct_main"],
                "data_asof_date": record["data_asof_date"],
                "source": record["source"],
                "fetched_at": datetime.now(timezone.utc),
            },
        )
    db.commit()


# ---------------------------------------------------------------------------
# 行归一化
# ---------------------------------------------------------------------------


def test_money_flow_row_normalized_with_data_asof_date():
    row = {
        "date": "2026-07-29",
        "sec_code": "000001.XSHE",
        "net_amount_main": "1234.5",
        "net_pct_main": "3.21",
        "net_amount_xl": None,
    }

    record = store.normalize_money_flow_row(row, "000001")

    assert record is not None
    assert record["symbol"] == "000001"
    assert record["trade_date"] == date(2026, 7, 29)
    assert record["data_asof_date"] == date(2026, 7, 29)
    assert record["net_amount_main"] == 1234.5
    assert record["net_pct_main"] == 3.21
    assert record["net_amount_xl"] is None
    assert record["source"] == "stockdb_mcp"


def test_money_flow_row_without_date_is_dropped():
    assert store.normalize_money_flow_row({"net_amount_main": 1.0}, "000001") is None


# ---------------------------------------------------------------------------
# 资金流读取 + 新鲜度降级（生产消费方依赖的口径与单位契约）
# ---------------------------------------------------------------------------


def test_load_money_flow_latest_ok_when_fresh(mirror_db: Session):
    _seed_trade_days(mirror_db, [_TRADE_DATE])
    _seed_money_flow(
        mirror_db,
        [
            store.normalize_money_flow_row(
                {"date": "2026-07-30", "net_amount_main": 900.0, "net_pct_main": 1.5},
                "000001",
            )
        ],
    )

    result = store.load_money_flow_latest("000001", ref_date=_TRADE_DATE, db=mirror_db)

    assert result.status == ProviderStatus.OK
    assert result.data["latest"]["main_net_inflow"] == 900.0
    assert result.data["latest"]["ts"] == "2026-07-30"
    # M2 单位契约：万元（聚宽口径），与东财旧源"元"差 1e4 倍
    assert result.data["unit"] == "万元"
    assert result.data["latest"]["unit"] == "万元"
    assert result.query_info["lag_days"] == 0


def test_load_money_flow_latest_ignores_rows_after_ref_date(mirror_db: Session):
    """R2 回归：历史补跑时 ref_date 之后的镜像行不可见（禁止未来数据穿越）。"""
    past = date(2026, 7, 28)
    _seed_trade_days(mirror_db, [past, _TRADE_DATE])
    _seed_money_flow(
        mirror_db,
        [
            store.normalize_money_flow_row(
                {"date": "2026-07-28", "net_amount_main": 100.0}, "000001"
            ),
            store.normalize_money_flow_row(
                {"date": "2026-07-30", "net_amount_main": 999.0}, "000001"
            ),
        ],
    )

    result = store.load_money_flow_latest("000001", ref_date=past, db=mirror_db)

    assert result.status == ProviderStatus.OK
    assert result.data["latest"]["main_net_inflow"] == 100.0
    assert result.data["latest"]["ts"] == "2026-07-28"


def test_load_money_flow_latest_missing_data_when_stale(mirror_db: Session):
    stale_date = date(2026, 7, 20)
    trade_days = [
        stale_date + timedelta(days=offset)
        for offset in range(1, 11)
        if (stale_date + timedelta(days=offset)).weekday() < 5
    ]
    _seed_trade_days(mirror_db, trade_days)
    _seed_money_flow(
        mirror_db,
        [
            store.normalize_money_flow_row(
                {"date": stale_date.isoformat(), "net_amount_main": 900.0}, "000001"
            )
        ],
    )

    result = store.load_money_flow_latest(
        "000001", ref_date=_TRADE_DATE, max_lag_days=2, db=mirror_db
    )

    assert result.status == ProviderStatus.MISSING_DATA
    assert result.query_info["degrade_stage"] == "mirror_lag_too_large"
    assert result.query_info["lag_days"] > 2
    assert "陈旧" in (result.degrade_reason or "")


def test_load_money_flow_latest_missing_when_symbol_absent(mirror_db: Session):
    result = store.load_money_flow_latest("000001", db=mirror_db)

    assert result.status == ProviderStatus.MISSING_DATA
    assert "无该标的记录" in (result.degrade_reason or "")


# ---------------------------------------------------------------------------
# 交易日 lag 近似（daily_bars 缺失 / 空覆盖时必须 fail-closed）
# ---------------------------------------------------------------------------


def test_trade_day_lag_falls_back_to_weekdays_without_daily_bars(mirror_db: Session):
    mirror_db.execute(text("DROP TABLE daily_bars"))
    mirror_db.commit()

    # 2026-07-24(五) → 2026-07-30(四)：工作日 27/28/29/30 共 4 个
    lag = store.trade_day_lag(date(2026, 7, 24), date(2026, 7, 30), db=mirror_db)

    assert lag == 4


def test_trade_day_lag_does_not_report_zero_on_empty_daily_bars(mirror_db: Session):
    """daily_bars 无覆盖时 COUNT=0 与"零 lag"不可区分，必须回退工作日近似。

    否则半年前的镜像会被判为新鲜，新鲜度护栏静默失效。
    """
    lag = store.trade_day_lag(date(2026, 1, 2), date(2026, 7, 30), db=mirror_db)

    assert lag > 2


# ---------------------------------------------------------------------------
# 消费端接线：money_flow_loader 注入与因子降级
# ---------------------------------------------------------------------------


def test_money_flow_loader_always_injected():
    """loader 恒注入：MCP 镜像**写入**退役后不再有开关前置，只读消费不受影响，
    陈旧由 ``load_money_flow_latest`` 判 MISSING_DATA（原
    test_money_flow_loader_injected_even_when_mcp_disabled / _when_enabled 合并）。"""
    from app.services.strategy_runtime import _with_money_flow_loader

    extra = _with_money_flow_loader({}, "000001")

    assert callable(extra["money_flow_loader"])


def test_factor_returns_missing_data_on_stale_mirror():
    from app.domain.factors.base import FactorContext, FactorStatus
    from app.domain.factors.order_flow import compute_money_flow_main

    def _loader() -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info={"degrade_stage": "mirror_lag_too_large"},
            degrade_reason="资金流镜像陈旧：lag=5 > 2 交易日",
        )

    ctx = FactorContext(
        symbol="000001",
        trade_date="2026-07-30",
        extra={"money_flow_loader": _loader},
    )

    result = compute_money_flow_main(ctx)

    assert result.status == FactorStatus.MISSING_DATA
    assert "陈旧" in (result.reason or "")


def test_factor_ok_on_fresh_mirror():
    from app.domain.factors.base import FactorContext, FactorStatus
    from app.domain.factors.order_flow import compute_money_flow_main

    def _loader() -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "symbol": "000001",
                "source": "stockdb_mcp",
                "latest": {"main_net_inflow": 1234.5, "ts": "2026-07-30"},
            },
        )

    ctx = FactorContext(
        symbol="000001",
        trade_date="2026-07-30",
        extra={"money_flow_loader": _loader},
    )

    result = compute_money_flow_main(ctx)

    assert result.status == FactorStatus.OK
    assert result.value == 1234.5
