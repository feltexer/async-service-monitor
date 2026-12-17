"""Runs every service on its own interval, saves each result and alerts on state changes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Protocol

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import CheckResult
from service_monitor.notifier import Notifier

log = logging.getLogger(__name__)

Checker = Callable[[ServiceConfig], Awaitable[CheckResult]]


class CheckStore(Protocol):
    async def record_check(self, service_id: int, result: CheckResult) -> None: ...


class Scheduler:
    def __init__(
        self,
        services: Mapping[int, ServiceConfig],
        check: Checker,
        store: CheckStore,
        notifiers: Sequence[Notifier] = (),
        max_concurrency: int = 20,
    ) -> None:
        self._services = dict(services)  # database id -> config
        self._check = check
        self._store = store
        self._notifiers = list(notifiers)
        # Caps the number of requests in flight, so 500 services do not open 500 sockets at once.
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._last_ok: dict[int, bool] = {}
        self._group: asyncio.TaskGroup | None = None  # set while run_forever runs
        self._tasks: dict[int, asyncio.Task[None]] = {}

    async def run_forever(self) -> None:
        """Run until cancelled. Each service has its own loop: a slow one never delays another.

        Services can be added and removed while it runs.
        """
        async with asyncio.TaskGroup() as group:
            self._group = group
            try:
                for service_id, service in self._services.items():
                    self._start(service_id, service)
                # Stay up even with no services: the next one may come from the dashboard.
                await asyncio.get_running_loop().create_future()
            finally:
                self._group = None
                self._tasks.clear()

    def add(self, service_id: int, service: ServiceConfig) -> None:
        """Start checking a service right away; a service already running starts over."""
        self.remove(service_id)
        self._services[service_id] = service
        if self._group is not None:
            self._start(service_id, service)

    def remove(self, service_id: int) -> None:
        """Stop checking a service. A check in flight is abandoned."""
        self._services.pop(service_id, None)
        self._last_ok.pop(service_id, None)
        task = self._tasks.pop(service_id, None)
        if task is not None:
            task.cancel()  # the task group ignores a child that ends cancelled

    def _start(self, service_id: int, service: ServiceConfig) -> None:
        assert self._group is not None
        self._tasks[service_id] = self._group.create_task(
            self._loop(service_id, service), name=f"check {service.name}"
        )

    async def _loop(self, service_id: int, service: ServiceConfig) -> None:
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            try:
                await self.check_once(service_id, service)
            except Exception:  # a bug in one check must not stop the others (TaskGroup would)
                log.exception("Unexpected error while checking %s", service.name)
            # Subtract the time the check took, so checks start every `interval` seconds.
            await asyncio.sleep(max(0.0, service.interval - (loop.time() - started)))

    async def check_once(self, service_id: int, service: ServiceConfig) -> CheckResult:
        async with self._semaphore:
            result = await self._check(service)
        try:
            await self._store.record_check(service_id, result)
        except Exception:  # the database may be briefly unavailable; keep monitoring
            log.exception("Could not save the check of %s", service.name)
        await self._notify_on_change(service_id, service, result)
        return result

    async def _notify_on_change(
        self, service_id: int, service: ServiceConfig, result: CheckResult
    ) -> None:
        previous = self._last_ok.get(service_id)
        self._last_ok[service_id] = result.ok
        # On the first check only a failure is news; after that, every flip between up and down.
        changed = (not result.ok) if previous is None else (previous != result.ok)
        if not changed:
            return
        for notifier in self._notifiers:
            await notifier.service_changed(service, result)
