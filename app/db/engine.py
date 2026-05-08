from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings


def _build_engine():
    database_url = settings.resolved_database_url
    engine_kwargs = {
        "echo": settings.database_echo,
        "pool_pre_ping": True,
        "pool_size": settings.database_pool_size,
        "max_overflow": settings.database_max_overflow,
        "pool_timeout": settings.database_pool_timeout,
        "pool_recycle": settings.database_pool_recycle,
        "connect_args": {
            "connect_timeout": settings.database_connect_timeout,
        },
    }
    return create_engine(database_url, **engine_kwargs)


engine = _build_engine()


class Base(DeclarativeBase):
    pass


SessionLocal = sessionmaker(bind=engine)


def get_db_session() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """初始化默认 TimescaleDB 表结构。"""
    # 导入模型以触发 mapper 注册
    import app.db.models  # noqa: F401

    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))

    Base.metadata.create_all(bind=engine)

    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE strategy_groups ADD COLUMN IF NOT EXISTS weight_mode VARCHAR(32) NOT NULL DEFAULT 'triggered_relative'"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE strategy_group_members ADD COLUMN IF NOT EXISTS params_override JSONB NOT NULL DEFAULT '{}'::jsonb"
            )
        )
        conn.execute(
            text(
                "SELECT create_hypertable('paper_daily_snapshots', 'time', if_not_exists => TRUE)"
            )
        )
        conn.execute(
            text(
                "SELECT create_hypertable('minute_bars', 'bar_time', if_not_exists => TRUE)"
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS daily_bars (
                    symbol VARCHAR(16) NOT NULL,
                    trade_date DATE NOT NULL,
                    open DOUBLE PRECISION NULL,
                    high DOUBLE PRECISION NULL,
                    low DOUBLE PRECISION NULL,
                    close DOUBLE PRECISION NULL,
                    volume BIGINT NULL,
                    amount DOUBLE PRECISION NULL,
                    turnover_rate DOUBLE PRECISION NULL,
                    amplitude DOUBLE PRECISION NULL,
                    pct_change DOUBLE PRECISION NULL,
                    change DOUBLE PRECISION NULL,
                    cached_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (symbol, trade_date)
                )
                """
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_daily_bars_trade_date ON daily_bars (trade_date)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_daily_bars_symbol_trade_date_desc ON daily_bars (symbol, trade_date DESC)"
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS security_instruments (
                    symbol VARCHAR(16) NOT NULL PRIMARY KEY,
                    name VARCHAR(128) NULL,
                    exchange VARCHAR(16) NULL,
                    board VARCHAR(32) NULL,
                    listed_date VARCHAR(16) NULL,
                    total_shares DOUBLE PRECISION NULL,
                    float_shares DOUBLE PRECISION NULL,
                    source VARCHAR(32) NULL,
                    cached_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                "ALTER TABLE security_instruments ADD COLUMN IF NOT EXISTS total_shares DOUBLE PRECISION NULL"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE security_instruments ADD COLUMN IF NOT EXISTS float_shares DOUBLE PRECISION NULL"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_security_instruments_board ON security_instruments (board)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_security_instruments_listed_date ON security_instruments (listed_date)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE strategy_group_candidate_snapshot ADD COLUMN IF NOT EXISTS selection_filter_hash VARCHAR(64) NULL"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_sgcs_group_date_filter_hash ON strategy_group_candidate_snapshot (group_id, trade_date, selection_filter_hash)"
            )
        )
        # 任务 #6 - A：策略归因明细表（idempotent；旧库无需手动迁移）
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS paper_trade_attribution (
                    id SERIAL PRIMARY KEY,
                    trade_id INTEGER NOT NULL REFERENCES paper_trades_v2(id),
                    session_id INTEGER NOT NULL REFERENCES paper_trading_sessions(id),
                    strategy_code VARCHAR(128) NOT NULL,
                    weight DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    gross_pnl_share DOUBLE PRECISION NULL,
                    net_pnl_share DOUBLE PRECISION NULL,
                    attribution_method VARCHAR(32) NOT NULL DEFAULT 'score_weighted',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_pta_trade_strategy "
                "ON paper_trade_attribution (trade_id, strategy_code)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_pta_session_strategy "
                "ON paper_trade_attribution (session_id, strategy_code)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_pta_trade_id "
                "ON paper_trade_attribution (trade_id)"
            )
        )
