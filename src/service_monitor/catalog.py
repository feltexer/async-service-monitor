"""The list of monitored services: loaded from a TOML file and validated with Pydantic."""

from __future__ import annotations

import tomllib
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationError,
    field_validator,
    model_validator,
)


class CatalogError(ValueError):
    """The services file is missing, is not valid TOML, or fails validation."""


class ServiceConfig(BaseModel):
    """One monitored endpoint, as written in the services file."""

    # frozen: a config never changes while the monitor runs.
    # extra="forbid": a typo such as `intervall = 30` is an error, not a silently ignored key.
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    url: HttpUrl  # only http:// and https:// pass
    method: Literal["GET", "HEAD"] = "GET"
    expected_status: int = Field(default=200, ge=100, le=599)
    interval: int = Field(default=60, ge=5, le=86_400, description="Seconds between checks.")
    timeout: float = Field(default=5.0, gt=0, le=60, description="Seconds before a check fails.")

    @model_validator(mode="after")
    def _timeout_shorter_than_interval(self) -> ServiceConfig:
        # Otherwise a hanging service would be checked again before the last check ended.
        if self.timeout >= self.interval:
            raise ValueError("timeout must be shorter than interval")
        return self


class _ServicesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # May be empty: services can also be added from the dashboard.
    services: list[ServiceConfig] = Field(default_factory=list)

    @field_validator("services")
    @classmethod
    def _unique_names(cls, services: list[ServiceConfig]) -> list[ServiceConfig]:
        # The name is the service's identity in the database, so it must be unique.
        counts = Counter(service.name for service in services)
        duplicates = sorted(name for name, count in counts.items() if count > 1)
        if duplicates:
            raise ValueError(f"duplicate service names: {', '.join(duplicates)}")
        return services


def load_services(path: Path) -> list[ServiceConfig]:
    """Read and validate the services file. Every problem becomes one CatalogError."""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CatalogError(f"services file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise CatalogError(f"{path} is not valid TOML: {exc}") from exc

    try:
        return _ServicesFile.model_validate(raw).services
    except ValidationError as exc:
        raise CatalogError(f"{path} is invalid:\n{exc}") from exc
