"""What the dashboard shows, from the repository's rows: the template only lays it out.

Every function here is pure: the route passes the time in, and the tests need no database.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

from service_monitor.repository import EMPTY_BUCKET, HistoryBucket, ServiceSummary

BUCKETS = 24  # bars per service, whatever the window
DEFAULT_WINDOW_HOURS = 24
WINDOW_CHOICES = (1, 24, 7 * 24)  # the switch in the header; the URL takes any other

# The sparkline's SVG box, in its own units; the stylesheet sizes it.
SPARK_WIDTH = 96
SPARK_HEIGHT = 28
SPARK_PAD = 3  # keeps the 1.5-unit stroke inside the box

Status = Literal["up", "down", "none"]
BarState = Literal["up", "partial", "down", "none"]

STATUS_LABELS: dict[Status, str] = {"up": "Up", "down": "Down", "none": "No data yet"}


@dataclass(frozen=True)
class Bar:
    state: BarState
    title: str  # the tooltip: the bucket's time span and what its checks found


@dataclass(frozen=True)
class Row:
    service: ServiceSummary
    status: Status
    bars: list[Bar]
    sparkline: str | None  # an SVG path; None with fewer than two buckets of latency

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]


@dataclass(frozen=True)
class Overview:
    up: int
    down: int
    no_data: int
    median_latency_ms: float | None  # over the latest checks that succeeded
    checks: int  # in the window, all services together
    down_names: list[str]


@dataclass(frozen=True)
class WindowLink:
    label: str
    href: str
    current: bool


def status_of(service: ServiceSummary) -> Status:
    if service.last_ok is None:
        return "none"
    return "up" if service.last_ok else "down"


def rows(
    services: Sequence[ServiceSummary],
    history: Mapping[int, Sequence[HistoryBucket]],
    window: timedelta,
    now: datetime,
) -> list[Row]:
    """One row per service: the ones that are down first, the rest in the given order."""
    width = window / BUCKETS
    starts = [now - window + width * i for i in range(BUCKETS)]
    result = []
    for service in services:
        buckets = history.get(service.id) or [EMPTY_BUCKET] * BUCKETS
        result.append(
            Row(
                service=service,
                status=status_of(service),
                bars=[
                    bar(bucket, start, start + width)
                    for bucket, start in zip(buckets, starts, strict=True)
                ],
                sparkline=sparkline(buckets),
            )
        )
    return sorted(result, key=lambda row: row.status != "down")  # sorted() is stable


def bar(bucket: HistoryBucket, start: datetime, end: datetime) -> Bar:
    span = f"{start:%b %d, %H:%M}–{end:%H:%M} UTC"
    if not bucket.checks:
        return Bar("none", f"{span} · no checks")
    found = plural(bucket.checks, "check")
    if not bucket.failed:
        return Bar("up", f"{span} · {found}, all up")
    state: BarState = "down" if bucket.failed == bucket.checks else "partial"
    return Bar(state, f"{span} · {found}, {bucket.failed} failed")


def sparkline(buckets: Sequence[HistoryBucket]) -> str | None:
    """The average latency per bucket as an SVG path, highest at the top.

    The scale starts at 80 % of the highest value at most, so a steady service draws a calm line
    instead of blowing a few milliseconds of jitter up to the full height.
    """
    points = [(i, b.avg_latency_ms) for i, b in enumerate(buckets) if b.avg_latency_ms is not None]
    if len(points) < 2:
        return None
    values = [value for _, value in points]
    high = max(values)
    low = min(min(values), high * 0.8)
    span = high - low or 1.0  # zero only when every value is 0 ms
    step = SPARK_WIDTH / (len(buckets) - 1)
    drawable = SPARK_HEIGHT - 2 * SPARK_PAD
    return " ".join(
        f"{'L' if n else 'M'}{i * step:.1f} {SPARK_PAD + drawable * (high - value) / span:.1f}"
        for n, (i, value) in enumerate(points)
    )


def overview(services: Sequence[ServiceSummary]) -> Overview:
    latencies = [s.last_latency_ms for s in services if s.last_ok and s.last_latency_ms is not None]
    return Overview(
        up=sum(s.last_ok is True for s in services),
        down=sum(s.last_ok is False for s in services),
        no_data=sum(s.last_ok is None for s in services),
        median_latency_ms=statistics.median(latencies) if latencies else None,
        checks=sum(s.checks for s in services),
        down_names=[s.name for s in services if s.last_ok is False],
    )


def window_links(current_hours: int, query: str) -> list[WindowLink]:
    """The window switch; each link keeps the search."""
    links = []
    for hours in WINDOW_CHOICES:
        params: dict[str, str | int] = {}
        if hours != DEFAULT_WINDOW_HOURS:
            params["window_hours"] = hours
        if query:
            params["q"] = query
        links.append(
            WindowLink(
                label=duration(timedelta(hours=hours)),
                href=f"?{urlencode(params)}",
                current=hours == current_hours,
            )
        )
    return links


def duration(value: timedelta) -> str:
    """A short human length: 45 s, 2.5 min, 5 min, 24 h, 7 d."""
    seconds = value.total_seconds()
    if seconds >= 2 * 86400 and seconds % 86400 == 0:
        return f"{seconds / 86400:g} d"
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{seconds / 3600:g} h"
    if seconds < 60:
        return f"{seconds:g} s"
    return f"{seconds / 60:g} min"


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


# --- Template filters ---------------------------------------------------------------------------


def ms(value: float | None) -> str:
    return "–" if value is None else f"{value:,.0f} ms"


def pct(value: float | None) -> str:
    return "–" if value is None else f"{value:.2f}%"


def every(seconds: int) -> str:
    return duration(timedelta(seconds=seconds))


def short_url(url: str) -> str:
    """The URL without its scheme and trailing slash: what a person reads."""
    return url.split("://", 1)[-1].rstrip("/")


FILTERS = {"ms": ms, "pct": pct, "every": every, "short_url": short_url}
