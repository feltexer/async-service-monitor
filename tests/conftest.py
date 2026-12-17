from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from service_monitor.catalog import ServiceConfig

ServiceFactory = Callable[..., ServiceConfig]


@pytest.fixture
def make_service() -> ServiceFactory:
    def factory(name: str = "Example", **overrides: Any) -> ServiceConfig:
        data = {"name": name, "url": "https://example.com/health", "interval": 30, "timeout": 2}
        return ServiceConfig.model_validate(data | overrides)

    return factory


@pytest.fixture
def service(make_service: ServiceFactory) -> ServiceConfig:
    return make_service()
