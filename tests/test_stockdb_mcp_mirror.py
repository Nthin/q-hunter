"""StockDB MCP 镜像写入、新鲜度降级与批任务编排测试（离线，SQLite）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.data import stockdb_mcp_mirror_store as store
from app.services.data.provider_base import ProviderResult, ProviderStatus
import app.services.stockdb_mcp_mirror_service as mirror_service_module
from app.services.stockdb_mcp_mirror_service import (
    StockDBMcpMirrorScheduler,
    StockDBMcpMirrorService,
)

_TRADE_DATE = date(2026, 7, 30)


def _pool_stats(held=(), **kw):
    """公平候选池 stats 最小构造（mirror_money_flow 走 _candidate_pool_symbols_priority）。"""
    stats = {
        "truncated": False,
        "groups": 1,
        "coverage": [],
        "held_symbols": list(held),
        "groups_detail": [],
        "error": None,
    }
    stats.update(kw)
    return stats


def _pool(symbols, held=()):
    return (list(symbols), "test_pool", _pool_stats(held=held))


def _patch_pool(monkeypatch, symbols, held=()):
    monkeypatch.setattr(
        StockDBMcpMirrorService,
        "_candidate_pool_symbols_priority",
        staticmethod(lambda limit=0: _pool(symbols, held=held)),
    )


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


# ---------------------------------------------------------------------------
# 资金流镜像 + 新鲜度降级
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


def test_load_money_flow_latest_ok_when_fresh(mirror_db: Session):
    _seed_trade_days(mirror_db, [_TRADE_DATE])
    store.upsert_money_flow_rows(
        [
            store.normalize_money_flow_row(
                {"date": "2026-07-30", "net_amount_main": 900.0, "net_pct_main": 1.5},
                "000001",
            )
        ],
        db=mirror_db,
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
    store.upsert_money_flow_rows(
        [
            store.normalize_money_flow_row(
                {"date": "2026-07-28", "net_amount_main": 100.0}, "000001"
            ),
            store.normalize_money_flow_row(
                {"date": "2026-07-30", "net_amount_main": 999.0}, "000001"
            ),
        ],
        db=mirror_db,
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
    store.upsert_money_flow_rows(
        [
            store.normalize_money_flow_row(
                {"date": stale_date.isoformat(), "net_amount_main": 900.0}, "000001"
            )
        ],
        db=mirror_db,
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


def test_money_flow_upsert_is_idempotent(mirror_db: Session):
    record = store.normalize_money_flow_row(
        {"date": "2026-07-30", "net_amount_main": 1.0}, "000001"
    )
    updated = store.normalize_money_flow_row(
        {"date": "2026-07-30", "net_amount_main": 2.0}, "000001"
    )

    store.upsert_money_flow_rows([record], db=mirror_db)
    store.upsert_money_flow_rows([updated], db=mirror_db)

    rows = (
        mirror_db.execute(
            text("SELECT net_amount_main FROM money_flow_daily WHERE symbol = '000001'")
        )
        .mappings()
        .all()
    )
    assert len(rows) == 1
    assert rows[0]["net_amount_main"] == 2.0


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


def test_stale_mirror_still_degrades_when_daily_bars_empty(mirror_db: Session):
    store.upsert_money_flow_rows(
        [
            store.normalize_money_flow_row(
                {"date": "2026-01-02", "net_amount_main": 900.0}, "000001"
            )
        ],
        db=mirror_db,
    )

    result = store.load_money_flow_latest(
        "000001", ref_date=_TRADE_DATE, max_lag_days=2, db=mirror_db
    )

    assert result.status == ProviderStatus.MISSING_DATA
    assert result.query_info["degrade_stage"] == "mirror_lag_too_large"


# ---------------------------------------------------------------------------
# listed_date 只补空不覆盖
# ---------------------------------------------------------------------------


def test_fill_missing_listed_dates_never_overwrites(mirror_db: Session):
    mirror_db.execute(
        text(
            "INSERT INTO security_instruments (symbol, listed_date) "
            "VALUES ('600000', '2000-01-01'), ('600633', NULL)"
        )
    )
    mirror_db.commit()

    updated = store.fill_missing_listed_dates(
        {"600000": "1999-11-10", "600633": "1993-03-04"}, db=mirror_db
    )

    rows = dict(
        mirror_db.execute(
            text("SELECT symbol, listed_date FROM security_instruments")
        ).all()
    )
    assert updated == 1
    assert rows["600000"] == "2000-01-01"  # GM 主源值不被覆盖
    assert rows["600633"] == "1993-03-04"
    assert store.count_missing_listed_dates(db=mirror_db) == 0


# ---------------------------------------------------------------------------
# 龙虎榜镜像
# ---------------------------------------------------------------------------


def test_billboard_replace_is_idempotent_and_dedupes(mirror_db: Session):
    raw = [
        {
            "day": "2026-07-30",
            "code": "600633.XSHG",
            "abnormal_code": "1001",
            "abnormal_name": "日涨幅偏离值达7%",
            "sales_depart_name": "某营业部",
            "direction": "buy",
            "rank": "1",
            "buy_value": 100.0,
            "sell_value": 20.0,
        },
        {
            "day": "2026-07-30",
            "code": "600633.XSHG",
            "abnormal_code": "1001",
            "abnormal_name": "日涨幅偏离值达7%",
            "sales_depart_name": "某营业部",
            "direction": "buy",
            "rank": "1",
            "buy_value": 100.0,
        },
    ]
    records = [store.normalize_billboard_row(row) for row in raw]

    first = store.replace_billboard_rows(_TRADE_DATE, records, db=mirror_db)
    second = store.replace_billboard_rows(_TRADE_DATE, records, db=mirror_db)

    count = mirror_db.execute(text("SELECT COUNT(*) FROM billboard_daily")).scalar_one()
    assert first == 1
    assert second == 1
    assert count == 1


# ---------------------------------------------------------------------------
# 指数权重 / 成分 diff
# ---------------------------------------------------------------------------


def test_diff_index_constituents_produces_add_and_remove():
    events = store.diff_index_constituents(
        ["600000.XSHG", "600519.XSHG"], ["600519.XSHG", "000001.XSHE"]
    )

    assert events == [("000001", "add"), ("600000", "remove")]


def test_replace_index_constituent_events_idempotent(mirror_db: Session):
    events = [("000001", "add"), ("600000", "remove")]
    prev = date(2026, 6, 30)

    store.replace_index_constituent_events(
        "000300", prev, _TRADE_DATE, events, db=mirror_db
    )
    store.replace_index_constituent_events(
        "000300", prev, _TRADE_DATE, events, db=mirror_db
    )

    rows = (
        mirror_db.execute(
            text("SELECT symbol, action, data_asof_date FROM index_constituent_events")
        )
        .mappings()
        .all()
    )
    assert len(rows) == 2
    assert {row["action"] for row in rows} == {"add", "remove"}


def test_replace_index_weights_dedupes(mirror_db: Session):
    rows = [
        {"code": "600519.XSHG", "weight": 5.0, "display_name": "贵州茅台"},
        {"code": "600519.XSHG", "weight": 5.0},
        {"code": "000001.XSHE", "weight": 1.0},
    ]

    written = store.replace_index_weights("000300", _TRADE_DATE, rows, db=mirror_db)

    assert written == 2


# ---------------------------------------------------------------------------
# 估值补源：只补空不覆盖
# ---------------------------------------------------------------------------


def test_valuation_upsert_fills_only_missing_fields(mirror_db: Session):
    mirror_db.execute(
        text(
            """
            INSERT INTO daily_basic_snapshots
                (symbol, trade_date, pe_ttm, pb, ps_ttm, source, fetched_at)
            VALUES ('600633', :d, 30.0, NULL, NULL, 'xueqiu_screener',
                    CURRENT_TIMESTAMP)
            """
        ),
        {"d": _TRADE_DATE},
    )
    mirror_db.commit()

    counts = store.upsert_valuation_rows(
        _TRADE_DATE,
        [
            {
                "symbol": "600633",
                "pe_ratio": 99.0,
                "pb_ratio": 3.0,
                "ps_ratio": 2.5,
                # 聚宽单位为万股，写入应换算为股
                "capitalization": 100.0,
            },
            # 无基础行 → 不插新行（避免抢占 daily_basic 雪球补源链路）
            {"symbol": "000001", "pe_ratio": 5.0, "ps_ratio": 1.1},
        ],
        db=mirror_db,
    )

    rows = {
        row["symbol"]: row
        for row in mirror_db.execute(
            text(
                "SELECT symbol, pe_ttm, pb, ps_ttm, total_shares, source "
                "FROM daily_basic_snapshots"
            )
        ).mappings()
    }
    assert counts == {
        "updated": 1,
        "skipped_no_base_row": 1,
        # R3：source 不变，MCP 贡献靠按字段补空计数归因
        "filled_fields": {
            "pe_ttm": 0,
            "pb": 1,
            "ps_ttm": 1,
            "total_shares": 1,
            "float_shares": 0,
        },
        # S1：ps_ttm 补写标的记录在案，影子抽样据此排除（防自比对）
        "ps_ttm_filled_symbols": ["600633"],
    }
    assert set(rows) == {"600633"}
    # 已有 pe_ttm 保留雪球值；缺失的 pb/ps_ttm 由 MCP 补齐
    assert rows["600633"]["pe_ttm"] == 30.0
    assert rows["600633"]["pb"] == 3.0
    assert rows["600633"]["ps_ttm"] == 2.5
    assert rows["600633"]["total_shares"] == 1_000_000.0
    assert rows["600633"]["source"] == "xueqiu_screener"

    # P3 回归：重跑同一批（字段已全非空）不得再计 updated，
    # 否则跨轮合并会把匹配行数虚增成"更新"次数
    rerun = store.upsert_valuation_rows(
        _TRADE_DATE,
        [
            {
                "symbol": "600633",
                "pe_ratio": 99.0,
                "pb_ratio": 3.0,
                "ps_ratio": 2.5,
                "capitalization": 100.0,
            }
        ],
        db=mirror_db,
    )
    assert rerun["updated"] == 0
    assert rerun["filled_fields"]["ps_ttm"] == 0
    assert rerun["ps_ttm_filled_symbols"] == []


def test_persist_valuation_fill_merges_across_retries(
    monkeypatch: pytest.MonkeyPatch,
):
    """T1 回归：宽窗重试后一轮补空为零，不得覆盖清空当晚已积累的证据。"""
    import app.services.data.cache as cache_mod

    class _FakeCache:
        def __init__(self) -> None:
            self.store: dict[str, Any] = {}

        def get_static(self, key, ttl):
            return self.store.get(key)

        def put_static(self, key, value):
            self.store[key] = value

    fake = _FakeCache()
    monkeypatch.setattr(cache_mod, "get_market_cache", lambda: fake)

    # 首轮：补空 2 个 ps_ttm
    StockDBMcpMirrorService._persist_valuation_fill(
        _TRADE_DATE, {"ps_ttm": 2, "pb": 1}, ["000001", "600519"], 3
    )
    # 次轮重试：字段已非空，本轮全为零
    StockDBMcpMirrorService._persist_valuation_fill(_TRADE_DATE, {}, [], 0)

    entry = fake.store[f"stockdb_mcp_valuation_fill:{_TRADE_DATE.isoformat()}"]
    assert entry["filled_fields"] == {"ps_ttm": 2, "pb": 1}
    assert entry["ps_ttm_filled_symbols"] == ["000001", "600519"]
    assert entry["updated"] == 3

    # 第三轮补到新增标的：并集 + 累计
    StockDBMcpMirrorService._persist_valuation_fill(
        _TRADE_DATE, {"ps_ttm": 1}, ["000002"], 1
    )
    entry = fake.store[f"stockdb_mcp_valuation_fill:{_TRADE_DATE.isoformat()}"]
    assert entry["filled_fields"]["ps_ttm"] == 3
    assert entry["ps_ttm_filled_symbols"] == ["000001", "000002", "600519"]


# ---------------------------------------------------------------------------
# 批任务编排
# ---------------------------------------------------------------------------


class _FakeProvider:
    def __init__(self, **responses: Any) -> None:
        self._responses = responses
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _resolve(self, key: str, *args: Any) -> ProviderResult:
        self.calls.append((key, args))
        value = self._responses.get(key)
        if callable(value):
            return value(*args)
        if value is None:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE, degrade_reason=f"{key} 未配置"
            )
        return value

    def get_money_flow(self, symbol, start, end):
        return self._resolve("money_flow", symbol, start, end)

    def get_all_securities(self, types=None):
        return self._resolve("all_securities", types)

    def get_security_info(self, symbol):
        return self._resolve("security_info", symbol)

    def get_billboard_list(self, start, end):
        return self._resolve("billboard", start, end)

    def get_valuation_fundamentals(self, symbols, trade_date):
        return self._resolve("valuation", tuple(symbols), trade_date)

    def get_index_weights(self, index_code, trade_date):
        return self._resolve("index_weights", index_code, trade_date)

    def get_index_stocks(self, index_code, trade_date):
        return self._resolve("index_stocks", index_code, trade_date)


def _ok(data: Any) -> ProviderResult:
    return ProviderResult(status=ProviderStatus.OK, data=data, query_info={})


def test_mirror_money_flow_writes_rows(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    _patch_pool(monkeypatch, ["000001"])
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    provider = _FakeProvider(
        money_flow=lambda *_: _ok(
            [{"date": "2026-07-30", "net_amount_main": 500.0, "net_pct_main": 2.0}]
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["status"] == "ok"
    assert summary["ok"] == 1
    assert summary["rows_written"] == 1
    assert summary["resolve_rate"] == 1.0
    assert summary["retryable"] is False


def test_mirror_money_flow_skips_already_mirrored_symbols(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """宽窗重试增量：已镜像（checkpoint completed）标的不再重复调用。"""
    _patch_pool(monkeypatch, ["000001", "000002"])
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    # 去重机制为 checkpoint（plan §7.3）：000001 已 completed，本轮不得再调用
    store.upsert_task_checkpoint(
        "money_flow", "000001", _TRADE_DATE, status="completed", db=mirror_db
    )
    provider = _FakeProvider(
        money_flow=lambda *_: _ok([{"date": "2026-07-30", "net_amount_main": 2.0}])
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["already_done"] == 1
    assert summary["attempted"] == 1
    assert [call[1][0] for call in provider.calls] == ["000002"]
    assert summary["resolve_rate"] == 1.0


def test_mirror_money_flow_resolve_rate_ignores_out_of_pool_symbols(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """M1 回归：池外已镜像 checkpoint 不得抬高 resolve_rate 导致提前停止重试。"""
    _patch_pool(monkeypatch, ["000001", "000002"])
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    # 池外标的（如上一轮候选池成员）已镜像：其当日 completed checkpoint 仍在
    store.upsert_task_checkpoint(
        "money_flow", "600000", _TRADE_DATE, status="completed", db=mirror_db
    )
    provider = _FakeProvider(
        money_flow=lambda *_: ProviderResult(
            status=ProviderStatus.ERROR, query_info={}, error_message="boom"
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["already_done"] == 1  # 池外 checkpoint 可观测但
    assert summary["resolve_rate"] == 0.0  # 不计入 resolved（池内口径）
    assert summary["retryable"] is True


def test_mirror_money_flow_historical_only_rows_stay_retryable(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """R2 回归：只返回历史行（上游当日未出数）不算 resolved，保留整夜重试。"""
    _patch_pool(monkeypatch, ["000001"])
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    provider = _FakeProvider(
        money_flow=lambda *_: _ok([{"date": "2026-07-28", "net_amount_main": 100.0}])
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["ok"] == 0
    assert summary["stale_only"] == 1
    assert summary["rows_written"] == 1  # 历史行仍然落库
    assert summary["resolve_rate"] == 0.0
    assert summary["retryable"] is True


def test_mirror_money_flow_all_empty_responses_stay_retryable(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """S2 回归：上游异常返回全空（MISSING）时不得把 resolve_rate 拉满后停跑。"""
    pool = [f"{i:06d}" for i in range(1, 13)]  # 12 个样本 ≥ 异常判定门槛
    _patch_pool(monkeypatch, list(pool))
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    provider = _FakeProvider(
        money_flow=lambda *_: ProviderResult(
            status=ProviderStatus.MISSING_DATA, query_info={}
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["missing"] == 12
    assert summary["resolve_rate"] == 1.0  # 名义上全 resolved
    assert summary["empty_anomaly"] is True  # 但被判定为上游未出数
    assert summary["retryable"] is True


def test_mirror_money_flow_small_missing_remnant_counts_resolved(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """小样本残余（<10）的 MISSING 视为停牌/新股，正常 resolved 不再重试。"""
    _patch_pool(monkeypatch, ["000001", "000002"])
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    # 000001 已镜像（checkpoint completed）→ 本轮只处理 000002
    store.upsert_task_checkpoint(
        "money_flow", "000001", _TRADE_DATE, status="completed", db=mirror_db
    )
    provider = _FakeProvider(
        money_flow=lambda *_: ProviderResult(
            status=ProviderStatus.MISSING_DATA, query_info={}
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["missing"] == 1
    assert summary["empty_anomaly"] is False
    assert summary["retryable"] is False


def test_mirror_money_flow_never_scans_full_market(monkeypatch: pytest.MonkeyPatch):
    """候选池缺失时必须跳过（plan §4.8 禁止全市场逐票扫描），不得回落全量。"""
    _patch_pool(monkeypatch, [])
    provider = _FakeProvider()

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["status"] == "skipped"
    assert summary["retryable"] is True
    assert provider.calls == []


def test_mirror_money_flow_stops_on_circuit_open(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    _patch_pool(monkeypatch, ["000001", "000002", "000003"])
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    provider = _FakeProvider(
        money_flow=lambda *_: ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            query_info={"circuit_open": True, "failure_domain": "money_flow"},
            degrade_reason="MCP 熔断冷却中",
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert summary["circuit_or_budget_stop"] is True
    assert summary["retryable"] is True
    # 熔断后立刻停止，不继续逐票打点
    assert len(provider.calls) == 1
    assert summary["pending_count"] == 3
    assert summary["actual_attempted"] == 1
    assert summary["attempted"] == 1
    assert summary["stop_reason"] == "circuit_open"


def test_mirror_money_flow_stops_on_first_policy_denied(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """§13.3.2：N 个 pending 中首个 policy_denied 时调用数=1，未调用不写 checkpoint。"""
    symbols = [f"{i:06d}" for i in range(1, 6)]
    _patch_pool(monkeypatch, symbols)
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    provider = _FakeProvider(
        money_flow=lambda *_: ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={
                "policy_denied": True,
                "domain_blocked": True,
                "failure_domain": "money_flow",
                "cooldown_reason": "policy_denied",
            },
            error_message="Request denied by policy",
            degrade_reason="MCP 策略拒绝",
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_money_flow(_TRADE_DATE)

    assert len(provider.calls) == 1
    assert summary["pending_count"] == 5
    assert summary["actual_attempted"] == summary["attempted"] == 1
    assert summary["stop_reason"] == "policy_denied"
    assert summary["stop_failure_domain"] == "money_flow"
    assert summary["failed"] == 1
    ckpts = store.load_task_checkpoints(
        dimension="money_flow", data_date=_TRADE_DATE, db=mirror_db
    )
    # 仅已调用 1 票写 retryable_failed；attempt_count 与 actual_attempted 一致
    assert len(ckpts) == 1
    assert ckpts[0]["status"] == "retryable_failed"
    assert ckpts[0]["last_error_type"] == "policy_denied"
    assert ckpts[0]["attempt_count"] == 1


def test_checkpoint_attempt_and_payload_meta_roundtrip(mirror_db: Session):
    """P0：attempt_count 首次为 1；payload_meta 写入读回为 dict（ORM DDL / SQLite）。"""
    meta = {"missing_after": 3, "securities": 12}
    store.upsert_task_checkpoint(
        "listed_date",
        "all",
        _TRADE_DATE,
        status="retryable_failed",
        last_error_type="policy_denied",
        last_error_message="denied",
        payload_meta=meta,
        db=mirror_db,
    )
    row = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert row is not None
    assert row["attempt_count"] == 1
    assert row["payload_meta"] == meta
    assert isinstance(row["payload_meta"], dict)

    store.upsert_task_checkpoint(
        "listed_date",
        "all",
        _TRADE_DATE,
        status="retryable_failed",
        last_error_type="policy_denied",
        last_error_message="denied again",
        payload_meta={"missing_after": 2},
        db=mirror_db,
    )
    row2 = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert row2 is not None
    assert row2["attempt_count"] == 2
    assert row2["payload_meta"]["missing_after"] == 2


def test_checkpoint_attempt_zero_does_not_refresh_last_attempt_at(mirror_db: Session):
    store.upsert_task_checkpoint(
        "listed_date",
        "all",
        _TRADE_DATE,
        status="retryable_failed",
        attempt_count=1,
        last_error_type="tmp",
        db=mirror_db,
    )
    first = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert first is not None
    assert first["attempt_count"] == 1
    assert first["last_attempt_at"] is not None
    stamped = first["last_attempt_at"]

    store.upsert_task_checkpoint(
        "listed_date",
        "all",
        _TRADE_DATE,
        status="completed",
        attempt_count=0,
        rows_written=0,
        db=mirror_db,
    )
    second = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert second is not None
    assert second["attempt_count"] == 1  # +0
    assert second["last_attempt_at"] == stamped  # 未刷新


def test_mirror_listed_dates_fallback_policy_is_retryable(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """P0：fallback 首票 policy 不得写 completed；attempt_count==actual_attempted。"""
    mirror_db.execute(
        text(
            "INSERT INTO security_instruments (symbol, listed_date) "
            "VALUES ('600633', NULL), ('600000', NULL)"
        )
    )
    mirror_db.commit()
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_listed_date_enabled", True)

    def _all_securities():
        return _ok(
            [
                {"code": "600633.XSHG", "start_date": "1993-03-04"},
                # 600000 不在全量结果中 → 触发 fallback
            ]
        )

    def _security_info(symbol):
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={
                "policy_denied": True,
                "domain_blocked": True,
                "failure_domain": "metadata",
            },
            error_message="Request denied by policy",
            degrade_reason="MCP 策略拒绝",
        )

    provider = _FakeProvider(
        all_securities=lambda *_: _all_securities(),
        security_info=_security_info,
    )
    summary = StockDBMcpMirrorService(provider=provider).mirror_listed_dates(
        _TRADE_DATE
    )
    assert summary["stop_reason"] == "policy_denied"
    assert summary["retryable"] is True
    assert summary["actual_attempted"] == 2  # all_securities + fallback
    ckpt = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert ckpt is not None
    assert ckpt["status"] == "retryable_failed"
    assert ckpt["status"] != "completed"
    assert ckpt["attempt_count"] == summary["actual_attempted"] == 2
    # 再跑应仍尝试，不因 completed 永久跳过
    summary2 = StockDBMcpMirrorService(provider=provider).mirror_listed_dates(
        _TRADE_DATE
    )
    assert summary2.get("status") != "skipped" or summary2.get("checkpoint") != "completed"
    assert summary2.get("stop_reason") == "policy_denied" or summary2.get(
        "retryable"
    )
    ckpt2 = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert ckpt2 is not None
    # 第二轮再 +2 → 累计 4
    assert ckpt2["attempt_count"] == 4


def test_mirror_listed_dates_ordinary_error_is_retryable(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """fallback 普通 ERROR(503) 不得 completed。"""
    mirror_db.execute(
        text(
            "INSERT INTO security_instruments (symbol, listed_date) "
            "VALUES ('600633', NULL), ('600000', NULL)"
        )
    )
    mirror_db.commit()
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_listed_date_enabled", True)

    def _security_info(_symbol):
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={"failure_domain": "metadata"},
            error_message="MCP 服务端错误 HTTP 503",
            degrade_reason="503",
        )

    provider = _FakeProvider(
        all_securities=lambda *_: _ok(
            [{"code": "600633.XSHG", "start_date": "1993-03-04"}]
        ),
        security_info=_security_info,
    )
    summary = StockDBMcpMirrorService(provider=provider).mirror_listed_dates(
        _TRADE_DATE
    )
    assert summary["status"] == "degraded"
    assert summary["retryable"] is True
    assert summary["fallback_errors"] >= 1
    assert summary["missing_after"] >= 1
    ckpt = store.get_task_checkpoint("listed_date", "all", _TRADE_DATE, db=mirror_db)
    assert ckpt is not None
    assert ckpt["status"] == "retryable_failed"
    # 第二轮仍会重试，不会 skipped
    summary2 = StockDBMcpMirrorService(provider=provider).mirror_listed_dates(
        _TRADE_DATE
    )
    assert summary2.get("checkpoint") != "completed"
    assert summary2.get("status") != "skipped" or "已完成" not in str(
        summary2.get("reason")
    )


def test_mirror_index_weights_error_not_completed(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """weights 普通 ERROR 后即便成分成功也不得 completed；第二轮仍会调用。"""
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_codes", "000300")
    calls = {"w": 0, "s": 0}

    def _weights(*_a):
        calls["w"] += 1
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={"failure_domain": "index"},
            error_message="HTTP 503",
        )

    def _stocks(*_a):
        calls["s"] += 1
        if calls["s"] % 2 == 1:
            return _ok(["600519", "000001"])
        return _ok(["600519"])

    provider = _FakeProvider(index_weights=_weights, index_stocks=_stocks)
    summary = StockDBMcpMirrorService(provider=provider).mirror_index(_TRADE_DATE)
    assert summary["retryable"] is True
    month_end = StockDBMcpMirrorService._previous_month_end(_TRADE_DATE)
    ck = store.get_task_checkpoint("index", "000300", month_end, db=mirror_db)
    assert ck is not None
    assert ck["status"] == "retryable_failed"
    # 第二轮必须再次远程（不得因 completed 跳过）
    w1 = calls["w"]
    StockDBMcpMirrorService(provider=provider).mirror_index(_TRADE_DATE)
    assert calls["w"] > w1


def test_mirror_index_policy_writes_attempted_scope_only(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """index 首票 policy：已调用 scope 写 attempt；未调用不建记录。"""
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_codes", "000300,000905")

    call_n = {"n": 0}

    def _weights(code, d):
        call_n["n"] += 1
        return ProviderResult(
            status=ProviderStatus.ERROR,
            query_info={
                "policy_denied": True,
                "domain_blocked": True,
                "failure_domain": "index",
            },
            error_message="Request denied by policy",
            degrade_reason="MCP 策略拒绝",
        )

    provider = _FakeProvider(index_weights=_weights)
    summary = StockDBMcpMirrorService(provider=provider).mirror_index(_TRADE_DATE)
    assert summary["stop_reason"] == "policy_denied"
    assert summary["actual_attempted"] == 1
    assert summary["pending_count"] == 2
    # 月末日期
    month_end = StockDBMcpMirrorService._previous_month_end(_TRADE_DATE)
    ck_called = store.get_task_checkpoint("index", "000300", month_end, db=mirror_db)
    ck_uncalled = store.get_task_checkpoint("index", "000905", month_end, db=mirror_db)
    assert ck_called is not None
    assert ck_called["status"] == "retryable_failed"
    assert ck_called["attempt_count"] == 1
    assert ck_uncalled is None


def test_mirror_index_completed_attempt_count_is_three(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """成功路径 weights+current+previous=3 次 → attempt_count=3。"""
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_codes", "000300")
    stocks_calls = {"n": 0}

    def _stocks(_code, _d):
        stocks_calls["n"] += 1
        if stocks_calls["n"] == 1:
            return _ok(["600519", "000001"])  # current
        return _ok(["600519"])  # previous

    provider = _FakeProvider(
        index_weights=lambda *_: _ok([{"symbol": "600519", "weight": 1.0}]),
        index_stocks=_stocks,
    )
    summary = StockDBMcpMirrorService(provider=provider).mirror_index(_TRADE_DATE)
    assert summary["actual_attempted"] == 3
    month_end = StockDBMcpMirrorService._previous_month_end(_TRADE_DATE)
    ck = store.get_task_checkpoint("index", "000300", month_end, db=mirror_db)
    assert ck is not None
    assert ck["status"] == "completed"
    assert ck["attempt_count"] == summary["actual_attempted"] == 3


def test_mirror_valuation_attempt_count_matches_chunks(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """valuation 多 chunk 调用后 aggregate attempt_count==actual_attempted。"""
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_valuation_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_valuation_max_lag_days", 30)
    # lag 短路：直接认为目标日新鲜
    monkeypatch.setattr(store, "trade_day_lag", lambda *a, **k: 0)
    symbols = [f"{i:06d}" for i in range(1, 101)]  # 2 chunks of 50
    for s in symbols:
        mirror_db.execute(
            text(
                """
                INSERT INTO daily_basic_snapshots
                    (symbol, trade_date, pe_ttm, pb, ps_ttm, source, fetched_at)
                VALUES (:s, :d, 10.0, NULL, NULL, 'test', CURRENT_TIMESTAMP)
                """
            ),
            {"s": s, "d": _TRADE_DATE},
        )
    mirror_db.commit()
    monkeypatch.setattr(
        StockDBMcpMirrorService,
        "_candidate_pool_symbols",
        staticmethod(lambda: (symbols, "test")),
    )

    def _val(chunk, d):
        return _ok([{"symbol": chunk[0], "ps_ratio": 1.0}])

    provider = _FakeProvider(valuation=_val)
    summary = StockDBMcpMirrorService(provider=provider).mirror_valuation(_TRADE_DATE)
    assert summary.get("status") != "skipped", summary
    assert summary["actual_attempted"] == 2
    ck = store.get_task_checkpoint("valuation", "all", _TRADE_DATE, db=mirror_db)
    assert ck is not None
    assert ck["attempt_count"] == summary["actual_attempted"] == 2


def test_run_daily_mirror_order_index_first(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """§13.3.2 T6：调度顺序 index → listed_date → billboard → valuation → money_flow。"""
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    for flag in (
        "stockdb_mcp_index_enabled",
        "stockdb_mcp_listed_date_enabled",
        "stockdb_mcp_billboard_enabled",
        "stockdb_mcp_valuation_enabled",
        "stockdb_mcp_money_flow_enabled",
    ):
        monkeypatch.setattr(settings, flag, True)

    order: list[str] = []

    def _track(name):
        def _runner(*_a, **_k):
            order.append(name)
            return {"status": "ok", "retryable": False}

        return _runner

    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_index", lambda self, d: _track("index")()
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService,
        "mirror_listed_dates",
        lambda self, d: _track("listed_date")(),
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_billboard", lambda self, d: _track("billboard")()
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_valuation", lambda self, d: _track("valuation")()
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService,
        "mirror_money_flow",
        lambda self, d: _track("money_flow")(),
    )

    summary = StockDBMcpMirrorService(provider=_FakeProvider()).run_daily_mirror(
        _TRADE_DATE
    )
    assert order == [
        "index",
        "listed_date",
        "billboard",
        "valuation",
        "money_flow",
    ]
    assert list(summary["steps"].keys()) == order


def test_run_daily_mirror_policy_on_one_step_does_not_skip_others(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """一个 domain policy_denied 不阻止后续独立步骤。"""
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    for flag in (
        "stockdb_mcp_index_enabled",
        "stockdb_mcp_listed_date_enabled",
        "stockdb_mcp_billboard_enabled",
        "stockdb_mcp_valuation_enabled",
        "stockdb_mcp_money_flow_enabled",
    ):
        monkeypatch.setattr(settings, flag, True)

    monkeypatch.setattr(
        StockDBMcpMirrorService,
        "mirror_index",
        lambda self, d: {
            "status": "degraded",
            "stop_reason": "policy_denied",
            "retryable": True,
        },
    )
    ran = []

    def _ok(name):
        def _runner(*_a, **_k):
            ran.append(name)
            return {"status": "ok", "retryable": False}

        return _runner

    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_listed_dates", lambda s, d: _ok("listed_date")()
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_billboard", lambda s, d: _ok("billboard")()
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_valuation", lambda s, d: _ok("valuation")()
    )
    monkeypatch.setattr(
        StockDBMcpMirrorService, "mirror_money_flow", lambda s, d: _ok("money_flow")()
    )

    summary = StockDBMcpMirrorService(provider=_FakeProvider()).run_daily_mirror(
        _TRADE_DATE
    )
    assert ran == ["listed_date", "billboard", "valuation", "money_flow"]
    assert summary["steps"]["index"]["stop_reason"] == "policy_denied"


def test_mirror_listed_dates_fills_only_gaps(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    mirror_db.execute(
        text(
            "INSERT INTO security_instruments (symbol, listed_date) "
            "VALUES ('600633', NULL), ('600000', '2000-01-01')"
        )
    )
    mirror_db.commit()
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    provider = _FakeProvider(
        all_securities=lambda *_: _ok(
            [
                {"code": "600633.XSHG", "start_date": "1993-03-04"},
                {"code": "600000.XSHG", "start_date": "1999-11-10"},
            ]
        )
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_listed_dates(
        _TRADE_DATE
    )

    assert summary["status"] == "ok"
    assert summary["missing_before"] == 1
    assert summary["updated"] == 1
    assert summary["missing_after"] == 0


def test_mirror_listed_dates_runs_once_per_session(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """同一业务夜内重复调用不得再打全量接口（宽窗重试反复全量 ≈ 批量扫描）。"""
    mirror_db.execute(
        text(
            "INSERT INTO security_instruments (symbol, listed_date) "
            "VALUES ('600633', NULL), ('999999', NULL)"
        )
    )
    mirror_db.commit()
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)
    monkeypatch.setattr(
        mirror_service_module, "mirror_session_key", lambda _now: "2026-07-30"
    )
    # 全量接口不覆盖 999999 → 留下永久空洞，兜底也补不上
    provider = _FakeProvider(
        all_securities=lambda *_: _ok(
            [{"code": "600633.XSHG", "start_date": "1993-03-04"}]
        )
    )
    service = StockDBMcpMirrorService(provider=provider)

    first = service.mirror_listed_dates(_TRADE_DATE)
    second = service.mirror_listed_dates(_TRADE_DATE)

    assert first["status"] == "ok"
    assert first["missing_after"] == 1
    assert second["status"] == "skipped"
    assert "本业务夜" in second["reason"]
    assert sum(1 for key, _ in provider.calls if key == "all_securities") == 1


def test_mirror_index_generates_rebalance_events(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_codes", "000300")
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)

    # 权重与成分都按月末取：2026-07-30 → 本月末 2026-06-30、上月末 2026-05-31
    def _stocks(index_code: str, trade_date: str) -> ProviderResult:
        if trade_date == "2026-06-30":
            return _ok(["600519", "000001"])
        return _ok(["600519", "600000"])

    provider = _FakeProvider(
        index_weights=lambda *_: _ok([{"code": "600519.XSHG", "weight": 5.0}]),
        index_stocks=lambda index_code, trade_date: _stocks(index_code, trade_date),
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_index(_TRADE_DATE)

    assert summary["status"] == "ok"
    assert summary["current_month_end"] == "2026-06-30"
    assert summary["prev_month_end"] == "2026-05-31"
    entry = summary["indexes"]["000300"]
    assert entry["weights_written"] == 1
    assert entry["adds"] == 1
    assert entry["removes"] == 1


def test_mirror_index_skips_diff_when_one_side_empty(
    monkeypatch: pytest.MonkeyPatch, mirror_db: Session
):
    """空成分列表做 diff 会产出整指数规模的虚假调仓事件，必须跳过。"""
    monkeypatch.setattr(settings, "stockdb_mcp_index_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_index_codes", "000300")
    monkeypatch.setattr(store, "SessionLocal", lambda: mirror_db)
    monkeypatch.setattr(mirror_db, "close", lambda: None)

    def _stocks(index_code: str, trade_date: str) -> ProviderResult:
        if trade_date == "2026-06-30":
            return _ok(["600519", "000001"])
        return _ok([])

    provider = _FakeProvider(
        index_weights=lambda *_: _ok([{"code": "600519.XSHG", "weight": 5.0}]),
        index_stocks=lambda index_code, trade_date: _stocks(index_code, trade_date),
    )

    summary = StockDBMcpMirrorService(provider=provider).mirror_index(_TRADE_DATE)

    entry = summary["indexes"]["000300"]
    assert "events_written" not in entry
    assert "constituents_status" in entry
    count = mirror_db.execute(
        text("SELECT COUNT(*) FROM index_constituent_events")
    ).scalar_one()
    assert count == 0


def test_run_daily_mirror_skips_when_switch_off(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stockdb_mcp_enabled", False)
    provider = _FakeProvider()

    summary = StockDBMcpMirrorService(provider=provider).run_daily_mirror(_TRADE_DATE)

    assert summary["skipped"] == "stockdb_mcp_enabled=false"
    assert summary["steps"] == {}
    assert provider.calls == []


# ---------------------------------------------------------------------------
# 宽窗调度窗口
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "moment,expected",
    [
        (datetime(2026, 7, 30, 19, 29), None),
        (datetime(2026, 7, 30, 19, 30), "2026-07-30"),
        (datetime(2026, 7, 30, 23, 59), "2026-07-30"),
        (datetime(2026, 7, 31, 0, 5), "2026-07-30"),
        (datetime(2026, 7, 31, 8, 29), "2026-07-30"),
        (datetime(2026, 7, 31, 8, 30), None),
        (datetime(2026, 7, 31, 15, 0), None),
    ],
)
def test_mirror_window_session_key(moment: datetime, expected: str | None):
    assert StockDBMcpMirrorScheduler._session_key(moment) == expected


def test_scheduler_retries_while_steps_retryable(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    class _Service:
        def run_daily_mirror(self, trade_date=None):
            calls.append("run")
            return {"retryable_steps": ["money_flow"]}

    scheduler = StockDBMcpMirrorScheduler(service=_Service())
    monkeypatch.setattr(settings, "stockdb_mcp_mirror_retry_interval_minutes", 30)

    scheduler._tick(datetime(2026, 7, 30, 19, 30))
    scheduler._tick(datetime(2026, 7, 30, 19, 45))  # 未到重试间隔
    scheduler._tick(datetime(2026, 7, 30, 20, 15))  # 到间隔，继续重试

    assert calls == ["run", "run"]
    assert scheduler._session_done == ""


def test_scheduler_marks_done_when_no_retryable_steps():
    class _Service:
        def __init__(self) -> None:
            self.runs = 0

        def run_daily_mirror(self, trade_date=None):
            self.runs += 1
            return {"retryable_steps": []}

    service = _Service()
    scheduler = StockDBMcpMirrorScheduler(service=service)

    scheduler._tick(datetime(2026, 7, 30, 19, 30))
    scheduler._tick(datetime(2026, 7, 30, 21, 30))

    assert service.runs == 1
    assert scheduler._session_done == "2026-07-30"


# ---------------------------------------------------------------------------
# 消费端接线：money_flow_loader 注入与因子降级
# ---------------------------------------------------------------------------


def test_money_flow_loader_injected_even_when_mcp_disabled(
    monkeypatch: pytest.MonkeyPatch,
):
    """一轮开关解耦：loader 恒注入（不前置 stockdb_mcp_enabled）——关闭只停镜像
    写入，不影响已落地镜像的只读消费（陈旧由 load_money_flow_latest 判 MISSING）。"""
    from app.services.strategy_runtime import _with_money_flow_loader

    monkeypatch.setattr(settings, "stockdb_mcp_enabled", False)

    extra = _with_money_flow_loader({}, "000001")

    assert callable(extra["money_flow_loader"])


def test_money_flow_loader_injected_when_enabled(monkeypatch: pytest.MonkeyPatch):
    from app.services.strategy_runtime import _with_money_flow_loader

    monkeypatch.setattr(settings, "stockdb_mcp_enabled", True)
    monkeypatch.setattr(settings, "stockdb_mcp_money_flow_enabled", True)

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
