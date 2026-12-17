"""The HTTP layer with a fake repository and scheduler: routes, validation and the dashboard."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

import pytest
from fastapi.testclient import TestClient

from service_monitor.api import create_app, get_repository, get_scheduler
from service_monitor.catalog import ServiceConfig
from service_monitor.repository import (
    EMPTY_BUCKET,
    CheckRecord,
    DuplicateServiceError,
    HistoryBucket,
    ServiceInFileError,
    ServiceNotFoundError,
    ServiceSummary,
)
from service_monitor.settings import Settings

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

HEALTHY = ServiceSummary(
    id=1,
    name="GitHub API",
    url="https://api.github.com/",
    interval_seconds=30,
    source="file",
    last_ok=True,
    last_status_code=200,
    last_latency_ms=84.2,
    last_ttfb_ms=61.0,
    last_error=None,
    last_checked_at=NOW,
    checks=120,
    uptime_pct=99.17,
    p95_latency_ms=140.0,
)
NEW = ServiceSummary(
    id=2,
    name="Fresh service",
    url="https://fresh.example.com/",
    interval_seconds=60,
    source="ui",
    last_ok=None,
    last_status_code=None,
    last_latency_ms=None,
    last_ttfb_ms=None,
    last_error=None,
    last_checked_at=None,
    checks=0,
    uptime_pct=None,
    p95_latency_ms=None,
)

# One partly failed bucket at the end, and two buckets of latency to draw a sparkline from.
HEALTHY_HISTORY = [EMPTY_BUCKET] * 22 + [
    HistoryBucket(checks=60, failed=0, avg_latency_ms=80.0),
    HistoryBucket(checks=60, failed=1, avg_latency_ms=90.0),
]


class FakeRepository:
    def __init__(self) -> None:
        self.healthy = True
        self.windows: list[timedelta] = []
        self.history_calls: list[tuple[timedelta, int]] = []

    async def ping(self) -> None:
        if not self.healthy:
            raise ConnectionError("database is down")

    async def summaries(self, window: timedelta) -> list[ServiceSummary]:
        self.windows.append(window)
        return [HEALTHY, NEW]

    async def history(self, window: timedelta, buckets: int) -> dict[int, list[HistoryBucket]]:
        self.history_calls.append((window, buckets))
        return {HEALTHY.id: HEALTHY_HISTORY}

    async def service_exists(self, service_id: int) -> bool:
        return service_id == 1

    async def recent_checks(self, service_id: int, limit: int) -> list[CheckRecord]:
        record = CheckRecord(
            checked_at=NOW, ok=True, status_code=200, latency_ms=84.2, ttfb_ms=61.0, error=None
        )
        return [record][:limit]

    async def add_service(self, service: ServiceConfig) -> int:
        if service.name in (HEALTHY.name, NEW.name):
            raise DuplicateServiceError(service.name)
        return 3

    async def remove_service(self, service_id: int) -> None:
        if service_id == HEALTHY.id:
            raise ServiceInFileError(service_id)
        if service_id != NEW.id:
            raise ServiceNotFoundError(service_id)


class FakeScheduler:
    def __init__(self) -> None:
        self.added: list[tuple[int, str]] = []
        self.removed: list[int] = []

    def add(self, service_id: int, service: ServiceConfig) -> None:
        self.added.append((service_id, service.name))

    def remove(self, service_id: int) -> None:
        self.removed.append(service_id)


@pytest.fixture
def repository() -> FakeRepository:
    return FakeRepository()


@pytest.fixture
def scheduler() -> FakeScheduler:
    return FakeScheduler()


@pytest.fixture
def client(repository: FakeRepository, scheduler: FakeScheduler) -> TestClient:
    app = create_app(Settings(), start_monitoring=False)
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[get_scheduler] = lambda: scheduler
    return TestClient(app)


def new_service(**overrides: Any) -> dict[str, Any]:
    return {"name": "Docs", "url": "https://docs.example.com", "interval": 30} | overrides


def test_health(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_reports_a_database_outage(client: TestClient, repository: FakeRepository) -> None:
    repository.healthy = False

    assert client.get("/health").status_code == 503


def test_lists_services_with_statistics(client: TestClient, repository: FakeRepository) -> None:
    response = client.get("/api/services", params={"window_hours": 6})

    assert response.status_code == 200
    body = response.json()
    assert [service["name"] for service in body] == ["GitHub API", "Fresh service"]
    assert body[0]["uptime_pct"] == 99.17
    assert body[1]["last_ok"] is None
    assert repository.windows == [timedelta(hours=6)]


@pytest.mark.parametrize("window_hours", [0, 24 * 30 + 1, "week"])
def test_rejects_a_bad_window(client: TestClient, window_hours: object) -> None:
    response = client.get("/api/services", params={"window_hours": window_hours})

    assert response.status_code == 422


def test_recent_checks_of_a_service(client: TestClient) -> None:
    response = client.get("/api/services/1/checks", params={"limit": 10})

    assert response.status_code == 200
    [check] = response.json()
    assert check["ok"] is True
    assert check["status_code"] == 200
    assert check["ttfb_ms"] == 61.0


def test_checks_of_an_unknown_service_are_404(client: TestClient) -> None:
    assert client.get("/api/services/99/checks").status_code == 404


def test_dashboard_shows_every_service(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "GitHub API" in response.text
    assert "99.17%" in response.text
    assert "61 ms" in response.text  # time to first byte
    assert "No data yet" in response.text
    assert visible_rows(response.text) == ["GitHub API", "Fresh service"]


def test_dashboard_draws_the_history_of_the_window(
    client: TestClient, repository: FakeRepository
) -> None:
    response = client.get("/", params={"window_hours": 6})

    assert repository.history_calls == [(timedelta(hours=6), 24)]
    assert response.text.count('<span class="partial"') == 1  # the bucket with a failed check
    assert response.text.count('<span class="up"') == 1
    assert '<svg class="spark up"' in response.text  # GitHub API: two buckets of latency
    assert "Each bar is 15 min" in visible_text(response.text)


def test_dashboard_window_links_keep_the_search(client: TestClient) -> None:
    response = client.get("/", params={"q": "git", "window_hours": 168})

    assert 'href="?window_hours=1&amp;q=git"' in response.text
    assert 'href="?q=git"' in response.text  # 24 h is the default, so it is left out
    assert 'href="?window_hours=168&amp;q=git" data-window aria-current="page"' in response.text


def test_dashboard_loads_nothing_from_other_sites(client: TestClient) -> None:
    page = client.get("/").text
    loaded = re.findall(r'<(?:link|script|img)\b[^>]*?\b(?:href|src)="([^"]*)"', page)
    loaded += re.findall(r'url\("([^"]*)"\)', page)  # @font-face in the stylesheet

    assert len(loaded) == 5  # the icon, two preloads, two fonts
    assert [url for url in loaded if not url.startswith(("/", "data:"))] == []


def test_the_fonts_of_the_dashboard_are_served(client: TestClient) -> None:
    fonts = set(re.findall(r'"(/static/fonts/[^"]+)"', client.get("/").text))

    assert fonts == {"/static/fonts/Geist-Variable.woff2", "/static/fonts/GeistMono-Variable.woff2"}
    for path in sorted(fonts):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"] == "font/woff2"
        assert response.content[:4] == b"wOF2"


def test_dashboard_theme_switch_needs_the_script(client: TestClient) -> None:
    page = client.get("/").text
    switch = re.search(r'<button id="theme-toggle"[^>]*>', page)

    assert switch is not None
    assert 'role="switch"' in switch[0]
    assert "hidden" in switch[0]  # shown by the page script
    assert "color-scheme: light dark;" in page  # without the script, the system theme applies


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("github", ["GitHub API"]),  # by name, any case
        ("FRESH.EXAMPLE", ["Fresh service"]),  # by URL
        ("  https://  ", ["GitHub API", "Fresh service"]),  # surrounding spaces are ignored
        ("", ["GitHub API", "Fresh service"]),
    ],
)
def test_dashboard_search_hides_services_that_do_not_match(
    client: TestClient, query: str, expected: list[str]
) -> None:
    response = client.get("/", params={"q": query})

    assert response.status_code == 200
    assert visible_rows(response.text) == expected
    assert "No services match" not in visible_text(response.text)


def test_dashboard_search_without_matches(client: TestClient) -> None:
    response = client.get("/", params={"q": "<script>alert(1)</script>"})

    assert visible_rows(response.text) == []
    assert "No services match “<script>alert(1)</script>”" in visible_text(response.text)
    assert "<script>alert(1)" not in response.text  # the query is escaped, never markup


def test_dashboard_rejects_an_overlong_search(client: TestClient) -> None:
    assert client.get("/", params={"q": "x" * 201}).status_code == 422


def test_dashboard_offers_remove_only_for_services_added_from_it(client: TestClient) -> None:
    page = parse(client.get("/").text)

    # The file's services are removed from the file; the page says so instead of a button.
    assert page.removable == ["Fresh service"]
    assert "services.toml" in "".join(page.text)


def test_adds_a_service(client: TestClient, scheduler: FakeScheduler) -> None:
    response = client.post("/api/services", json=new_service())

    assert response.status_code == 201
    body = response.json()
    assert body["id"] == 3
    assert body["url"] == "https://docs.example.com/"
    assert body["method"] == "GET"  # defaults are filled in
    assert scheduler.added == [(3, "Docs")]  # monitored right away, no restart


def test_adding_a_taken_name_is_a_conflict(client: TestClient, scheduler: FakeScheduler) -> None:
    response = client.post("/api/services", json=new_service(name="GitHub API"))

    assert response.status_code == 409
    assert "already monitored" in response.json()["detail"]
    assert scheduler.added == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "ftp://files.example.com"},
        {"interval": 2},
        {"interval": 10, "timeout": 10},
        {"name": ""},
        {"colour": "blue"},
    ],
)
def test_adding_an_invalid_service_is_rejected(
    client: TestClient, scheduler: FakeScheduler, overrides: dict[str, Any]
) -> None:
    response = client.post("/api/services", json=new_service(**overrides))

    assert response.status_code == 422
    assert scheduler.added == []


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
def test_adding_needs_a_json_body(
    client: TestClient, scheduler: FakeScheduler, content_type: str | None
) -> None:
    # Bodies another website could send without a CORS preflight.
    headers = {"content-type": content_type} if content_type else {}
    response = client.post(
        "/api/services",
        content=b'{"name": "Docs", "url": "https://docs.example.com"}',
        headers=headers,
    )

    assert response.status_code == 415
    assert scheduler.added == []


def test_removes_a_service_added_from_the_page(
    client: TestClient, scheduler: FakeScheduler
) -> None:
    response = client.delete(f"/api/services/{NEW.id}")

    assert response.status_code == 204
    assert scheduler.removed == [NEW.id]


def test_a_service_of_the_file_cannot_be_removed(
    client: TestClient, scheduler: FakeScheduler
) -> None:
    response = client.delete(f"/api/services/{HEALTHY.id}")

    assert response.status_code == 409
    assert "services file" in response.json()["detail"]
    assert scheduler.removed == []


def test_removing_an_unknown_service_is_404(client: TestClient, scheduler: FakeScheduler) -> None:
    assert client.delete("/api/services/99").status_code == 404
    assert scheduler.removed == []


class _Page(HTMLParser):
    """What a browser would show of the dashboard: rows, text, and which rows can be removed."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.visible: list[str] = []
        self.removable: list[str] = []
        self.text: list[str] = []
        self._row: str | None = None
        self._hidden_depth = 0  # > 0 inside a hidden element or a script

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "tr" and "data-name" in attributes:
            self._row = attributes["data-name"]
            if "hidden" not in attributes:
                self.visible.append(self._row or "")
        if tag == "button" and attributes.get("class") == "remove" and self._row:
            self.removable.append(self._row)  # shown by the page script
        if tag in self.VOID:
            return  # no end tag follows
        if self._hidden_depth or "hidden" in attributes or tag == "script":
            self._hidden_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_depth:
            self._hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.text.append(data)


def parse(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    return page


def visible_rows(html: str) -> list[str]:
    return parse(html).visible


def visible_text(html: str) -> str:
    return "".join(parse(html).text)
