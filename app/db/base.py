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


_STRATEGY_SCOPE_GLOBAL_KEY = "__global__"


def _sqlite_table_columns(connection, table_name: str) -> set[str]:
    return {
        row[1]
        for row in connection.exec_driver_sql(
            f"PRAGMA table_info({table_name})"
        ).fetchall()
    }


def _sqlite_table_exists(connection, table_name: str) -> bool:
    row = connection.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _sqlite_add_column_if_missing(
    connection,
    *,
    table_name: str,
    column_name: str,
    ddl: str,
) -> None:
    columns = _sqlite_table_columns(connection, table_name)
    if columns and column_name not in columns:
        connection.exec_driver_sql(ddl)


def _ensure_paper_trade_schema(connection) -> None:
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_trades",
        column_name="operation_profile",
        ddl=(
            "ALTER TABLE paper_trades "
            "ADD COLUMN operation_profile VARCHAR(128)"
        ),
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_trades",
        column_name="strategy_family",
        ddl="ALTER TABLE paper_trades ADD COLUMN strategy_family VARCHAR(128)",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_trades",
        column_name="strategy_template",
        ddl="ALTER TABLE paper_trades ADD COLUMN strategy_template VARCHAR(128)",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_trades",
        column_name="expected_edge_bps",
        ddl="ALTER TABLE paper_trades ADD COLUMN expected_edge_bps FLOAT",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_trades",
        column_name="strategy_confidence",
        ddl="ALTER TABLE paper_trades ADD COLUMN strategy_confidence FLOAT",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_trades",
        column_name="strategy_rationale",
        ddl="ALTER TABLE paper_trades ADD COLUMN strategy_rationale VARCHAR(512)",
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_paper_trades_operation_profile "
        "ON paper_trades(operation_profile)"
    )


def _ensure_paper_portfolio_snapshot_schema(connection) -> None:
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_portfolio_snapshots",
        column_name="asof_ts",
        ddl=(
            "ALTER TABLE paper_portfolio_snapshots "
            "ADD COLUMN asof_ts DATETIME"
        ),
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="paper_portfolio_snapshots",
        column_name="timeline_seq",
        ddl=(
            "ALTER TABLE paper_portfolio_snapshots "
            "ADD COLUMN timeline_seq INTEGER"
        ),
    )
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_paper_portfolio_snapshots_timeline_seq "
        "ON paper_portfolio_snapshots(timeline_seq)"
    )
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_paper_portfolio_snapshots_asof_timeline_seq "
        "ON paper_portfolio_snapshots(asof_ts, timeline_seq)"
    )


def _ensure_strategy_scope_schema(connection) -> None:
    strategy_tables = (
        "strategy_parameter_sets",
        "strategy_data_requirements",
        "strategy_extension_bindings",
    )
    for table_name in strategy_tables:
        if not _sqlite_table_exists(connection, table_name):
            continue

        connection.exec_driver_sql(
            f"UPDATE {table_name} "
            "SET scope_key = NULL "
            "WHERE scope_key IS NOT NULL AND TRIM(scope_key) = ''"
        )
        connection.exec_driver_sql(
            f"UPDATE {table_name} "
            "SET scope_key = ? "
            "WHERE scope_level = 'global' AND scope_key IS NULL",
            (_STRATEGY_SCOPE_GLOBAL_KEY,),
        )

    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_strategy_parameter_sets_scope_key_normalized "
        "ON strategy_parameter_sets(" 
        "strategy_version_id, scope_level, ifnull(scope_key, '__null__'), param_key)"
    )
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_strategy_data_requirements_scope_key_normalized "
        "ON strategy_data_requirements(" 
        "strategy_version_id, requirement_key, scope_level, ifnull(scope_key, '__null__'))"
    )
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_strategy_extension_bindings_scope_key_normalized "
        "ON strategy_extension_bindings(" 
        "strategy_version_id, extension_point, scope_level, ifnull(scope_key, '__null__'))"
    )


def _ensure_manual_review_schema(connection) -> None:
    if not _sqlite_table_exists(connection, "manual_review_tasks"):
        return

    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_manual_review_tasks_final_decision_id "
        "ON manual_review_tasks(final_decision_id)"
    )


def _ensure_execution_schema(connection) -> None:
    if _sqlite_table_exists(connection, "execution_intents"):
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_execution_intents_idempotency_key "
            "ON execution_intents(idempotency_key)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_execution_intents_orchestration_status "
            "ON execution_intents(orchestration_run_id, intent_status)"
        )
    if _sqlite_table_exists(connection, "execution_orders"):
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_execution_orders_intent_status "
            "ON execution_orders(execution_intent_id, order_status)"
        )
    if _sqlite_table_exists(connection, "execution_fills"):
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_execution_fills_order_fill_ts "
            "ON execution_fills(execution_order_id, fill_ts)"
        )
    if _sqlite_table_exists(connection, "execution_control_rules"):
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_execution_control_rules_scope_type_status "
            "ON execution_control_rules(scope_level, scope_key, rule_type, status)"
        )


def _ensure_simulator_trading_mode_schema(connection) -> None:
    if not _sqlite_table_exists(connection, "broker_simulator_configs"):
        return
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_configs",
        column_name="trading_mode",
        ddl="ALTER TABLE broker_simulator_configs ADD COLUMN trading_mode VARCHAR(16) NOT NULL DEFAULT 'manual'",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_configs",
        column_name="auto_max_amount",
        ddl="ALTER TABLE broker_simulator_configs ADD COLUMN auto_max_amount FLOAT",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_configs",
        column_name="auto_max_daily_trades",
        ddl="ALTER TABLE broker_simulator_configs ADD COLUMN auto_max_daily_trades INTEGER",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_configs",
        column_name="auto_max_position_pct",
        ddl="ALTER TABLE broker_simulator_configs ADD COLUMN auto_max_position_pct FLOAT",
    )

    if not _sqlite_table_exists(connection, "broker_simulator_orders"):
        return
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_orders",
        column_name="strategy_id",
        ddl="ALTER TABLE broker_simulator_orders ADD COLUMN strategy_id INTEGER",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_orders",
        column_name="trigger_event_type",
        ddl="ALTER TABLE broker_simulator_orders ADD COLUMN trigger_event_type VARCHAR(64)",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_orders",
        column_name="data_source",
        ddl=(
            "ALTER TABLE broker_simulator_orders "
            "ADD COLUMN data_source VARCHAR(32) NOT NULL DEFAULT 'simulator'"
        ),
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_orders",
        column_name="raw_request",
        ddl="ALTER TABLE broker_simulator_orders ADD COLUMN raw_request JSON",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="broker_simulator_orders",
        column_name="raw_response",
        ddl="ALTER TABLE broker_simulator_orders ADD COLUMN raw_response JSON",
    )


def _ensure_strategy_core_factor_schema(connection) -> None:
    if not _sqlite_table_exists(connection, "strategy_specs"):
        return
    _sqlite_add_column_if_missing(
        connection,
        table_name="strategy_specs",
        column_name="core_factor",
        ddl="ALTER TABLE strategy_specs ADD COLUMN core_factor VARCHAR(256)",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="strategy_specs",
        column_name="expected_return_bps",
        ddl="ALTER TABLE strategy_specs ADD COLUMN expected_return_bps FLOAT",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="strategy_specs",
        column_name="dismissed_suggestions",
        ddl="ALTER TABLE strategy_specs ADD COLUMN dismissed_suggestions JSON",
    )


def _ensure_backtest_run_schema(connection) -> None:
    if not _sqlite_table_exists(connection, "backtest_runs"):
        return
    _sqlite_add_column_if_missing(
        connection,
        table_name="backtest_runs",
        column_name="slippage_bps",
        ddl="ALTER TABLE backtest_runs ADD COLUMN slippage_bps FLOAT",
    )
    _sqlite_add_column_if_missing(
        connection,
        table_name="backtest_runs",
        column_name="version_id",
        ddl="ALTER TABLE backtest_runs ADD COLUMN version_id INTEGER",
    )


def ensure_runtime_schema() -> None:
    if engine.url.get_backend_name() != "sqlite":
        return

    with engine.begin() as connection:
        _ensure_paper_trade_schema(connection)
        _ensure_paper_portfolio_snapshot_schema(connection)
        _ensure_strategy_scope_schema(connection)
        _ensure_manual_review_schema(connection)
        _ensure_execution_schema(connection)
        _ensure_simulator_trading_mode_schema(connection)
        _ensure_strategy_core_factor_schema(connection)
        _ensure_backtest_run_schema(connection)
