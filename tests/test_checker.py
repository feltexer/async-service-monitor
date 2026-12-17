"""The checker against httpx.MockTransport: real client code, no network."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import USER_AGENT, check_service

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]
ServiceFactory = Callable[..., ServiceConfig]


async def slow_body(chunks: int, delay: float) -> AsyncIterator[bytes]:
    """A body that arrives a chunk at a time, `delay` seconds apart."""
    for _ in range(chunks):
        await asyncio.sleep(delay)
        yield b"x" * 1024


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
    assert result.ttfb_ms is not None  # a wrong status is still a response, and it was timed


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


async def test_measures_time_to_first_byte_and_to_the_full_response(
    service: ServiceConfig,
) -> None:
    # The headers come at once; the body follows in two chunks 50 ms apart.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=slow_body(2, 0.05))

    async with client_for(handler) as client:
        result = await check_service(client, service)

    assert result.ok
    assert result.ttfb_ms is not None
    # The latency includes downloading the body; the time to first byte does not.
    assert result.latency_ms - result.ttfb_ms >= 70


async def test_a_response_trickling_past_the_timeout_is_down(make_service: ServiceFactory) -> None:
    # Each chunk comes quickly, so no single read would time out, but the body takes 0.5 s in all.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=slow_body(10, 0.05))

    async with client_for(handler) as client:
        result = await check_service(client, make_service(timeout=0.2))

    assert not result.ok
    assert result.error == "timed out after 0.2s while downloading the response"
    assert result.status_code == 200  # the headers did come in time
    assert result.ttfb_ms is not None
    assert result.latency_ms < 400  # it gave up at the deadline, not when the body ended


async def test_slow_headers_time_out(make_service: ServiceFactory) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200)

    async with client_for(handler) as client:
        result = await check_service(client, make_service(timeout=0.1))

    assert not result.ok
    assert result.error == "timed out after 0.1s"
    assert result.status_code is None
    assert result.ttfb_ms is None
    assert result.latency_ms < 500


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
