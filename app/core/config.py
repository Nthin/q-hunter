from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SQLITE_PATH = PROJECT_ROOT / "data" / "mvp.sqlite3"


class Settings(BaseSettings):
    database_url: str = f"sqlite+pysqlite:///{DEFAULT_SQLITE_PATH}"
    strategy_platform_definition_enabled: bool = False
    strategy_platform_runtime_enabled: bool = False
    strategy_platform_execution_enabled: bool = False
    strategy_platform_projection_enabled: bool = False
    strategy_platform_console_enabled: bool = False
    strategy_platform_legacy_read_enabled: bool = True

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
    )


settings = Settings()
