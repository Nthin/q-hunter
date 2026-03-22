from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import PROJECT_ROOT, settings


def _build_engine():
    database_url = settings.database_url
    if database_url.startswith("sqlite"):
        (PROJECT_ROOT / "data").mkdir(parents=True, exist_ok=True)
        return create_engine(
            database_url,
            connect_args={"check_same_thread": False},
        )

    return create_engine(database_url)


engine = _build_engine()


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
    if engine.url.get_backend_name() != "sqlite":
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


class Base(DeclarativeBase):
    pass


SessionLocal = sessionmaker(bind=engine)


def ensure_runtime_schema() -> None:
    if engine.url.get_backend_name() != "sqlite":
        return

    with engine.begin() as connection:
        trade_columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(paper_trades)"
            ).fetchall()
        }
        if trade_columns and "operation_profile" not in trade_columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_trades ADD COLUMN operation_profile VARCHAR(128)"
            )
        if trade_columns and "strategy_family" not in trade_columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_trades ADD COLUMN strategy_family VARCHAR(128)"
            )
        if trade_columns and "strategy_template" not in trade_columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_trades ADD COLUMN strategy_template VARCHAR(128)"
            )
        if trade_columns and "expected_edge_bps" not in trade_columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_trades ADD COLUMN expected_edge_bps FLOAT"
            )
        if trade_columns and "strategy_confidence" not in trade_columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_trades ADD COLUMN strategy_confidence FLOAT"
            )
        if trade_columns and "strategy_rationale" not in trade_columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_trades ADD COLUMN strategy_rationale VARCHAR(512)"
            )
        if trade_columns:
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS "
                "ix_paper_trades_operation_profile "
                "ON paper_trades(operation_profile)"
            )

        columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(paper_portfolio_snapshots)"
            ).fetchall()
        }
        if columns and "asof_ts" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_portfolio_snapshots ADD COLUMN asof_ts DATETIME"
            )
        if columns and "timeline_seq" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE paper_portfolio_snapshots ADD COLUMN timeline_seq INTEGER"
            )
        if columns:
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "ux_paper_portfolio_snapshots_timeline_seq "
                "ON paper_portfolio_snapshots(timeline_seq)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS "
                "ix_paper_portfolio_snapshots_asof_timeline_seq "
                "ON paper_portfolio_snapshots(asof_ts, timeline_seq)"
            )
