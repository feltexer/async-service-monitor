"""The repository against a real PostgreSQL.

Skipped unless MONITOR_TEST_DATABASE_URL points at a database these tests may wipe, for example
the Compose one: postgresql://monitor:monitor@127.0.0.1:5433/monitor. CI runs them.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import CheckResult
from service_monitor.repository import Repository

DATABASE_URL = os.getenv("MONITOR_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DATABASE_URL, reason="set MONITOR_TEST_DATABASE_URL to run the database tests"
)

ServiceFactory = Callable[..., ServiceConfig]


@pytest.fixture
async def repository() -> AsyncIterator[Repository]:
    assert DATABASE_URL is not None
    repo = await Repository.connect(DATABASE_URL)
    await repo.apply_schema()
    conn = await asyncpg.connect(DATABASE_URL)
    try:
        await conn.execute("TRUNCATE checks, services RESTART IDENTITY")
    finally:
        await conn.close()
    yield repo
    await repo.close()


def check(ok: bool, latency_ms: float, minutes_ago: float) -> CheckResult:
    return CheckResult(
        ok=ok,
        latency_ms=latency_ms,
        checked_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        status_code=200 if ok else None,
        error=None if ok else "timed out after 5s",
    )


async def test_schema_can_be_applied_again(repository: Repository) -> None:
    await repository.apply_schema()


async def test_sync_keeps_ids_and_deactivates_removed_services(
    repository: Repository, make_service: ServiceFactory
) -> None:
    first = await repository.sync_services([make_service("A"), make_service("B")])
    a_id = next(service_id for service_id, s in first.items() if s.name == "A")

    second = await repository.sync_services([make_service("A", interval=45)])

    assert list(second) == [a_id]
    summaries = await repository.summaries(timedelta(hours=1))
    assert [(s.name, s.interval_seconds) for s in summaries] == [("A", 45)]


async def test_summary_computes_uptime_and_p95(
    repository: Repository, make_service: ServiceFactory
) -> None:
    [service_id] = await repository.sync_services([make_service("A")])
    for result in [
        check(True, 100.0, minutes_ago=4),
        check(True, 200.0, minutes_ago=3),
        check(False, 5000.0, minutes_ago=2),
        check(True, 300.0, minutes_ago=1),
    ]:
        await repository.record_check(service_id, result)

    [summary] = await repository.summaries(timedelta(hours=1))

    assert summary.checks == 4
    assert summary.uptime_pct == 75.0
    # Successful checks only (100, 200, 300): the timeout does not count as latency.
    assert summary.p95_latency_ms == pytest.approx(290.0)
    assert summary.last_ok is True
    assert summary.last_latency_ms == 300.0


async def test_old_checks_fall_outside_the_window(
    repository: Repository, make_service: ServiceFactory
) -> None:
    [service_id] = await repository.sync_services([make_service("A")])
    await repository.record_check(service_id, check(False, 5000.0, minutes_ago=180))

    [summary] = await repository.summaries(timedelta(hours=1))

    assert summary.checks == 0
    assert summary.uptime_pct is None
    assert summary.last_ok is False  # the latest check is shown whatever its age


async def test_recent_checks_newest_first(
    repository: Repository, make_service: ServiceFactory
) -> None:
    [service_id] = await repository.sync_services([make_service("A")])
    for minutes_ago in (3, 2, 1):
        await repository.record_check(service_id, check(True, 10.0 * minutes_ago, minutes_ago))

    records = await repository.recent_checks(service_id, limit=2)

    assert [record.latency_ms for record in records] == [10.0, 20.0]
    assert await repository.service_exists(service_id)
    assert not await repository.service_exists(service_id + 1)
