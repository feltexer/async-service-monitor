"""One HTTP check: send the request, time it, and classify the outcome."""

from __future__ import annotations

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


def new_http_client() -> httpx.AsyncClient:
    """One shared client for all checks: it keeps connections alive between them."""
    return httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": USER_AGENT})


async def check_service(client: httpx.AsyncClient, service: ServiceConfig) -> CheckResult:
    """Check one service. Never raises for network problems: they become a failed result."""
    checked_at = datetime.now(UTC)
    started = time.perf_counter()  # monotonic, unlike datetime.now(), so it is safe for timing
    try:
        response = await client.request(service.method, str(service.url), timeout=service.timeout)
    except httpx.TimeoutException:
        return CheckResult(
            ok=False,
            latency_ms=_elapsed_ms(started),
            checked_at=checked_at,
            error=f"timed out after {service.timeout:g}s",
        )
    except httpx.HTTPError as exc:  # DNS failure, refused connection, TLS or protocol error
        detail = str(exc) or "no details"
        return CheckResult(
            ok=False,
            latency_ms=_elapsed_ms(started),
            checked_at=checked_at,
            error=f"{type(exc).__name__}: {detail}",
        )

    latency_ms = _elapsed_ms(started)
    if response.status_code != service.expected_status:
        return CheckResult(
            ok=False,
            latency_ms=latency_ms,
            checked_at=checked_at,
            status_code=response.status_code,
            error=f"expected HTTP {service.expected_status}, got {response.status_code}",
        )
    return CheckResult(
        ok=True, latency_ms=latency_ms, checked_at=checked_at, status_code=response.status_code
    )


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)
