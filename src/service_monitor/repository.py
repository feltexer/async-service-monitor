"""PostgreSQL access through an asyncpg connection pool. All SQL of the project lives here."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import CheckResult

SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")

_UPSERT_SERVICE = """
INSERT INTO services (name, url, method, expected_status, interval_seconds, timeout_seconds)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (name) DO UPDATE SET
    url = EXCLUDED.url,
    method = EXCLUDED.method,
    expected_status = EXCLUDED.expected_status,
    interval_seconds = EXCLUDED.interval_seconds,
    timeout_seconds = EXCLUDED.timeout_seconds,
    active = TRUE
RETURNING id
"""

_INSERT_CHECK = """
INSERT INTO checks (service_id, checked_at, ok, status_code, latency_ms, error)
VALUES ($1, $2, $3, $4, $5, $6)
"""

# One row per active service: its latest check (whenever it was) and statistics over the window.
# p95 latency counts successful checks only: a timeout says "down", not "slow".
_SUMMARY = """
SELECT s.id,
       s.name,
       s.url,
       s.interval_seconds,
       latest.ok          AS last_ok,
       latest.status_code AS last_status_code,
       latest.latency_ms  AS last_latency_ms,
       latest.error       AS last_error,
       latest.checked_at  AS last_checked_at,
       stats.checks,
       stats.uptime_pct,
       stats.p95_latency_ms
FROM services AS s
LEFT JOIN LATERAL (
    SELECT c.ok, c.status_code, c.latency_ms, c.error, c.checked_at
    FROM checks AS c
    WHERE c.service_id = s.id
    ORDER BY c.checked_at DESC
    LIMIT 1
) AS latest ON TRUE
CROSS JOIN LATERAL (
    SELECT count(*) AS checks,
           round(100.0 * avg(c.ok::int), 2) AS uptime_pct,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY c.latency_ms)
               FILTER (WHERE c.ok) AS p95_latency_ms
    FROM checks AS c
    WHERE c.service_id = s.id
      AND c.checked_at >= now() - $1::interval
) AS stats
WHERE s.active
ORDER BY s.name
"""

_RECENT_CHECKS = """
SELECT checked_at, ok, status_code, latency_ms, error
FROM checks
WHERE service_id = $1
ORDER BY checked_at DESC
LIMIT $2
"""


@dataclass(frozen=True)
class ServiceSummary:
    id: int
    name: str
    url: str
    interval_seconds: int
    last_ok: bool | None
    last_status_code: int | None
    last_latency_ms: float | None
    last_error: str | None
    last_checked_at: datetime | None
    checks: int  # checks inside the statistics window
    uptime_pct: float | None  # None while the window holds no checks
    p95_latency_ms: float | None


@dataclass(frozen=True)
class CheckRecord:
    checked_at: datetime
    ok: bool
    status_code: int | None
    latency_ms: float
    error: str | None


class Repository:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> Repository:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10)
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def apply_schema(self) -> None:
        await self._pool.execute(SCHEMA_SQL)

    async def ping(self) -> None:
        await self._pool.fetchval("SELECT 1")

    async def sync_services(self, services: Sequence[ServiceConfig]) -> dict[int, ServiceConfig]:
        """Upsert the configured services and deactivate the ones no longer in the file.

        Returns the services keyed by their database id. It runs in one transaction, so the
        table never shows a half-applied file.
        """
        by_id: dict[int, ServiceConfig] = {}
        # Take one connection from the pool and open a transaction on it.
        async with self._pool.acquire() as conn, conn.transaction():
            for service in services:
                service_id = await conn.fetchval(
                    _UPSERT_SERVICE,
                    service.name,
                    str(service.url),
                    service.method,
                    service.expected_status,
                    service.interval,
                    service.timeout,
                )
                by_id[int(service_id)] = service
            await conn.execute(
                "UPDATE services SET active = (name = ANY($1::text[]))",
                [service.name for service in services],
            )
        return by_id

    async def record_check(self, service_id: int, result: CheckResult) -> None:
        await self._pool.execute(
            _INSERT_CHECK,
            service_id,
            result.checked_at,
            result.ok,
            result.status_code,
            result.latency_ms,
            result.error,
        )

    async def summaries(self, window: timedelta) -> list[ServiceSummary]:
        rows = await self._pool.fetch(_SUMMARY, window)
        return [
            ServiceSummary(
                id=row["id"],
                name=row["name"],
                url=row["url"],
                interval_seconds=row["interval_seconds"],
                last_ok=row["last_ok"],
                last_status_code=row["last_status_code"],
                last_latency_ms=row["last_latency_ms"],
                last_error=row["last_error"],
                last_checked_at=row["last_checked_at"],
                checks=row["checks"],
                # round() returns NUMERIC, which asyncpg hands over as Decimal.
                uptime_pct=_to_float(row["uptime_pct"]),
                p95_latency_ms=_to_float(row["p95_latency_ms"]),
            )
            for row in rows
        ]

    async def service_exists(self, service_id: int) -> bool:
        found = await self._pool.fetchval("SELECT 1 FROM services WHERE id = $1", service_id)
        return found is not None

    async def recent_checks(self, service_id: int, limit: int) -> list[CheckRecord]:
        rows = await self._pool.fetch(_RECENT_CHECKS, service_id, limit)
        return [
            CheckRecord(
                checked_at=row["checked_at"],
                ok=row["ok"],
                status_code=row["status_code"],
                latency_ms=row["latency_ms"],
                error=row["error"],
            )
            for row in rows
        ]


def _to_float(value: Any) -> float | None:
    return None if value is None else float(value)
