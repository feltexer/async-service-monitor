"""Runtime settings, read from environment variables (prefix MONITOR_) or a local .env file."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MONITOR_", env_file=".env", extra="ignore")

    # No default on purpose: credentials never live in the code. Only `serve` needs a database.
    database_url: str | None = None
    services_file: Path = Path("services.toml")
    # How many HTTP checks may be in flight at the same time, across all services.
    max_concurrency: int = Field(default=20, ge=1, le=500)
    # Optional Slack-compatible incoming webhook for up/down alerts.
    alert_webhook_url: str | None = None
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = "INFO"
