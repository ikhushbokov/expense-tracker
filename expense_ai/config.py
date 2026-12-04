"""Centralized, typed configuration loaded from environment variables / .env.

Every tunable value (Telegram token, database path, timezone, ...)
lives here so the rest of the codebase never hardcodes secrets or paths.
Import the module-level ``settings`` instance anywhere configuration is
needed.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Application settings, populated from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Telegram -----------------------------------------------------
    telegram_bot_token: str = Field(..., alias="TELEGRAM_BOT_TOKEN")
    telegram_allowed_user_id: int | None = Field(default=None, alias="TELEGRAM_ALLOWED_USER_ID")

    # --- /sync screenshot OCR (card_ocr.py) -------------------------------
    # Comma-separated last-4 digits of every card that shows a balance in
    # your banking app's list, e.g. "1111,2222,3333,4444". This is the
    # correctness guard for reading screenshots: a read is only trusted when
    # EVERY one of these cards was found and the amount count matches, which
    # is what catches the dangerous failure (a whole card line silently
    # missed, undercounting the total). /sync needs this set.
    sync_card_last4: str = Field(default="", alias="SYNC_CARD_LAST4")

    @property
    def sync_card_last4_set(self) -> frozenset[str]:
        return frozenset(p.strip() for p in self.sync_card_last4.split(",") if p.strip())

    # --- Scheduled jobs (handlers/scheduled.py, handlers/backup.py) -------
    # Hour of day (0-23, in `timezone`) the daily recap and month-end summary
    # are sent, and the hour the monthly reconciliation prompt goes out.
    daily_summary_hour: int = Field(default=21, alias="DAILY_SUMMARY_HOUR")
    reconciliation_hour: int = Field(default=9, alias="RECONCILIATION_HOUR")
    # How often (hours) to send an automatic DB backup document to the owner.
    backup_interval_hours: float = Field(default=24.0, alias="BACKUP_INTERVAL_HOURS")

    # --- Database ---------------------------------------------------------
    database_path: str = Field(default="data/expenses.db", alias="DATABASE_PATH")

    # --- Currency -----------------------------------------------------
    default_currency: str = Field(default="UZS", alias="DEFAULT_CURRENCY")

    # --- Timezone ---------------------------------------------------------
    # IANA name (e.g. "Asia/Tashkent"). Every "today"/"this week" boundary,
    # history-log date, and stored timestamp is computed in this timezone.
    # Defaults to UTC -- important to set explicitly for Docker, since a
    # container's system clock is UTC by default regardless of the host
    # machine's timezone (see bot.py's use of this at startup).
    timezone: str = Field(default="UTC", alias="TZ")

    # --- Logging --------------------------------------------------------
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_file: str = Field(default="logs/bot.log", alias="LOG_FILE")

    # --- Exports --------------------------------------------------------
    export_dir: str = Field(default="exports", alias="EXPORT_DIR")

    @field_validator("telegram_allowed_user_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, v: object) -> object:
        if v == "" or v is None:
            return None
        return v

    @property
    def database_full_path(self) -> Path:
        path = Path(self.database_path)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def log_file_full_path(self) -> Path:
        path = Path(self.log_file)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def export_dir_full_path(self) -> Path:
        path = Path(self.export_dir)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path.mkdir(parents=True, exist_ok=True)
        return path


@lru_cache
def get_settings() -> Settings:
    """Return a cached, process-wide Settings instance."""
    return Settings()


settings = get_settings()
