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
from service_monitor.repository import (
    EMPTY_BUCKET,
    DuplicateServiceError,
    HistoryBucket,
    Repository,
    ServiceInFileError,
    ServiceNotFoundError,
)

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
        ttfb_ms=latency_ms / 2 if ok else None,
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
    assert summary.last_ttfb_ms == 150.0


async def test_old_checks_fall_outside_the_window(
    repository: Repository, make_service: ServiceFactory
) -> None:
    [service_id] = await repository.sync_services([make_service("A")])
    await repository.record_check(service_id, check(False, 5000.0, minutes_ago=180))

    [summary] = await repository.summaries(timedelta(hours=1))

    assert summary.checks == 0
    assert summary.uptime_pct is None
    assert summary.last_ok is False  # the latest check is shown whatever its age
    assert summary.last_ttfb_ms is None  # no response, so no first byte


async def test_history_counts_the_checks_of_each_bucket(
    repository: Repository, make_service: ServiceFactory
) -> None:
    service_id, _ = await repository.sync_services([make_service("A"), make_service("B")])
    for result in [
        check(True, 70.0, minutes_ago=90),  # before the window
        check(True, 100.0, minutes_ago=52),
        check(True, 300.0, minutes_ago=40),
        check(False, 5000.0, minutes_ago=35),
        check(True, 50.0, minutes_ago=5),
        check(True, 10.0, minutes_ago=-0.5),  # a clock a little ahead: still the last bucket
    ]:
        await repository.record_check(service_id, result)

    history = await repository.history(timedelta(hours=1), buckets=4)  # 15 minutes each

    assert list(history) == [service_id]  # B has no checks, so it is left out
    assert history[service_id] == [
        HistoryBucket(checks=1, failed=0, avg_latency_ms=100.0),
        # The failed check counts, but its 5 s timeout is not latency.
        HistoryBucket(checks=2, failed=1, avg_latency_ms=300.0),
        EMPTY_BUCKET,
        HistoryBucket(checks=2, failed=0, avg_latency_ms=30.0),
    ]


async def test_recent_checks_newest_first(
    repository: Repository, make_service: ServiceFactory
) -> None:
    [service_id] = await repository.sync_services([make_service("A")])
    for minutes_ago in (3, 2, 1):
        await repository.record_check(service_id, check(True, 10.0 * minutes_ago, minutes_ago))

    records = await repository.recent_checks(service_id, limit=2)

    assert [record.latency_ms for record in records] == [10.0, 20.0]
    assert [record.ttfb_ms for record in records] == [5.0, 10.0]
    assert await repository.service_exists(service_id)
    assert not await repository.service_exists(service_id + 1)


async def test_added_services_are_listed_and_survive_a_sync(
    repository: Repository, make_service: ServiceFactory
) -> None:
    await repository.sync_services([make_service("From file")])
    added_id = await repository.add_service(make_service("From page", interval=90))

    # A restart: the file no longer mentions anything the page added, which must stay.
    await repository.sync_services([make_service("From file")])

    assert list(await repository.ui_services()) == [added_id]
    assert (await repository.ui_services())[added_id].interval == 90
    summaries = await repository.summaries(timedelta(hours=1))
    assert [(s.name, s.source) for s in summaries] == [("From file", "file"), ("From page", "ui")]


async def test_adding_an_active_name_is_a_duplicate(
    repository: Repository, make_service: ServiceFactory
) -> None:
    await repository.sync_services([make_service("A")])
    await repository.add_service(make_service("B"))

    for name in ("A", "B"):
        with pytest.raises(DuplicateServiceError):
            await repository.add_service(make_service(name))


async def test_removing_keeps_the_history_and_adding_again_reuses_it(
    repository: Repository, make_service: ServiceFactory
) -> None:
    service_id = await repository.add_service(make_service("B"))
    await repository.record_check(service_id, check(True, 50.0, minutes_ago=1))

    await repository.remove_service(service_id)
    assert await repository.summaries(timedelta(hours=1)) == []
    assert await repository.ui_services() == {}

    again = await repository.add_service(make_service("B", interval=120))
    [summary] = await repository.summaries(timedelta(hours=1))
    assert again == service_id
    assert (summary.checks, summary.interval_seconds) == (1, 120)


async def test_only_services_added_from_the_page_can_be_removed(
    repository: Repository, make_service: ServiceFactory
) -> None:
    [file_id] = await repository.sync_services([make_service("A")])
    added_id = await repository.add_service(make_service("B"))
    await repository.remove_service(added_id)

    with pytest.raises(ServiceInFileError):
        await repository.remove_service(file_id)
    with pytest.raises(ServiceNotFoundError):
        await repository.remove_service(added_id)  # already removed
    with pytest.raises(ServiceNotFoundError):
        await repository.remove_service(added_id + 100)


async def test_the_file_takes_over_a_service_added_with_the_same_name(
    repository: Repository, make_service: ServiceFactory
) -> None:
    added_id = await repository.add_service(make_service("A"))

    by_id = await repository.sync_services([make_service("A", interval=45)])

    assert list(by_id) == [added_id]  # same row, same history
    assert await repository.ui_services() == {}
    [summary] = await repository.summaries(timedelta(hours=1))
    assert (summary.source, summary.interval_seconds) == ("file", 45)
