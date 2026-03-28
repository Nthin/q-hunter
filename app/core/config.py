from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "mvp.sqlite3"


class Settings(BaseSettings):
    database_url: str = f"sqlite+pysqlite:///{DEFAULT_SQLITE_PATH}"
    historical_eval_enabled: bool = False
    historical_eval_database_url: str | None = None
    historical_eval_max_limit: int = 200
    historical_eval_max_date_span_days: int = 120
    historical_eval_max_symbols_per_request: int = 20
    historical_eval_cache_ttl_seconds: int = 300
    realtime_loop_enabled: bool = False
    realtime_source_type: str = "bridge_quote"
    realtime_symbols: str | None = None
    realtime_bridge_base_url: str | None = None
    realtime_bridge_bearer_token: str | None = None
    realtime_poll_interval_seconds: int = 5
    realtime_quote_staleness_seconds: int = 8
    realtime_auto_orchestration_enabled: bool = True
    realtime_autostart_on_boot: bool = False
    strategy_platform_definition_enabled: bool = False
    strategy_platform_runtime_enabled: bool = False
    strategy_platform_execution_enabled: bool = False
    strategy_platform_projection_enabled: bool = False
    strategy_platform_console_enabled: bool = False
    strategy_platform_legacy_read_enabled: bool = True

    market_data_source: str = "local"
    akshare_cache_to_local: bool = True

    myquant_status_poll_enabled: bool = False
    myquant_status_poll_interval_seconds: int = 30

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
