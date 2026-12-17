"""PostgreSQL access through an asyncpg connection pool. All SQL of the project lives here."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import asyncpg

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import CheckResult

SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")

Source = Literal["file", "ui"]

# The file is the authority on its services: it also takes over one added from the dashboard
# under the same name.
_UPSERT_FILE_SERVICE = """
INSERT INTO services (name, url, method, expected_status, interval_seconds, timeout_seconds, source)
VALUES ($1, $2, $3, $4, $5, $6, 'file')
ON CONFLICT (name) DO UPDATE SET
    url = EXCLUDED.url,
    method = EXCLUDED.method,
    expected_status = EXCLUDED.expected_status,
    interval_seconds = EXCLUDED.interval_seconds,
    timeout_seconds = EXCLUDED.timeout_seconds,
    source = 'file',
    active = TRUE
RETURNING id
"""

# A removed service of the same name comes back with its history; an active one is a clash,
# and then the WHERE leaves the row alone and nothing is returned.
_INSERT_UI_SERVICE = """
INSERT INTO services (name, url, method, expected_status, interval_seconds, timeout_seconds, source)
VALUES ($1, $2, $3, $4, $5, $6, 'ui')
ON CONFLICT (name) DO UPDATE SET
    url = EXCLUDED.url,
    method = EXCLUDED.method,
    expected_status = EXCLUDED.expected_status,
    interval_seconds = EXCLUDED.interval_seconds,
    timeout_seconds = EXCLUDED.timeout_seconds,
    source = 'ui',
    active = TRUE
WHERE NOT services.active
RETURNING id
"""

_UI_SERVICES = """
SELECT id, name, url, method, expected_status, interval_seconds, timeout_seconds
FROM services
WHERE active AND source = 'ui'
ORDER BY id
"""


class DuplicateServiceError(Exception):
    """An active service already has this name."""


class ServiceNotFoundError(LookupError):
    """No active service has this id."""


class ServiceInFileError(Exception):
    """The service is listed in the services file, so only the file can remove it."""


_INSERT_CHECK = """
INSERT INTO checks (service_id, checked_at, ok, status_code, latency_ms, error, ttfb_ms)
VALUES ($1, $2, $3, $4, $5, $6, $7)
"""

# One row per active service: its latest check (whenever it was) and statistics over the window.
# p95 latency counts successful checks only: a timeout says "down", not "slow".
_SUMMARY = """
SELECT s.id,
       s.name,
       s.url,
       s.interval_seconds,
       s.source,
       latest.ok          AS last_ok,
       latest.status_code AS last_status_code,
       latest.latency_ms  AS last_latency_ms,
       latest.ttfb_ms     AS last_ttfb_ms,
       latest.error       AS last_error,
       latest.checked_at  AS last_checked_at,
       stats.checks,
       stats.uptime_pct,
       stats.p95_latency_ms
FROM services AS s
LEFT JOIN LATERAL (
    SELECT c.ok, c.status_code, c.latency_ms, c.ttfb_ms, c.error, c.checked_at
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

# The window cut into $2 equal buckets, per active service: the dashboard's uptime bars and
# latency sparklines. width_bucket numbers the buckets 1..$2 from the window's start; a check
# stamped a moment after now() would get $2 + 1, so LEAST folds it into the last bucket.
_HISTORY = """
SELECT s.id AS service_id, h.bucket, h.checks, h.failed, h.avg_latency_ms
FROM services AS s
CROSS JOIN LATERAL (
    SELECT LEAST(
               width_bucket(
                   extract(epoch FROM c.checked_at),
                   extract(epoch FROM now() - $1::interval),
                   extract(epoch FROM now()),
                   $2
               ),
               $2
           ) - 1 AS bucket,
           count(*) AS checks,
           count(*) FILTER (WHERE NOT c.ok) AS failed,
           avg(c.latency_ms) FILTER (WHERE c.ok) AS avg_latency_ms
    FROM checks AS c
    WHERE c.service_id = s.id
      AND c.checked_at >= now() - $1::interval
    GROUP BY 1
) AS h
WHERE s.active
"""

_RECENT_CHECKS = """
SELECT checked_at, ok, status_code, latency_ms, ttfb_ms, error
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
    source: Source
    last_ok: bool | None
    last_status_code: int | None
    last_latency_ms: float | None
    last_ttfb_ms: float | None  # time to first byte of the latest check
    last_error: str | None
    last_checked_at: datetime | None
    checks: int  # checks inside the statistics window
    uptime_pct: float | None  # None while the window holds no checks
    p95_latency_ms: float | None


@dataclass(frozen=True)
class HistoryBucket:
    """The checks of one service in one slice of the statistics window."""

    checks: int
    failed: int
    avg_latency_ms: float | None  # successful checks only; None when none succeeded


EMPTY_BUCKET = HistoryBucket(checks=0, failed=0, avg_latency_ms=None)


@dataclass(frozen=True)
class CheckRecord:
    checked_at: datetime
    ok: bool
    status_code: int | None
    latency_ms: float
    ttfb_ms: float | None  # None when no response arrived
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
        """Upsert the services of the file and deactivate the ones no longer in it.

        Returns the file's services keyed by their database id. Services added from the dashboard
        are left alone. It runs in one transaction, so the table never shows a half-applied file.
        """
        by_id: dict[int, ServiceConfig] = {}
        # Take one connection from the pool and open a transaction on it.
        async with self._pool.acquire() as conn, conn.transaction():
            for service in services:
                service_id = await conn.fetchval(_UPSERT_FILE_SERVICE, *_columns(service))
                by_id[int(service_id)] = service
            await conn.execute(
                "UPDATE services SET active = (name = ANY($1::text[])) WHERE source = 'file'",
                [service.name for service in services],
            )
        return by_id

    async def ui_services(self) -> dict[int, ServiceConfig]:
        """The active services added from the dashboard, keyed by id: they are monitored too."""
        rows = await self._pool.fetch(_UI_SERVICES)
        return {
            row["id"]: ServiceConfig.model_validate(
                {
                    "name": row["name"],
                    "url": row["url"],
                    "method": row["method"],
                    "expected_status": row["expected_status"],
                    "interval": row["interval_seconds"],
                    "timeout": row["timeout_seconds"],
                }
            )
            for row in rows
        }

    async def add_service(self, service: ServiceConfig) -> int:
        """Store a service added from the dashboard and return its id.

        Raises DuplicateServiceError when an active service already has the name.
        """
        service_id = await self._pool.fetchval(_INSERT_UI_SERVICE, *_columns(service))
        if service_id is None:
            raise DuplicateServiceError(service.name)
        return int(service_id)

    async def remove_service(self, service_id: int) -> None:
        """Stop monitoring a service added from the dashboard. Its history is kept.

        Raises ServiceNotFoundError for an unknown or already removed id, and ServiceInFileError
        for a service of the file, which would come back at the next start anyway.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            source = await conn.fetchval(
                "SELECT source FROM services WHERE id = $1 AND active FOR UPDATE", service_id
            )
            if source is None:
                raise ServiceNotFoundError(service_id)
            if source != "ui":
                raise ServiceInFileError(service_id)
            await conn.execute("UPDATE services SET active = FALSE WHERE id = $1", service_id)

    async def record_check(self, service_id: int, result: CheckResult) -> None:
        await self._pool.execute(
            _INSERT_CHECK,
            service_id,
            result.checked_at,
            result.ok,
            result.status_code,
            result.latency_ms,
            result.error,
            result.ttfb_ms,
        )

    async def summaries(self, window: timedelta) -> list[ServiceSummary]:
        rows = await self._pool.fetch(_SUMMARY, window)
        return [
            ServiceSummary(
                id=row["id"],
                name=row["name"],
                url=row["url"],
                interval_seconds=row["interval_seconds"],
                source=row["source"],
                last_ok=row["last_ok"],
                last_status_code=row["last_status_code"],
                last_latency_ms=row["last_latency_ms"],
                last_ttfb_ms=row["last_ttfb_ms"],
                last_error=row["last_error"],
                last_checked_at=row["last_checked_at"],
                checks=row["checks"],
                # round() returns NUMERIC, which asyncpg hands over as Decimal.
                uptime_pct=_to_float(row["uptime_pct"]),
                p95_latency_ms=_to_float(row["p95_latency_ms"]),
            )
            for row in rows
        ]

    async def history(self, window: timedelta, buckets: int) -> dict[int, list[HistoryBucket]]:
        """The window cut into equal buckets, oldest first, for each active service.

        A service with no checks in the window is left out.
        """
        rows = await self._pool.fetch(_HISTORY, window, buckets)
        by_service: dict[int, list[HistoryBucket]] = {}
        for row in rows:
            series = by_service.setdefault(row["service_id"], [EMPTY_BUCKET] * buckets)
            series[row["bucket"]] = HistoryBucket(
                checks=row["checks"],
                failed=row["failed"],
                avg_latency_ms=row["avg_latency_ms"],
            )
        return by_service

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
                ttfb_ms=row["ttfb_ms"],
                error=row["error"],
            )
            for row in rows
        ]


def _columns(service: ServiceConfig) -> tuple[str, str, str, int, int, float]:
    """The values of the six service columns, in the order the upserts take them."""
    return (
        service.name,
        str(service.url),
        service.method,
        service.expected_status,
        service.interval,
        service.timeout,
    )


def _to_float(value: Any) -> float | None:
    return None if value is None else float(value)
