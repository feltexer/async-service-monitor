"""The checker against httpx.MockTransport: real client code, no network."""

from __future__ import annotations

from collections.abc import Callable

import httpx

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import USER_AGENT, check_service

Handler = Callable[[httpx.Request], httpx.Response]


def client_for(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), headers={"User-Agent": USER_AGENT}
    )


async def test_expected_status_means_up(service: ServiceConfig) -> None:
    async with client_for(lambda request: httpx.Response(200)) as client:
        result = await check_service(client, service)

    assert result.ok
    assert result.status_code == 200
    assert result.error is None
    assert result.latency_ms >= 0
    assert result.checked_at.tzinfo is not None


async def test_unexpected_status_means_down(service: ServiceConfig) -> None:
    async with client_for(lambda request: httpx.Response(503)) as client:
        result = await check_service(client, service)

    assert not result.ok
    assert result.status_code == 503
    assert result.error == "expected HTTP 200, got 503"


async def test_custom_expected_status(make_service: Callable[..., ServiceConfig]) -> None:
    service = make_service(expected_status=401)

    async with client_for(lambda request: httpx.Response(401)) as client:
        result = await check_service(client, service)

    assert result.ok


async def test_timeout_means_down(service: ServiceConfig) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    async with client_for(handler) as client:
        result = await check_service(client, service)

    assert not result.ok
    assert result.status_code is None
    assert result.error == "timed out after 2s"


async def test_connection_error_means_down(service: ServiceConfig) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Name or service not known", request=request)

    async with client_for(handler) as client:
        result = await check_service(client, service)

    assert not result.ok
    assert result.error == "ConnectError: Name or service not known"


async def test_sends_the_configured_method_and_user_agent(
    make_service: Callable[..., ServiceConfig],
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with client_for(handler) as client:
        await check_service(client, make_service(method="HEAD"))

    [request] = seen
    assert request.method == "HEAD"
    assert str(request.url) == "https://example.com/health"
    assert request.headers["User-Agent"] == USER_AGENT
