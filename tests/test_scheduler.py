"""The scheduler with a scripted checker and in-memory fakes: no network, no database."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import CheckResult
from service_monitor.scheduler import Checker, Scheduler

ServiceFactory = Callable[..., ServiceConfig]


def result(ok: bool) -> CheckResult:
    return CheckResult(
        ok=ok,
        latency_ms=12.5,
        checked_at=datetime.now(UTC),
        status_code=200 if ok else 503,
        error=None if ok else "expected HTTP 200, got 503",
    )


def scripted(*outcomes: bool) -> Checker:
    """A checker that returns the given outcomes one by one."""
    queue = list(outcomes)

    async def check(service: ServiceConfig) -> CheckResult:
        return result(queue.pop(0))

    return check


async def always_up(service: ServiceConfig) -> CheckResult:
    return result(True)


class MemoryStore:
    def __init__(self) -> None:
        self.saved: list[tuple[int, CheckResult]] = []
        self.changed = asyncio.Event()  # set on every save, so a test can wait without polling

    async def record_check(self, service_id: int, result: CheckResult) -> None:
        self.saved.append((service_id, result))
        self.changed.set()


class BrokenStore:
    async def record_check(self, service_id: int, result: CheckResult) -> None:
        raise ConnectionError("database is down")


class RecordingNotifier:
    def __init__(self) -> None:
        self.events: list[tuple[str, bool]] = []

    async def service_changed(self, service: ServiceConfig, result: CheckResult) -> None:
        self.events.append((service.name, result.ok))


async def test_saves_every_check(service: ServiceConfig) -> None:
    store = MemoryStore()
    scheduler = Scheduler({7: service}, scripted(True, False), store)

    await scheduler.check_once(7, service)
    await scheduler.check_once(7, service)

    assert [(service_id, saved.ok) for service_id, saved in store.saved] == [(7, True), (7, False)]


async def test_alerts_only_when_the_state_changes(service: ServiceConfig) -> None:
    notifier = RecordingNotifier()
    checks = scripted(True, True, False, False, True)
    scheduler = Scheduler({1: service}, checks, MemoryStore(), [notifier])

    for _ in range(5):
        await scheduler.check_once(1, service)

    assert notifier.events == [("Example", False), ("Example", True)]


async def test_a_failing_first_check_alerts(service: ServiceConfig) -> None:
    notifier = RecordingNotifier()
    scheduler = Scheduler({1: service}, scripted(False), MemoryStore(), [notifier])

    await scheduler.check_once(1, service)

    assert notifier.events == [("Example", False)]


async def test_a_database_outage_does_not_stop_monitoring(
    service: ServiceConfig, caplog: pytest.LogCaptureFixture
) -> None:
    notifier = RecordingNotifier()
    scheduler = Scheduler({1: service}, scripted(False), BrokenStore(), [notifier])

    checked = await scheduler.check_once(1, service)

    assert not checked.ok
    assert notifier.events == [("Example", False)]
    assert "Could not save the check of Example" in caplog.text


async def test_limits_concurrent_checks(make_service: ServiceFactory) -> None:
    services = {number: make_service(f"Service {number}") for number in range(6)}
    active = peak = 0

    async def slow_check(service: ServiceConfig) -> CheckResult:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return result(True)

    scheduler = Scheduler(services, slow_check, MemoryStore(), max_concurrency=2)
    await asyncio.gather(*(scheduler.check_once(i, s) for i, s in services.items()))

    assert peak == 2


async def test_run_forever_checks_each_service_until_cancelled(
    make_service: ServiceFactory,
) -> None:
    store = MemoryStore()
    scheduler = Scheduler({1: make_service("A"), 2: make_service("B")}, always_up, store)

    task = asyncio.create_task(scheduler.run_forever())
    async with asyncio.timeout(2):
        while len(store.saved) < 2:
            store.changed.clear()
            await store.changed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The interval is 30 s, so each service was checked exactly once before the cancel.
    assert sorted(service_id for service_id, _ in store.saved) == [1, 2]


async def wait_for_checks(store: MemoryStore, count: int) -> None:
    async with asyncio.timeout(2):
        while len(store.saved) < count:
            store.changed.clear()
            await store.changed.wait()


async def test_services_can_be_added_and_removed_while_running(
    make_service: ServiceFactory,
) -> None:
    store = MemoryStore()
    scheduler = Scheduler({}, always_up, store)  # no services yet, and it still keeps running
    task = asyncio.create_task(scheduler.run_forever())
    await asyncio.sleep(0)
    assert not task.done()

    scheduler.add(5, make_service("Added", interval=5, timeout=1))
    await wait_for_checks(store, 1)  # checked right away, not after the first interval
    scheduler.remove(5)
    await asyncio.sleep(0.05)

    assert not task.done()  # removing one service does not end the scheduler
    assert [service_id for service_id, _ in store.saved] == [5]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_adding_a_service_again_restarts_its_only_loop(
    make_service: ServiceFactory,
) -> None:
    store = MemoryStore()
    calls = 0

    async def counting_check(service: ServiceConfig) -> CheckResult:
        nonlocal calls
        calls += 1
        return result(True)

    scheduler = Scheduler({1: make_service("A", interval=5, timeout=1)}, counting_check, store)
    task = asyncio.create_task(scheduler.run_forever())
    await wait_for_checks(store, 1)

    scheduler.remove(1)
    # Restart it with a new config under the same id: one loop, not two.
    scheduler.add(1, make_service("A", interval=5, timeout=1))
    await wait_for_checks(store, 2)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == 2
