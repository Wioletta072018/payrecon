from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .letters import load_letters

STEPS = ("number", "number_twin", "combination", "partial")


class Settings(BaseSettings):
    """Read from ``PAYRECON_*`` variables and ``.env``."""

    model_config = SettingsConfigDict(env_prefix="PAYRECON_", env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./payrecon.db"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    company_name: str = "Ваша компанія"
    # {"user": "scrypt:..."}; see `payrecon hash-password`. Empty disables sign-in (dev only).
    users: dict[str, SecretStr] = {}

    upload_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)

    auto_steps: list[str] = []
    amount_tolerance_cents: int = Field(default=0, ge=0)
    name_threshold: float = Field(default=90.0, ge=0, le=100)
    name_margin: float = Field(default=5.0, ge=0, le=100)
    max_invoices_per_combination: int = Field(default=4, ge=1, le=6)

    max_statement_age_hours: int = Field(default=24, ge=1)
    timezone: str = "Europe/Kyiv"
    sending_hours_start: int = Field(default=9, ge=0, le=23)
    sending_hours_end: int = Field(default=19, ge=1, le=24)
    weekends_off: bool = True
    daily_email_cap: int = Field(default=100, ge=0)
    dunning_min_gap_days: int = Field(default=7, ge=1)
    # TOML with [pre_due], [overdue_1], [overdue_2], [escalation], [final]: subject and body.
    letters_file: Path | None = None

    outbox_max_attempts: int = Field(default=5, ge=1)
    outbox_backoff_s: int = Field(default=60, ge=1)
    outbox_lock_timeout_s: int = Field(default=600, ge=30)

    smtp_host: str = "localhost"
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str = "billing@example.com"

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value

    @field_validator("auto_steps")
    @classmethod
    def _known_steps(cls, steps: list[str]) -> list[str]:
        unknown = sorted(set(steps) - set(STEPS))
        if unknown:
            raise ValueError(f"unknown steps {unknown}; allowed: {list(STEPS)}")
        return steps

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @model_validator(mode="after")
    def _window(self) -> Self:
        if self.sending_hours_start >= self.sending_hours_end:
            raise ValueError("sending_hours_start must be earlier than sending_hours_end")
        return self

    @model_validator(mode="after")
    def _letters(self) -> Self:
        load_letters(self.letters_file)  # a broken letters file stops the start, not a send
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
