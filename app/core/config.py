from pathlib import Path
from urllib.parse import quote_plus, urlsplit, urlunsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _build_default_postgres_url(
    host: str,
    port: int,
    name: str,
    user: str,
    password: str,
) -> str:
    quoted_user = quote_plus(user)
    quoted_password = quote_plus(password)
    return f"postgresql+psycopg://{quoted_user}:{quoted_password}@{host}:{port}/{name}"


def _mask_database_url(database_url: str) -> str:
    parts = urlsplit(database_url)
    if not parts.scheme or not parts.netloc:
        return database_url

    masked_auth = ""
    if parts.username:
        masked_auth = parts.username
        if parts.password is not None:
            masked_auth += ":******"
        masked_auth += "@"

    hostname = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    masked_netloc = f"{masked_auth}{hostname}{port}"
    return urlunsplit(
        (parts.scheme, masked_netloc, parts.path, parts.query, parts.fragment)
    )


class Settings(BaseSettings):
    # ---------- 基础 ----------
    app_name: str = "Q Hunter"
    app_version: str = "2.0.0"

    # ---------- 运行环境 ----------
    # 影响启动时的强校验（如 prod 下强制 LLM），不影响默认的数据源/调度器开关。
    # 合法取值：dev | staging | prod。其它值视为 dev。
    env: str = "dev"

    # ---------- 数据库 ----------
    database_url: str | None = None
    database_host: str = "127.0.0.1"
    database_port: int = 5432
    database_name: str = "q_hunter"
    database_user: str = "postgres"
    database_password: str = "postgres"
    database_echo: bool = False
    database_pool_size: int = 10
    database_max_overflow: int = 20
    database_pool_timeout: int = 30
    database_pool_recycle: int = 1800
    database_connect_timeout: int = 30

    # ---------- Redis ----------
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str | None = None
    redis_ttl_daily_bars: int = 7 * 24 * 60 * 60
    redis_ttl_static: int = 24 * 60 * 60

    # ---------- LLM (OpenAI 兼容协议) ----------
    llm_provider_type: str = "disabled"  # openai | disabled
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.1
    llm_max_tokens: int = 2048
    llm_batch_size: int = 20
    llm_timeout: int = 30
    llm_call_budget_per_run: int = 200

    # ---------- 事件 / 公告 ----------
    event_market_max_pages: int = 20

    # ---------- AkShare ----------
    akshare_cache_to_local: bool = True

    # ---------- 北向资金 provider chain（P0 §2.1 a 整改，2026-05-09） ----------
    # 主链失败或 lag 超阈值时，按 chain 顺序回落。支持的源：xueqiu / akshare / eastmoney。
    # 默认 "xueqiu,akshare"：雪球优先（snapshot_date 紧跟交易日），akshare 作为
    # 兜底节点（AkShare 上游 stock_hsgt_hold_stock_em 未来恢复时仍可切回主源）。
    # 实测 `value_unit="10000_cny" / value_semantics="today_net_buy_estimate"` 契约
    # 必须严格一致，否则在 MarketFlowProvider 层会被视为 schema_drift 跳过。
    northbound_provider_chain: str = "xueqiu,akshare"

    # ---------- 巨潮公告 ----------
    cninfo_request_interval: float = 0.5

    # ---------- gmtrade_bridge ----------
    gm_provider_enabled: bool = True
    gmtrade_bridge_base_url: str = "http://127.0.0.1:47001"
    gmtrade_bridge_bearer_token: str = ""
    gmtrade_bridge_account_id: str = ""

    # ---------- StockDB（经 gmtrade_bridge 只读代理；2026-07-13 upgrade 默认启用） ----------
    # 主链路：日线非价格字段补源 + 股本/估值批量补源。
    # 分钟线：默认启用 shadow 读取与盘后观察，默认不写 minute_bars。
    stockdb_enabled: bool = True
    stockdb_bridge_timeout: int = 10
    # bridge 明确返回 503 后的进程级冷却时间；结束后仅放行一个半开探针。
    stockdb_circuit_breaker_cooldown_seconds: int = 300
    # 批量接口客户端超时须 > bridge STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS（默认 20）
    stockdb_batch_timeout: int = 25
    stockdb_daily_fallback_enabled: bool = True
    stockdb_share_info_enabled: bool = True
    stockdb_realtime_turnover_helper_enabled: bool = True
    stockdb_minute_fallback_enabled: bool = True
    # 盘后 warmup 不自动跑 shadow；仅 /free-stockdb-upgrade-observe 或 observe API 手动触发。
    stockdb_cache_warmup_enabled: bool = False
    # 未通过覆盖率 99% + 连续 5 日 shadow 验收前必须 false。
    stockdb_minute_write_enabled: bool = False
    # 缩短验证路径：默认小样本 shadow；观察 skill 可传更大 max_symbols/days。
    stockdb_shadow_max_symbols: int = 20
    stockdb_shadow_max_days: int = 5
    stockdb_shadow_expected_1m_bars: int = 240

    # ---------- 模拟交易调度器 ----------
    paper_trading_execute_hour: int = 15
    paper_trading_execute_minute: int = 5
    paper_trading_max_backfill_days: int = 5

    # ---------- 模拟交易盘中执行 ----------
    paper_trading_intraday_interval_seconds: int = 60
    paper_trading_intraday_entry_start: str = "09:40"
    paper_trading_intraday_entry_end: str = "14:50"
    paper_trading_intraday_exit_start: str = "09:30"
    paper_trading_intraday_exit_end: str = "14:55"
    paper_trading_intraday_quote_cache_seconds: int = 15
    paper_trading_intraday_runtime_candidate_limit: int = 600
    paper_trading_intraday_load_target_ratio: float = 0.70
    paper_trading_intraday_load_overrun_ratio: float = 1.20
    paper_trading_intraday_load_ewma_alpha: float = 0.30
    paper_trading_intraday_load_min_candidate_budget: int = 100
    paper_trading_intraday_load_half_open_candidate_budget: int = 200
    paper_trading_intraday_load_reserved_seconds: int = 10
    paper_trading_intraday_load_fail_max: int = 3
    paper_trading_intraday_load_reset_timeout_seconds: int = 120

    # ---------- PyTDX（盘中行情备选） ----------
    pytdx_enabled: bool = False
    pytdx_hosts: str = ""

    # ---------- 缓存增量调度器 ----------
    cache_scheduler_enabled: bool = True
    cache_scheduler_hour: int = 16
    cache_scheduler_minute: int = 0

    # ---------- 决策快照 retention（Phase B-11） ----------
    # 小于等于 0 表示禁用 retention（不删除）。
    # 默认保留 90 天的 DecisionSnapshot，避免长期累积撑爆 timescaledb 单分区。
    decision_snapshot_retention_days: int = 90
    # 单次 retention 任务最多删除多少行；分批以减少长事务持锁。
    decision_snapshot_retention_batch_size: int = 5000
    # 是否保留已 link 到 PaperTrade 的快照（默认保留：归因链路完整性）
    decision_snapshot_retention_keep_linked: bool = True

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return _build_default_postgres_url(
            host=self.database_host,
            port=self.database_port,
            name=self.database_name,
            user=self.database_user,
            password=self.database_password,
        )

    @property
    def paper_trading_intraday_enabled(self) -> bool:
        """盘中模拟交易固定常开，不再接受 env 开关覆盖。"""
        return True

    @property
    def llm_enabled(self) -> bool:
        return self.llm_provider_type == "openai" and bool(self.llm_api_key)

    @property
    def require_llm_in_prod(self) -> bool:
        """prod 环境要求 LLM 必须配置；dev/staging 允许缺省。

        Phase（差距报告 §2.1 c 止血）：事件评分链路在 ``llm_enabled=False`` 时会
        静默退化为关键词粗分，导致 ``announcement_event`` / ``regulatory_risk_suppression``
        两个策略事实贡献 ≈ 0。生产环境漏配 LLM 是"静默失真"的主要源头，
        因此在 ``env=prod`` 下启动阶段强校验，直接阻断启动避免误上线。
        """
        return str(self.env or "").strip().lower() == "prod"

    @property
    def database_backend(self) -> str:
        return urlsplit(self.resolved_database_url).scheme.split("+", 1)[0]

    @property
    def masked_database_url(self) -> str:
        return _mask_database_url(self.resolved_database_url)

    @property
    def database_host_display(self) -> str | None:
        return urlsplit(self.resolved_database_url).hostname

    @property
    def database_port_display(self) -> int | None:
        return urlsplit(self.resolved_database_url).port

    @property
    def database_name_display(self) -> str | None:
        database_name = urlsplit(self.resolved_database_url).path.lstrip("/")
        return database_name or None

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env",),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
