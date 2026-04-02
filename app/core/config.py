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
    return (
        f"postgresql+psycopg://{quoted_user}:{quoted_password}"
        f"@{host}:{port}/{name}"
    )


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
    gmtrade_bridge_base_url: str = "http://47.103.113.160:44000"
    gmtrade_bridge_bearer_token: str = "0a5b3df23c0adb054a538b1c4efb7f337f9aa493"
    gmtrade_bridge_account_id: str = "83c287fd-2669-11f1-8180-00163e022aa6"
    gmtrade_bridge_strategy_id: str = "4864d584-28cb-11f1-bcdd-5254003db0a5"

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
        env_file=(PROJECT_ROOT / "config" / "postgresql.env", PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
