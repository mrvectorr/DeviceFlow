from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_base_url: str = "http://localhost:8000"
    domain_name: str = "localhost"
    fernet_master_key: str = ""
    session_secret: str = "dev-insecure-change-me-in-prod"
    setup_bootstrap_token: str = ""

    sqlite_db_path: str = "/data/orchestrator.db"
    sqlite_backup_dir: str = "/data/backups"
    sqlite_backup_retention: int = 14

    preflight_max_sync_age_minutes: int = 60
    bios_reset_timeout_seconds: int = 14400
    wiping_timeout_seconds: int = 43200
    reconciliation_poll_seconds: int = 60


@lru_cache
def get_settings() -> Settings:
    return Settings()
