CREATE TABLE decision_snapshots (
    id SERIAL NOT NULL,
    context_type VARCHAR(32) NOT NULL,
    context_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    decision_time TIMESTAMP WITH TIME ZONE NOT NULL,
    hunt_signals JSON NOT NULL,
    avoid_hits JSON NOT NULL,
    final_action VARCHAR(64) NOT NULL,
    final_score FLOAT,
    reason_summary VARCHAR(512),
    linked_trade_id INTEGER,
    extra JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (context_type, context_id, symbol, decision_time)
);

CREATE INDEX ix_decision_snapshots_symbol ON decision_snapshots (symbol);
CREATE INDEX ix_decision_snapshots_linked_trade_id ON decision_snapshots (linked_trade_id);
CREATE INDEX ix_ds_context ON decision_snapshots (context_type, context_id);
CREATE INDEX ix_decision_snapshots_context_type ON decision_snapshots (context_type);
CREATE INDEX ix_decision_snapshots_context_id ON decision_snapshots (context_id);
CREATE INDEX ix_decision_snapshots_decision_time ON decision_snapshots (decision_time);
CREATE INDEX ix_ds_symbol_time ON decision_snapshots (symbol, decision_time);

CREATE TABLE event_score_snapshots (
    id SERIAL NOT NULL,
    context_type VARCHAR(32),
    context_id INTEGER,
    event_fingerprint VARCHAR(256) NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    raw_text TEXT,
    score FLOAT,
    llm_model VARCHAR(64),
    llm_response JSON NOT NULL,
    scored_at TIMESTAMP WITH TIME ZONE NOT NULL,
    frozen BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (event_fingerprint)
);

CREATE INDEX ix_event_score_snapshots_context_id ON event_score_snapshots (context_id);
CREATE INDEX ix_event_score_snapshots_symbol ON event_score_snapshots (symbol);
CREATE INDEX ix_ess_context ON event_score_snapshots (context_type, context_id);
CREATE UNIQUE INDEX ix_event_score_snapshots_event_fingerprint ON event_score_snapshots (event_fingerprint);
CREATE INDEX ix_ess_symbol_time ON event_score_snapshots (symbol, scored_at);
CREATE INDEX ix_event_score_snapshots_scored_at ON event_score_snapshots (scored_at);
CREATE INDEX ix_event_score_snapshots_context_type ON event_score_snapshots (context_type);

CREATE TABLE run_query_records (
    id SERIAL NOT NULL,
    context_type VARCHAR(32) NOT NULL,
    context_id INTEGER NOT NULL,
    provider VARCHAR(64) NOT NULL,
    query_key VARCHAR(256) NOT NULL,
    query_params JSON NOT NULL,
    status VARCHAR(32) NOT NULL,
    row_count INTEGER,
    error_message TEXT,
    queried_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_run_query_records_context_type ON run_query_records (context_type);
CREATE INDEX ix_rqr_context ON run_query_records (context_type, context_id);
CREATE INDEX ix_run_query_records_context_id ON run_query_records (context_id);

CREATE TABLE strategy_groups (
    id SERIAL NOT NULL,
    name VARCHAR(128) NOT NULL,
    description VARCHAR(512),
    enabled BOOLEAN NOT NULL,
    universe_scope VARCHAR(64) NOT NULL,
    selection_filters JSON NOT NULL,
    rebalance_schedule VARCHAR(32) NOT NULL,
    signal_threshold FLOAT NOT NULL,
    risk_budget JSON NOT NULL,
    max_positions INTEGER NOT NULL,
    max_position_pct FLOAT NOT NULL,
    cooldown_days INTEGER NOT NULL,
    avoid_policy VARCHAR(32) NOT NULL,
    execution_constraints JSON NOT NULL,
    action_policy JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_strategy_groups_name ON strategy_groups (name);
CREATE INDEX ix_strategy_groups_enabled ON strategy_groups (enabled);

CREATE TABLE backtest_runs (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    stage VARCHAR(32),
    progress_pct FLOAT,
    group_snapshot JSON NOT NULL,
    strategy_fingerprints JSON NOT NULL,
    provider_manifest JSON NOT NULL,
    action_policy_snapshot JSON NOT NULL,
    input_manifest JSON NOT NULL,
    start_date VARCHAR(16),
    end_date VARCHAR(16),
    total_return FLOAT,
    annualized_return FLOAT,
    max_drawdown FLOAT,
    sharpe_ratio FLOAT,
    win_rate FLOAT,
    trade_count INTEGER,
    error_message TEXT,
    started_at TIMESTAMP WITH TIME ZONE,
    finished_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(group_id) REFERENCES strategy_groups (id)
);

CREATE INDEX ix_backtest_runs_group_status ON backtest_runs (group_id, status);
CREATE INDEX ix_backtest_runs_created ON backtest_runs (created_at);
CREATE INDEX ix_backtest_runs_status ON backtest_runs (status);
CREATE INDEX ix_backtest_runs_group_id ON backtest_runs (group_id);

CREATE TABLE paper_trading_sessions (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL,
    group_snapshot JSON NOT NULL,
    strategy_fingerprints JSON NOT NULL,
    provider_manifest JSON NOT NULL,
    action_policy_snapshot JSON NOT NULL,
    input_manifest JSON NOT NULL,
    initial_cash FLOAT NOT NULL DEFAULT 0.0,
    max_loss_budget FLOAT NOT NULL DEFAULT 0.0,
    baseline_equity FLOAT NOT NULL DEFAULT 0.0,
    current_cash FLOAT NOT NULL DEFAULT 0.0,
    total_return FLOAT,
    max_drawdown FLOAT,
    started_at TIMESTAMP WITH TIME ZONE,
    last_executed_at TIMESTAMP WITH TIME ZONE,
    closed_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(group_id) REFERENCES strategy_groups (id)
);

CREATE INDEX ix_paper_trading_sessions_status ON paper_trading_sessions (status);
CREATE INDEX ix_paper_trading_sessions_group_id ON paper_trading_sessions (group_id);
CREATE INDEX ix_pts_group_status ON paper_trading_sessions (group_id, status);

CREATE TABLE strategy_group_members (
    id SERIAL NOT NULL,
    group_id INTEGER NOT NULL,
    strategy_code VARCHAR(128) NOT NULL,
    weight FLOAT NOT NULL,
    role VARCHAR(64),
    notes VARCHAR(512),
    display_order INTEGER NOT NULL,
    enabled BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (group_id, strategy_code),
    FOREIGN KEY(group_id) REFERENCES strategy_groups (id)
);

CREATE INDEX ix_strategy_group_members_strategy_code ON strategy_group_members (strategy_code);
CREATE INDEX ix_sgm_group_enabled ON strategy_group_members (group_id, enabled);
CREATE INDEX ix_strategy_group_members_group_id ON strategy_group_members (group_id);

CREATE TABLE backtest_daily_snapshots (
    id SERIAL NOT NULL,
    run_id INTEGER NOT NULL,
    trade_date VARCHAR(16) NOT NULL,
    time TIMESTAMP WITH TIME ZONE NOT NULL,
    portfolio_value FLOAT NOT NULL,
    cash FLOAT NOT NULL,
    daily_return FLOAT,
    drawdown FLOAT,
    position_snapshot JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id, time),
    UNIQUE (run_id, trade_date, time),
    FOREIGN KEY(run_id) REFERENCES backtest_runs (id)
);

CREATE INDEX ix_backtest_daily_snapshots_run_id ON backtest_daily_snapshots (run_id);
CREATE INDEX ix_bds_run_date ON backtest_daily_snapshots (run_id, trade_date);

CREATE TABLE backtest_trades (
    id SERIAL NOT NULL,
    run_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    direction VARCHAR(8) NOT NULL,
    entry_time TIMESTAMP WITH TIME ZONE,
    exit_time TIMESTAMP WITH TIME ZONE,
    entry_price FLOAT,
    exit_price FLOAT,
    quantity INTEGER NOT NULL,
    gross_pnl FLOAT,
    net_pnl FLOAT,
    commission FLOAT,
    slippage_bps FLOAT,
    trigger_strategy_code VARCHAR(128),
    extra JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(run_id) REFERENCES backtest_runs (id)
);

CREATE INDEX ix_backtest_trades_run_id ON backtest_trades (run_id);
CREATE INDEX ix_backtest_trades_symbol ON backtest_trades (symbol);
CREATE INDEX ix_bt_trade_run_symbol ON backtest_trades (run_id, symbol);

CREATE TABLE paper_daily_snapshots (
    id SERIAL NOT NULL,
    session_id INTEGER NOT NULL,
    trade_date VARCHAR(16) NOT NULL,
    time TIMESTAMP WITH TIME ZONE NOT NULL,
    portfolio_value FLOAT NOT NULL,
    cash FLOAT NOT NULL,
    daily_return FLOAT,
    drawdown FLOAT,
    position_snapshot JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id, time),
    UNIQUE (session_id, trade_date, time),
    FOREIGN KEY(session_id) REFERENCES paper_trading_sessions (id)
);

CREATE INDEX ix_pds_session_date ON paper_daily_snapshots (session_id, trade_date);
CREATE INDEX ix_paper_daily_snapshots_session_id ON paper_daily_snapshots (session_id);

CREATE TABLE minute_bars (
    symbol VARCHAR(16) NOT NULL,
    trade_date VARCHAR(16) NOT NULL,
    bar_time TIMESTAMP WITH TIME ZONE NOT NULL,
    freq VARCHAR(8) NOT NULL,
    open FLOAT,
    high FLOAT,
    low FLOAT,
    close FLOAT,
    volume BIGINT,
    amount FLOAT,
    cached_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (symbol, bar_time, freq)
);

CREATE INDEX ix_minute_bars_trade_date ON minute_bars (trade_date);
CREATE INDEX ix_minute_bars_symbol_trade_date ON minute_bars (symbol, trade_date, freq);
CREATE INDEX ix_minute_bars_symbol_bar_time ON minute_bars (symbol, bar_time);

CREATE TABLE paper_positions (
    id SERIAL NOT NULL,
    session_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    quantity INTEGER NOT NULL,
    avg_cost FLOAT,
    market_value FLOAT,
    unrealized_pnl FLOAT,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (session_id, symbol),
    FOREIGN KEY(session_id) REFERENCES paper_trading_sessions (id)
);

CREATE INDEX ix_paper_positions_session_id ON paper_positions (session_id);
CREATE INDEX ix_paper_positions_symbol ON paper_positions (symbol);

CREATE TABLE paper_trades_v2 (
    id SERIAL NOT NULL,
    session_id INTEGER NOT NULL,
    symbol VARCHAR(32) NOT NULL,
    direction VARCHAR(8) NOT NULL,
    order_status VARCHAR(32) NOT NULL,
    idempotency_key VARCHAR(128),
    bridge_order_id VARCHAR(128),
    quantity INTEGER NOT NULL,
    submitted_price FLOAT,
    filled_price FLOAT,
    filled_quantity INTEGER NOT NULL,
    commission FLOAT,
    gross_pnl FLOAT,
    net_pnl FLOAT,
    trigger_strategy_code VARCHAR(128),
    submitted_at TIMESTAMP WITH TIME ZONE,
    filled_at TIMESTAMP WITH TIME ZONE,
    extra JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(session_id) REFERENCES paper_trading_sessions (id)
);

CREATE INDEX ix_paper_trades_v2_bridge_order_id ON paper_trades_v2 (bridge_order_id);
CREATE INDEX ix_ptv2_session_symbol ON paper_trades_v2 (session_id, symbol);
CREATE UNIQUE INDEX ix_paper_trades_v2_idempotency_key ON paper_trades_v2 (idempotency_key);
CREATE INDEX ix_paper_trades_v2_session_id ON paper_trades_v2 (session_id);
CREATE INDEX ix_paper_trades_v2_symbol ON paper_trades_v2 (symbol);
CREATE INDEX ix_paper_trades_v2_order_status ON paper_trades_v2 (order_status);
