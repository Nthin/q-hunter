import logging
import time
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import settings

logger = logging.getLogger("app.db")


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


def _wait_for_db_ready(
    *, max_attempts: int = 15, delay_seconds: float = 2.0
) -> None:
    """容器同启时等待 PostgreSQL 就绪，避免瞬时 Connection refused 直接崩溃退出。"""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            if attempt > 1:
                logger.info("数据库连接在第 %d/%d 次重试后就绪", attempt, attempts)
            return
        except OperationalError as exc:
            if attempt >= attempts:
                raise
            logger.warning(
                "数据库尚未就绪，%.1fs 后重试 (%d/%d): %s",
                delay_seconds,
                attempt,
                attempts,
                exc,
            )
            time.sleep(delay_seconds)


def init_db() -> None:
    """初始化默认 TimescaleDB 表结构。"""
    _wait_for_db_ready()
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
                "ALTER TABLE strategy_group_members ADD COLUMN IF NOT EXISTS mutex_group VARCHAR(64) NULL"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE strategy_groups ALTER COLUMN member_signature TYPE VARCHAR(256)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE strategy_groups ALTER COLUMN max_position_pct DROP NOT NULL"
            )
        )
        conn.execute(
            text(
                "SELECT create_hypertable('paper_daily_snapshots', 'time', if_not_exists => TRUE)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_pds_trade_date ON paper_daily_snapshots (trade_date)"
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
        # Profit Sweep Phase 1：账户台账 / 事件 / 提现申请 + 快照投影列
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS account_sweep_ledger (
                    account_id VARCHAR(64) PRIMARY KEY,
                    status VARCHAR(16) NOT NULL DEFAULT 'disabled',
                    principal NUMERIC(18,2) NOT NULL CHECK (principal >= 0),
                    profit_high_water NUMERIC(18,2) NOT NULL CHECK (profit_high_water >= 0),
                    target_swept_high_water NUMERIC(18,2) NOT NULL DEFAULT 0
                        CHECK (target_swept_high_water >= 0),
                    swept_total NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (swept_total >= 0),
                    withdrawn_total NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (withdrawn_total >= 0),
                    reinvested_withdrawn_total NUMERIC(18,2) NOT NULL DEFAULT 0 CHECK (reinvested_withdrawn_total >= 0),
                    pending_withdrawal NUMERIC(18,2) NOT NULL DEFAULT 0
                        CHECK (pending_withdrawal >= 0),
                    pending_realization NUMERIC(18,2) NOT NULL DEFAULT 0
                        CHECK (pending_realization >= 0),
                    realization_inflight NUMERIC(18,2) NOT NULL DEFAULT 0
                        CHECK (realization_inflight >= 0),
                    realized_cash_reserved NUMERIC(18,2) NOT NULL DEFAULT 0
                        CHECK (realized_cash_reserved >= 0),
                    sweep_ratio NUMERIC(6,4) NOT NULL,
                    sweep_trigger NUMERIC(18,2) NOT NULL,
                    sweep_step NUMERIC(18,2) NOT NULL,
                    last_settled_trade_date DATE NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CHECK (withdrawn_total <= swept_total),
                    CHECK (reinvested_withdrawn_total <= withdrawn_total),
                    CHECK (pending_withdrawal <= swept_total - withdrawn_total),
                    CHECK (swept_total <= target_swept_high_water)
                )
                """
            )
        )
        conn.execute(
            text(
                "ALTER TABLE account_sweep_ledger "
                "ADD COLUMN IF NOT EXISTS reinvested_withdrawn_total NUMERIC(18,2) NOT NULL DEFAULT 0"
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    ALTER TABLE account_sweep_ledger
                        ADD CONSTRAINT chk_asl_reinvested_nonneg
                        CHECK (reinvested_withdrawn_total >= 0);
                EXCEPTION
                    WHEN duplicate_object THEN NULL;
                END $$;
                """
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    ALTER TABLE account_sweep_ledger
                        ADD CONSTRAINT chk_asl_reinvested_le_withdrawn
                        CHECK (reinvested_withdrawn_total <= withdrawn_total);
                EXCEPTION
                    WHEN duplicate_object THEN NULL;
                END $$;
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS account_sweep_events (
                    id SERIAL PRIMARY KEY,
                    event_uid VARCHAR(36) NOT NULL,
                    account_id VARCHAR(64) NOT NULL,
                    event_type VARCHAR(32) NOT NULL,
                    idempotency_key VARCHAR(128) NULL,
                    trade_date VARCHAR(16) NULL,
                    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                "ALTER TABLE account_sweep_events "
                "ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(128) NULL"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_ase_event_uid "
                "ON account_sweep_events (event_uid)"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_ase_account_idempotency_key "
                "ON account_sweep_events (account_id, idempotency_key) "
                "WHERE idempotency_key IS NOT NULL"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_ase_account_created "
                "ON account_sweep_events (account_id, created_at DESC)"
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS account_withdrawal_requests (
                    request_id VARCHAR(36) PRIMARY KEY,
                    account_id VARCHAR(64) NOT NULL,
                    amount NUMERIC(18,2) NOT NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'requested',
                    requested_cash NUMERIC(18,2) NOT NULL,
                    requested_total_assets NUMERIC(18,2) NOT NULL,
                    position_fingerprint VARCHAR(64) NOT NULL,
                    note VARCHAR(512) NULL,
                    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    resolved_at TIMESTAMPTZ NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_awr_one_active_per_account "
                "ON account_withdrawal_requests (account_id) "
                "WHERE status = 'requested'"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_awr_account_status "
                "ON account_withdrawal_requests (account_id, status)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_awr_account_created "
                "ON account_withdrawal_requests (account_id, created_at DESC)"
            )
        )
        for col in (
            "swept_profit",
            "sweep_increment",
            "trading_equity",
            "sweep_backing_gap",
            "sweep_realization_gap",
        ):
            conn.execute(
                text(
                    f"ALTER TABLE paper_daily_snapshots "
                    f"ADD COLUMN IF NOT EXISTS {col} DOUBLE PRECISION NULL"
                )
            )
        # Profit Sweep Phase 2：变现订单表（执行器默认关闭）
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS account_realization_orders (
                    id SERIAL PRIMARY KEY,
                    account_id VARCHAR(64) NOT NULL,
                    trade_date VARCHAR(16) NOT NULL,
                    symbol VARCHAR(32) NOT NULL,
                    sequence INTEGER NOT NULL DEFAULT 1,
                    client_order_id VARCHAR(160) NOT NULL,
                    status VARCHAR(32) NOT NULL DEFAULT 'pending',
                    quantity INTEGER NOT NULL DEFAULT 0,
                    filled_quantity INTEGER NOT NULL DEFAULT 0,
                    limit_price DOUBLE PRECISION NULL,
                    estimated_amount NUMERIC(18,2) NOT NULL DEFAULT 0,
                    estimated_net_proceeds NUMERIC(18,2) NOT NULL DEFAULT 0,
                    occupied_amount NUMERIC(18,2) NOT NULL DEFAULT 0,
                    bridge_order_id VARCHAR(128) NULL,
                    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
                    submitted_at TIMESTAMPTZ NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_aro_client_order_id "
                "ON account_realization_orders (client_order_id)"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_aro_account_date_symbol_seq "
                "ON account_realization_orders (account_id, trade_date, symbol, sequence)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_aro_account_status "
                "ON account_realization_orders (account_id, status)"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_aro_account_trade_date "
                "ON account_realization_orders (account_id, trade_date)"
            )
        )
        # 历史版本将 gross 复制至 net；没有全生命周期实际费用证据时，这个
        # 数值不能继续作为真实净收益。保留 gross，留下可审计的旧值和失效原因。
        conn.execute(
            text(
                """
                UPDATE paper_trades_v2
                SET
                    net_pnl = NULL,
                    extra = jsonb_set(
                        COALESCE(extra::jsonb, '{}'::jsonb),
                        '{net_pnl_contract_v2}',
                        jsonb_build_object(
                            'status', 'invalidated_missing_full_lifecycle_actual_fee',
                            'legacy_net_pnl', to_jsonb(net_pnl),
                            'invalidated_at', NOW()
                        ),
                        true
                    )::json,
                    updated_at = NOW()
                WHERE net_pnl IS NOT NULL
                  AND NOT (
                    LOWER(COALESCE(extra->>'realized_fee_coverage', '')) = 'full_lifecycle'
                    AND LOWER(COALESCE(extra->'execution_fees'->>'status', ''))
                        IN ('actual', 'confirmed_zero')
                  )
                """
            )
        )
        # 与错误 net_pnl 同源的归因份额也必须失效，保留归因维度、权重和 gross。
        conn.execute(
            text(
                """
                UPDATE paper_trade_attribution AS attribution
                SET net_pnl_share = NULL, updated_at = NOW()
                FROM paper_trades_v2 AS trade
                WHERE attribution.trade_id = trade.id
                  AND attribution.net_pnl_share IS NOT NULL
                  AND trade.net_pnl IS NULL
                  AND (trade.extra->'net_pnl_contract_v2'->>'status')
                      = 'invalidated_missing_full_lifecycle_actual_fee'
                """
            )
        )
    _migrate_billboard_row_identity()
    _migrate_livermore_users()
    _migrate_livermore_v2()


def _ensure_livermore_admin_columns(conn) -> None:
    """管理员/额度模块新增列的幂等 DDL（create_all 不会向前迁移既有表）。"""
    user_cols = [
        ("account_type", "VARCHAR(8) NOT NULL DEFAULT 'invited'"),
        ("run_quota", "INTEGER"),
        ("runs_used", "INTEGER NOT NULL DEFAULT 0"),
        ("run_blocked", "BOOLEAN NOT NULL DEFAULT false"),
        ("blocked_at", "TIMESTAMP WITH TIME ZONE"),
        ("blocked_reason", "VARCHAR(16)"),
    ]
    invite_cols = [
        ("max_runs", "INTEGER"),
        ("revoked_at", "TIMESTAMP WITH TIME ZONE"),
    ]
    for table, cols in (("livermore_users", user_cols), ("livermore_invite_codes", invite_cols)):
        if conn.dialect.name == "postgresql":
            for name, ddl in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {ddl}"))
        else:
            existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).all()}
            for name, ddl in cols:
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_livermore_users_invite "
            "ON livermore_users (invite_code_id)"
        )
    )


def _migrate_livermore_users(target_engine=None) -> int:
    """幂等初始化/同步 livermore 默认用户，并将既有池、定时任务与运行绑定到该用户。"""
    from sqlalchemy import func, select

    from app.db.models import LivermoreUser
    from app.services.livermore_auth import _parse_stored_hash

    eng = target_engine or engine
    legacy_username = (settings.livermore_username or "livermore").strip() or "livermore"
    env_hash = (
        settings.livermore_password_hash
        if _parse_stored_hash(settings.livermore_password_hash) is not None
        else ""
    )

    admin_username = (settings.livermore_admin_username or "admin-lm").strip() or "admin-lm"
    admin_hash = (
        settings.livermore_admin_password_hash
        if _parse_stored_hash(settings.livermore_admin_password_hash) is not None
        else ""
    )

    with eng.begin() as conn:
        # 先补齐账号额度/邀请码新列，再走 ORM 读取（旧库没有这些列）
        _ensure_livermore_admin_columns(conn)
        with Session(bind=conn) as db:
            legacy_user = db.execute(
                select(LivermoreUser).where(
                    func.lower(LivermoreUser.username) == legacy_username.lower()
                )
            ).scalar_one_or_none()
            if legacy_user is None:
                legacy_user = LivermoreUser(
                    username=legacy_username,
                    password_hash=env_hash,
                    is_active=True,
                    account_type="trial",
                )
                db.add(legacy_user)
                db.flush()
            else:
                if env_hash and legacy_user.password_hash != env_hash:
                    legacy_user.password_hash = env_hash
                # 现有 livermore 账号标记为试用账号：不限额、不受暂停约束
                if legacy_user.account_type != "trial":
                    legacy_user.account_type = "trial"
                db.flush()
            legacy_uid = int(legacy_user.id)

            if admin_hash and admin_username.lower() != legacy_username.lower():
                admin_user = db.execute(
                    select(LivermoreUser).where(
                        func.lower(LivermoreUser.username) == admin_username.lower()
                    )
                ).scalar_one_or_none()
                if admin_user is None:
                    db.add(
                        LivermoreUser(
                            username=admin_username,
                            password_hash=admin_hash,
                            is_active=True,
                            account_type="admin",
                        )
                    )
                else:
                    admin_user.password_hash = admin_hash
                    admin_user.account_type = "admin"
                    admin_user.is_active = True
                    admin_user.run_blocked = False
                db.flush()

        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_livermore_user_username_lower "
                "ON livermore_users (LOWER(username))"
            )
        )

        if conn.dialect.name == "postgresql":
            conn.execute(
                text(
                    "ALTER TABLE livermore_pools "
                    "ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES livermore_users(id)"
                )
            )
            conn.execute(
                text("UPDATE livermore_pools SET user_id = :uid WHERE user_id IS NULL"),
                {"uid": legacy_uid},
            )
            conn.execute(
                text("ALTER TABLE livermore_pools ALTER COLUMN user_id SET NOT NULL")
            )
            conn.execute(text("DROP INDEX IF EXISTS uq_livermore_work_pool"))
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_livermore_user_work_pool "
                    "ON livermore_pools (user_id, kind) "
                    "WHERE mode = 'work' AND archived_at IS NULL"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_livermore_pool_user_mode "
                    "ON livermore_pools (user_id, mode)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_livermore_pools_user_id "
                    "ON livermore_pools (user_id)"
                )
            )

            conn.execute(
                text(
                    "ALTER TABLE livermore_runs "
                    "ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES livermore_users(id)"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE livermore_runs ALTER COLUMN request_key TYPE VARCHAR(96)"
                )
            )
            conn.execute(
                text(
                    "UPDATE livermore_runs AS r SET user_id = p.user_id "
                    "FROM livermore_pools AS p "
                    "WHERE r.user_id IS NULL AND r.pool_id = p.id AND p.user_id IS NOT NULL"
                )
            )
            conn.execute(
                text("UPDATE livermore_runs SET user_id = :uid WHERE user_id IS NULL"),
                {"uid": legacy_uid},
            )
            conn.execute(
                text("ALTER TABLE livermore_runs ALTER COLUMN user_id SET NOT NULL")
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_livermore_run_user_created "
                    "ON livermore_runs (user_id, created_at)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_livermore_runs_user_id "
                    "ON livermore_runs (user_id)"
                )
            )
        elif conn.dialect.name == "sqlite":
            pool_cols = {
                r[1]
                for r in conn.execute(text("PRAGMA table_info(livermore_pools)")).all()
            }
            if "user_id" not in pool_cols:
                conn.execute(
                    text(
                        "ALTER TABLE livermore_pools "
                        "ADD COLUMN user_id INTEGER REFERENCES livermore_users(id)"
                    )
                )
            conn.execute(
                text("UPDATE livermore_pools SET user_id = :uid WHERE user_id IS NULL"),
                {"uid": legacy_uid},
            )
            conn.execute(text("DROP INDEX IF EXISTS uq_livermore_work_pool"))
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_livermore_user_work_pool "
                    "ON livermore_pools (user_id, kind) "
                    "WHERE mode = 'work' AND archived_at IS NULL"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_livermore_pool_user_mode "
                    "ON livermore_pools (user_id, mode)"
                )
            )

            run_cols = {
                r[1]
                for r in conn.execute(text("PRAGMA table_info(livermore_runs)")).all()
            }
            if "user_id" not in run_cols:
                conn.execute(
                    text(
                        "ALTER TABLE livermore_runs "
                        "ADD COLUMN user_id INTEGER REFERENCES livermore_users(id)"
                    )
                )
            conn.execute(
                text(
                    "UPDATE livermore_runs SET user_id = COALESCE("
                    "(SELECT p.user_id FROM livermore_pools p WHERE p.id = livermore_runs.pool_id), "
                    ":uid) WHERE user_id IS NULL"
                ),
                {"uid": legacy_uid},
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_livermore_run_user_created "
                    "ON livermore_runs (user_id, created_at)"
                )
            )

        # 试用账号既有运行回填累计已用次数（手动+定时已开始执行的运行，补跑不计）；仅在尚为 0 时执行，幂等
        conn.execute(
            text(
                "UPDATE livermore_users SET runs_used = ("
                "SELECT COUNT(*) FROM livermore_runs r WHERE r.user_id = livermore_users.id "
                "AND r.started_at IS NOT NULL AND r.origin IN ('manual', 'scheduled')) "
                "WHERE id = :uid AND runs_used = 0"
            ),
            {"uid": legacy_uid},
        )

    return legacy_uid


def _migrate_livermore_v2(target_engine=None) -> None:
    """D4 增量列：目录归一名称 name_key、结果 fail_count / chart_body（幂等，含历史行回填）。

    models 里新增列不会被 create_all 自动加到已有表（约束 #242），这里显式 ALTER。
    """

    from app.domain.livermore.names import name_key

    eng = target_engine or engine
    with eng.begin() as conn:
        dialect = conn.dialect.name
        if dialect == "postgresql":
            conn.execute(
                text("ALTER TABLE livermore_instruments ADD COLUMN IF NOT EXISTS name_key VARCHAR(160)")
            )
            conn.execute(
                text("ALTER TABLE livermore_results ADD COLUMN IF NOT EXISTS fail_count INTEGER")
            )
            conn.execute(
                text("ALTER TABLE livermore_results ADD COLUMN IF NOT EXISTS chart_body BYTEA")
            )
        elif dialect == "sqlite":
            for tbl, col, ddl in (
                ("livermore_instruments", "name_key", "VARCHAR(160)"),
                ("livermore_results", "fail_count", "INTEGER"),
                ("livermore_results", "chart_body", "BLOB"),
            ):
                cols = {r[1] for r in conn.execute(text(f"PRAGMA table_info({tbl})")).all()}
                if col not in cols:
                    conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}"))
        else:
            return

        # 历史目录行回填归一名称（逐行 Python 归一，保证与写入事件同一实现）
        rows = conn.execute(
            text("SELECT id, name FROM livermore_instruments WHERE name_key IS NULL")
        ).all()
        for rid, nm in rows:
            conn.execute(
                text("UPDATE livermore_instruments SET name_key = :k WHERE id = :i"),
                {"k": name_key(nm), "i": rid},
            )

        # 历史结果回填 fail_count：不同 rule_id 且 status=fail 的个数；unavailable 保持 NULL
        if dialect == "postgresql":
            conn.execute(
                text(
                    "UPDATE livermore_results SET fail_count = ("
                    "SELECT COUNT(DISTINCT c->>'rule_id') FROM jsonb_array_elements(conditions::jsonb) c "
                    "WHERE c->>'status' = 'fail') "
                    "WHERE fail_count IS NULL AND outcome <> 'unavailable'"
                )
            )
        else:
            import json as _json

            pend = conn.execute(
                text(
                    "SELECT id, conditions FROM livermore_results "
                    "WHERE fail_count IS NULL AND outcome <> 'unavailable'"
                )
            ).all()
            for rid, cj in pend:
                try:
                    conds = _json.loads(cj) if isinstance(cj, str) else (cj or [])
                except Exception:
                    conds = []
                n = len({c.get("rule_id") for c in conds if c.get("status") == "fail"})
                conn.execute(
                    text("UPDATE livermore_results SET fail_count = :n WHERE id = :i"),
                    {"n": n, "i": rid},
                )


def _migrate_billboard_row_identity() -> None:
    """席位行唯一身份迁移：先去重再加唯一索引，失败只告警不阻断启动。"""
    try:
        with engine.begin() as conn:
            already = conn.execute(
                text("SELECT 1 FROM pg_indexes WHERE indexname = 'uq_billboard_row_v2'")
            ).scalar()
            if already:
                return
            conn.execute(text("UPDATE billboard_daily SET rank = 0 WHERE rank IS NULL"))
            conn.execute(
                text(
                    "DELETE FROM billboard_daily a "
                    "USING billboard_daily b "
                    "WHERE a.ctid > b.ctid "
                    "AND a.symbol IS NOT DISTINCT FROM b.symbol "
                    "AND a.trade_date IS NOT DISTINCT FROM b.trade_date "
                    "AND a.abnormal_code IS NOT DISTINCT FROM b.abnormal_code "
                    "AND a.direction IS NOT DISTINCT FROM b.direction "
                    "AND a.rank IS NOT DISTINCT FROM b.rank"
                )
            )
            conn.execute(
                text("ALTER TABLE billboard_daily ALTER COLUMN rank SET DEFAULT 0")
            )
            conn.execute(
                text("ALTER TABLE billboard_daily ALTER COLUMN rank SET NOT NULL")
            )
            conn.execute(
                text(
                    "ALTER TABLE billboard_daily DROP CONSTRAINT IF EXISTS uq_billboard_row"
                )
            )
            conn.execute(text("DROP INDEX IF EXISTS uq_billboard_row"))
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_billboard_row_v2 "
                    "ON billboard_daily "
                    "(symbol, trade_date, abnormal_code, direction, rank)"
                )
            )
    except Exception:
        logger.warning("billboard_daily 唯一索引迁移失败，不阻断启动", exc_info=True)
