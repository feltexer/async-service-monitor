"""Alerts when a service goes down or comes back: always logged, optionally sent to a webhook."""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

from service_monitor.catalog import ServiceConfig
from service_monitor.checker import CheckResult

log = logging.getLogger(__name__)


class Notifier(Protocol):
    async def service_changed(self, service: ServiceConfig, result: CheckResult) -> None: ...


def format_alert(service: ServiceConfig, result: CheckResult) -> str:
    if result.ok:
        return f"[UP] {service.name} is back up ({result.latency_ms:.0f} ms)"
    return f"[DOWN] {service.name} is down: {result.error}"


class LogNotifier:
    async def service_changed(self, service: ServiceConfig, result: CheckResult) -> None:
        level = logging.INFO if result.ok else logging.WARNING
        log.log(level, format_alert(service, result))


class WebhookNotifier:
    """Posts {"text": ...}: the payload Slack and Mattermost incoming webhooks accept."""

    def __init__(self, client: httpx.AsyncClient, url: str) -> None:
        self._client = client
        self._url = url

    async def service_changed(self, service: ServiceConfig, result: CheckResult) -> None:
        try:
            response = await self._client.post(
                self._url, json={"text": format_alert(service, result)}, timeout=10
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            # A broken webhook must not stop the monitoring itself.
            log.warning("Alert webhook failed: %s", exc)
