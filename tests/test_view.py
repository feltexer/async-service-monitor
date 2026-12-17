"""What the dashboard shows: pure functions, so no database and no HTTP."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from service_monitor import view
from service_monitor.repository import EMPTY_BUCKET, HistoryBucket, ServiceSummary

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

UP = ServiceSummary(
    id=1,
    name="Alpha",
    url="https://alpha.example.com/",
    interval_seconds=60,
    source="file",
    last_ok=True,
    last_status_code=200,
    last_latency_ms=120.0,
    last_ttfb_ms=80.0,
    last_error=None,
    last_checked_at=NOW,
    checks=1440,
    uptime_pct=99.93,
    p95_latency_ms=210.0,
)
DOWN = replace(UP, id=2, name="Bravo", last_ok=False, last_status_code=503, last_error="503")
NEW = replace(UP, id=3, name="Charlie", last_ok=None, last_latency_ms=None, checks=0)


def bucket(checks: int, failed: int = 0, latency: float | None = 100.0) -> HistoryBucket:
    return HistoryBucket(checks=checks, failed=failed, avg_latency_ms=latency)


@pytest.mark.parametrize(
    ("history_bucket", "state", "note"),
    [
        (EMPTY_BUCKET, "none", "no checks"),
        (bucket(60), "up", "60 checks, all up"),
        (bucket(1), "up", "1 check, all up"),
        (bucket(60, failed=2), "partial", "60 checks, 2 failed"),
        (bucket(60, failed=60, latency=None), "down", "60 checks, 60 failed"),
    ],
)
def test_a_bar_says_what_its_checks_found(
    history_bucket: HistoryBucket, state: str, note: str
) -> None:
    bar = view.bar(history_bucket, NOW, NOW + timedelta(hours=1))

    assert bar.state == state
    assert bar.title == f"Dec 17, 12:00–13:00 UTC · {note}"


def test_rows_list_the_services_that_are_down_first() -> None:
    rows = view.rows([UP, DOWN, NEW], {}, timedelta(hours=24), NOW)

    assert [(row.service.name, row.status) for row in rows] == [
        ("Bravo", "down"),
        ("Alpha", "up"),  # the rest keep the repository's order
        ("Charlie", "none"),
    ]
    assert [row.status_label for row in rows] == ["Down", "Up", "No data yet"]


def test_rows_cover_the_window_with_one_bar_per_bucket() -> None:
    history = {UP.id: [EMPTY_BUCKET] * 23 + [bucket(60)]}

    [row] = view.rows([UP], history, timedelta(hours=24), NOW)

    assert len(row.bars) == view.BUCKETS
    assert row.bars[0].title.startswith("Dec 16, 12:00–13:00 UTC")  # the window's start
    assert row.bars[-1].title.startswith("Dec 17, 11:00–12:00 UTC")  # ends now
    assert [bar.state for bar in row.bars[-2:]] == ["none", "up"]


def test_a_service_without_history_gets_empty_bars_and_no_sparkline() -> None:
    [row] = view.rows([NEW], {}, timedelta(hours=1), NOW)

    assert {bar.state for bar in row.bars} == {"none"}
    assert row.sparkline is None


def test_sparkline_needs_two_buckets_with_latency() -> None:
    assert view.sparkline([EMPTY_BUCKET, bucket(5, latency=100.0), EMPTY_BUCKET]) is None
    assert view.sparkline([bucket(5, failed=5, latency=None)] * 3) is None


def test_sparkline_draws_the_highest_latency_at_the_top() -> None:
    path = view.sparkline([bucket(5, latency=50.0), EMPTY_BUCKET, bucket(5, latency=200.0)])

    # Across the whole box; the gap in the middle is bridged. 200 ms at the top, 50 at the bottom.
    assert path == "M0.0 25.0 L96.0 3.0"


def test_sparkline_keeps_a_small_jitter_small() -> None:
    path = view.sparkline([bucket(5, latency=100.0), bucket(5, latency=101.0)])

    # The scale starts at 80 % of the top, so 1 ms moves the line by about a tenth of the box.
    assert path == "M0.0 4.1 L96.0 3.0"


def test_sparkline_of_a_flat_zero_latency() -> None:
    assert view.sparkline([bucket(5, latency=0.0)] * 2) == "M0.0 3.0 L96.0 3.0"


def test_overview_counts_states_and_takes_the_median_of_the_services_that_are_up() -> None:
    slow = replace(UP, id=4, name="Delta", last_latency_ms=400.0, checks=10)
    overview = view.overview([UP, DOWN, NEW, slow])

    assert (overview.up, overview.down, overview.no_data) == (2, 1, 1)
    assert overview.median_latency_ms == 260.0  # 120 and 400: Bravo is down, so it does not count
    assert overview.checks == 1440 + 1440 + 0 + 10
    assert overview.down_names == ["Bravo"]


def test_overview_of_no_services() -> None:
    overview = view.overview([])

    assert overview.median_latency_ms is None
    assert (overview.up, overview.down, overview.checks) == (0, 0, 0)


def test_window_links_keep_the_search_and_mark_the_current_window() -> None:
    links = view.window_links(168, "git hub")

    assert [(link.label, link.href, link.current) for link in links] == [
        ("1 h", "?window_hours=1&q=git+hub", False),
        ("24 h", "?q=git+hub", False),
        ("7 d", "?window_hours=168&q=git+hub", True),
    ]
    assert view.window_links(24, "")[1].href == "?"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (timedelta(seconds=45), "45 s"),
        (timedelta(seconds=90), "1.5 min"),
        (timedelta(minutes=2.5), "2.5 min"),
        (timedelta(minutes=5), "5 min"),
        (timedelta(hours=1), "1 h"),
        (timedelta(hours=24), "24 h"),
        (timedelta(hours=36), "36 h"),
        (timedelta(days=7), "7 d"),
    ],
)
def test_duration(value: timedelta, expected: str) -> None:
    assert view.duration(value) == expected


def test_template_filters() -> None:
    assert view.ms(1180.4) == "1,180 ms"
    assert view.ms(None) == "–"
    assert view.pct(99.5) == "99.50%"
    assert view.pct(None) == "–"
    assert view.every(300) == "5 min"
    assert view.short_url("https://api.github.com/") == "api.github.com"
    assert view.short_url("http://example.com/health") == "example.com/health"
