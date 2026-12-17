"""HTTP layer: a JSON API and a server-rendered dashboard.

The scheduler runs as a background task in the same process, started and stopped by the
application's lifespan, so one container does the whole job.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from service_monitor import __version__
from service_monitor.catalog import load_services
from service_monitor.checker import check_service, new_http_client
from service_monitor.notifier import LogNotifier, Notifier, WebhookNotifier
from service_monitor.repository import CheckRecord, Repository, ServiceSummary
from service_monitor.scheduler import Scheduler
from service_monitor.settings import Settings

log = logging.getLogger(__name__)

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")

router = APIRouter()


def create_app(settings: Settings | None = None, *, start_monitoring: bool = True) -> FastAPI:
    """Build the application. Tests pass start_monitoring=False and inject a fake repository."""
    app = FastAPI(
        title="Async Service Monitor",
        version=__version__,
        lifespan=_lifespan if start_monitoring else None,
    )
    app.state.settings = settings or Settings()
    app.include_router(router)
    return app


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    if not settings.database_url:
        raise RuntimeError("MONITOR_DATABASE_URL is not set")
    services = load_services(settings.services_file)

    repository = await Repository.connect(settings.database_url)
    try:
        await repository.apply_schema()
        services_by_id = await repository.sync_services(services)
        async with new_http_client() as client:
            notifiers: list[Notifier] = [LogNotifier()]
            if settings.alert_webhook_url:
                notifiers.append(WebhookNotifier(client, settings.alert_webhook_url))
            scheduler = Scheduler(
                services_by_id,
                functools.partial(check_service, client),
                repository,
                notifiers,
                settings.max_concurrency,
            )
            app.state.repository = repository
            task = asyncio.create_task(scheduler.run_forever(), name="scheduler")
            log.info("Monitoring %d services", len(services_by_id))
            try:
                yield  # the application serves requests here
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
    finally:
        await repository.close()


def get_repository(request: Request) -> Repository:
    repository: Repository = request.app.state.repository
    return repository


RepositoryDep = Annotated[Repository, Depends(get_repository)]
WindowHours = Annotated[int, Query(ge=1, le=24 * 30, description="Statistics window, in hours.")]


@router.get("/health")
async def health(repository: RepositoryDep) -> dict[str, str]:
    try:
        await repository.ping()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ok"}


@router.get("/api/services")
async def list_services(
    repository: RepositoryDep, window_hours: WindowHours = 24
) -> list[ServiceSummary]:
    return await repository.summaries(timedelta(hours=window_hours))


@router.get("/api/services/{service_id}/checks")
async def service_checks(
    service_id: int,
    repository: RepositoryDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> list[CheckRecord]:
    if not await repository.service_exists(service_id):
        raise HTTPException(status_code=404, detail="service not found")
    return await repository.recent_checks(service_id, limit)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(
    request: Request,
    repository: RepositoryDep,
    window_hours: WindowHours = 24,
    q: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    services = await repository.summaries(timedelta(hours=window_hours))
    query = q.strip()
    # Every row is rendered and the ones that do not match are hidden, so the page script can
    # filter as the user types; without the script the search still works on submit.
    hidden_ids = {service.id for service in services if not matches(service, query)}
    return TEMPLATES.TemplateResponse(
        request,
        "dashboard.html",
        {
            "services": services,
            "window_hours": window_hours,
            "query": query,
            "hidden_ids": hidden_ids,
        },
    )


def matches(service: ServiceSummary, query: str) -> bool:
    """Case-insensitive substring search in the name or the URL, as the dashboard script does."""
    needle = query.lower()
    return needle in service.name.lower() or needle in service.url.lower()
