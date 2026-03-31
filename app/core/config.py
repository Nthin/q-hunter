from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "mvp.sqlite3"


class Settings(BaseSettings):
    # ---------- 基础 ----------
    app_name: str = "Quan Omission Seeker"
    app_version: str = "2.0.0"

    # ---------- 数据库 ----------
    database_url: str = f"sqlite+pysqlite:///{DEFAULT_SQLITE_PATH}"

    # ---------- AkShare ----------
    akshare_cache_to_local: bool = True

    # ---------- 事件 provider ----------
    event_provider_type: str = "akshare"  # akshare | itick | mock

    # ---------- LLM provider ----------
    llm_provider_type: str = "disabled"  # openai | disabled
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str = "gpt-4o-mini"

    # ---------- Scheduler ----------
    scheduler_enabled: bool = False
    scheduler_timezone: str = "Asia/Shanghai"

    # ---------- gmtrade_bridge ----------
    gmtrade_bridge_base_url: str = "http://localhost:44000"
    gmtrade_bridge_bearer_token: str | None = None
    gmtrade_bridge_account_id: str = "default"

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
