"""One HTTP check: send the request, time it, and classify the outcome."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from service_monitor import __version__
from service_monitor.catalog import ServiceConfig

USER_AGENT = f"async-service-monitor/{__version__}"


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    latency_ms: float  # time until the full response (or the failure), in milliseconds
    checked_at: datetime  # when the check started, in UTC
    status_code: int | None = None  # None when no response arrived at all
    error: str | None = None  # why the check failed; None when ok
    # Time to first byte: until the headers of the final response (after any redirects)
    # arrived, in milliseconds. None when they never did.
    ttfb_ms: float | None = None


def new_http_client() -> httpx.AsyncClient:
    """One shared client for all checks: it keeps connections alive between them."""
    return httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT})


async def check_service(client: httpx.AsyncClient, service: ServiceConfig) -> CheckResult:
    """Check one service. Never raises for network problems: they become a failed result."""
    checked_at = datetime.now(UTC)
    started = time.perf_counter()  # monotonic, unlike datetime.now(), so it is safe for timing
    status_code: int | None = None
    ttfb_ms: float | None = None
    try:
        # One deadline for the whole check. httpx's own timeout applies to each step on its own
        # (connecting, every read, every redirect), so a server that trickles its response a
        # chunk at a time would outlast it as long as it liked.
        async with (
            asyncio.timeout(service.timeout),
            client.stream(service.method, str(service.url), timeout=service.timeout) as response,
        ):
            status_code = response.status_code
            ttfb_ms = _elapsed_ms(started)
            # Download and decode the body, as a browser would, but do not keep it.
            async for _ in response.aiter_bytes():
                pass
    except (TimeoutError, httpx.TimeoutException):
        stage = "" if status_code is None else " while downloading the response"
        return CheckResult(
            ok=False,
            latency_ms=_elapsed_ms(started),
            checked_at=checked_at,
            status_code=status_code,
            ttfb_ms=ttfb_ms,
            error=f"timed out after {service.timeout:g}s{stage}",
        )
    except httpx.HTTPError as exc:  # DNS failure, refused connection, TLS or protocol error
        detail = str(exc) or "no details"
        return CheckResult(
            ok=False,
            latency_ms=_elapsed_ms(started),
            checked_at=checked_at,
            status_code=status_code,
            ttfb_ms=ttfb_ms,
            error=f"{type(exc).__name__}: {detail}",
        )

    latency_ms = _elapsed_ms(started)
    if status_code != service.expected_status:
        return CheckResult(
            ok=False,
            latency_ms=latency_ms,
            checked_at=checked_at,
            status_code=status_code,
            ttfb_ms=ttfb_ms,
            error=f"expected HTTP {service.expected_status}, got {status_code}",
        )
    return CheckResult(
        ok=True,
        latency_ms=latency_ms,
        checked_at=checked_at,
        status_code=status_code,
        ttfb_ms=ttfb_ms,
    )


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)
