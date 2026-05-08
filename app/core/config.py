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

    # ---------- 巨潮公告 ----------
    cninfo_request_interval: float = 0.5

    # ---------- gmtrade_bridge ----------
    gm_provider_enabled: bool = True
    gmtrade_bridge_base_url: str = "http://127.0.0.1:47001"
    gmtrade_bridge_bearer_token: str = ""
    gmtrade_bridge_account_id: str = ""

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
    cache_scheduler_hour: int = 15
    cache_scheduler_minute: int = 35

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
