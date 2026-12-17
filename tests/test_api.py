"""The HTTP layer with a fake repository: routes, validation and the dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from service_monitor.api import create_app, get_repository
from service_monitor.repository import CheckRecord, ServiceSummary
from service_monitor.settings import Settings

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

HEALTHY = ServiceSummary(
    id=1,
    name="GitHub API",
    url="https://api.github.com/",
    interval_seconds=30,
    last_ok=True,
    last_status_code=200,
    last_latency_ms=84.2,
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
    last_ok=None,
    last_status_code=None,
    last_latency_ms=None,
    last_error=None,
    last_checked_at=None,
    checks=0,
    uptime_pct=None,
    p95_latency_ms=None,
)


class FakeRepository:
    def __init__(self) -> None:
        self.healthy = True
        self.windows: list[timedelta] = []

    async def ping(self) -> None:
        if not self.healthy:
            raise ConnectionError("database is down")

    async def summaries(self, window: timedelta) -> list[ServiceSummary]:
        self.windows.append(window)
        return [HEALTHY, NEW]

    async def service_exists(self, service_id: int) -> bool:
        return service_id == 1

    async def recent_checks(self, service_id: int, limit: int) -> list[CheckRecord]:
        record = CheckRecord(checked_at=NOW, ok=True, status_code=200, latency_ms=84.2, error=None)
        return [record][:limit]


@pytest.fixture
def repository() -> FakeRepository:
    return FakeRepository()


@pytest.fixture
def client(repository: FakeRepository) -> TestClient:
    app = create_app(Settings(), start_monitoring=False)
    app.dependency_overrides[get_repository] = lambda: repository
    return TestClient(app)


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


def test_checks_of_an_unknown_service_are_404(client: TestClient) -> None:
    assert client.get("/api/services/99/checks").status_code == 404


def test_dashboard_shows_every_service(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "GitHub API" in response.text
    assert "99.17 %" in response.text
    assert "No data yet" in response.text
    assert visible_rows(response.text) == ["GitHub API", "Fresh service"]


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


class _Rows(HTMLParser):
    """Collects the service rows of the dashboard and the text a browser would show."""

    def __init__(self) -> None:
        super().__init__()
        self.visible: list[str] = []
        self.text: list[str] = []
        self._hidden_depth = 0  # > 0 inside a hidden element or a script

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        hidden = "hidden" in attributes or tag == "script"
        if tag == "tr" and "data-name" in attributes and not hidden:
            self.visible.append(attributes["data-name"] or "")
        if self._hidden_depth or hidden:
            self._hidden_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_depth:
            self._hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.text.append(data)


def visible_rows(html: str) -> list[str]:
    parser = _Rows()
    parser.feed(html)
    return parser.visible


def visible_text(html: str) -> str:
    parser = _Rows()
    parser.feed(html)
    return "".join(parser.text)
