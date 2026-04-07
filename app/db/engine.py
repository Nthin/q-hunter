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
                "SELECT create_hypertable('backtest_daily_snapshots', 'time', if_not_exists => TRUE)"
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
