"""HTTP layer: a JSON API and a server-rendered dashboard.

The scheduler runs as a background task in the same process, started and stopped by the
application's lifespan, so one container does the whole job.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import mimetypes
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from service_monitor import __version__, view
from service_monitor.catalog import ServiceConfig, load_services
from service_monitor.checker import check_service, new_http_client
from service_monitor.notifier import LogNotifier, Notifier, WebhookNotifier
from service_monitor.repository import (
    CheckRecord,
    DuplicateServiceError,
    HistoryBucket,
    Repository,
    ServiceInFileError,
    ServiceNotFoundError,
    ServiceSummary,
)
from service_monitor.scheduler import Scheduler
from service_monitor.settings import Settings

log = logging.getLogger(__name__)

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
TEMPLATES.env.filters.update(view.FILTERS)
# The dashboard's fonts, so the page needs nothing from another site. Python 3.12 knows no type
# for .woff2, and the slim image has no /etc/mime.types to supply one: without this line the
# fonts would be served as application/octet-stream.
STATIC = Path(__file__).parent / "static"
mimetypes.add_type("font/woff2", ".woff2")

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
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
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
        # The file's services, then the ones added from the dashboard; a name is never in both.
        services_by_id = await repository.sync_services(services) | await repository.ui_services()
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
            app.state.scheduler = scheduler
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


def get_scheduler(request: Request) -> Scheduler:
    scheduler: Scheduler = request.app.state.scheduler
    return scheduler


def require_json(request: Request) -> None:
    """Accept a body only when it is declared as JSON.

    A browser sends a cross-site JSON request only after a CORS preflight, which this API never
    approves, so another website cannot add services through the visitor's browser. Without
    this check FastAPI would also parse a body sent with no Content-Type, which needs no
    preflight.
    """
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(status_code=415, detail="send the service as application/json")


RepositoryDep = Annotated[Repository, Depends(get_repository)]
SchedulerDep = Annotated[Scheduler, Depends(get_scheduler)]
WindowHours = Annotated[int, Query(ge=1, le=24 * 30, description="Statistics window, in hours.")]


class CreatedService(ServiceConfig):
    """A service as it was added, with its id."""

    id: int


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


@router.post(
    "/api/services",
    status_code=201,
    dependencies=[Depends(require_json)],
    responses={
        409: {"description": "An active service already has this name"},
        415: {"description": "The body is not declared as application/json"},
    },
)
async def add_service(
    service: ServiceConfig, repository: RepositoryDep, scheduler: SchedulerDep
) -> CreatedService:
    """Start monitoring a service. It is stored in the database and survives restarts."""
    try:
        service_id = await repository.add_service(service)
    except DuplicateServiceError as exc:
        raise HTTPException(
            status_code=409, detail=f"a service named {service.name!r} is already monitored"
        ) from exc
    scheduler.add(service_id, service)
    log.info("Added %s (%s) from the API", service.name, service.url)
    return CreatedService(id=service_id, **service.model_dump())


@router.delete(
    "/api/services/{service_id}",
    status_code=204,
    responses={
        404: {"description": "No active service has this id"},
        409: {"description": "The service is listed in the services file"},
    },
)
async def remove_service(
    service_id: int, repository: RepositoryDep, scheduler: SchedulerDep
) -> None:
    """Stop monitoring a service added through the API. Its history is kept."""
    try:
        await repository.remove_service(service_id)
    except ServiceNotFoundError as exc:
        raise HTTPException(status_code=404, detail="service not found") from exc
    except ServiceInFileError as exc:
        raise HTTPException(
            status_code=409,
            detail="this service is listed in the services file; remove it from the file",
        ) from exc
    scheduler.remove(service_id)
    log.info("Removed service %d from the API", service_id)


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
    window = timedelta(hours=window_hours)
    services, history = await asyncio.gather(
        repository.summaries(window), repository.history(window, view.BUCKETS)
    )
    context = dashboard_context(services, history, window_hours, q.strip(), datetime.now(UTC))
    return TEMPLATES.TemplateResponse(request, "dashboard.html", context)


def dashboard_context(
    services: list[ServiceSummary],
    history: dict[int, list[HistoryBucket]],
    window_hours: int,
    query: str,
    now: datetime,
) -> dict[str, Any]:
    """What dashboard.html needs. The static demo (demo.py) renders the same, with sample data."""
    window = timedelta(hours=window_hours)
    # Every row is rendered and the ones that do not match are hidden, so the page script can
    # filter as the user types; without the script the search still works on submit.
    hidden_ids = {service.id for service in services if not matches(service, query)}
    return {
        "rows": view.rows(services, history, window, now),
        "overview": view.overview(services),
        "window_label": view.duration(window),
        "bucket_label": view.duration(window / view.BUCKETS),
        "window_links": view.window_links(window_hours, query),
        "window_hours": window_hours,
        "query": query,
        "hidden_ids": hidden_ids,
        "static_url": "/static",
        "demo": None,  # demo.Demo on the static demo's pages
        "new_row": None,  # on the demo: the row its page script copies for a service added there
    }


def matches(service: ServiceSummary, query: str) -> bool:
    """Case-insensitive substring search in the name or the URL, as the dashboard script does."""
    needle = query.lower()
    return needle in service.name.lower() or needle in service.url.lower()
