"""A static demo of the dashboard, for GitHub Pages: the real template, with sample data.

    python -m service_monitor.demo site --repo-url https://github.com/<owner>/<repo>

writes one page per statistics window and the fonts. The sample checks are simulated over the
last week, check by check, and the statistics are computed from them the way the repository's
SQL does, so the tiles, the bars and the percentages of every window agree with each other.
"""

from __future__ import annotations

import argparse
import math
import random
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from service_monitor import view
from service_monitor.api import STATIC, TEMPLATES, dashboard_context
from service_monitor.repository import HistoryBucket, ServiceSummary, Source

# One page per window. The 24 h one is the site's index, as 24 h is the dashboard's default.
PAGES = {1: "1h.html", 24: "index.html", 168: "7d.html"}
WINDOW_HREFS = {1: "1h.html", 24: "./", 168: "7d.html"}
HISTORY_SPAN = timedelta(hours=max(PAGES))
TIMEOUT_S = 5


@dataclass(frozen=True)
class Demo:
    """Marks a page as the demo: no live refresh, a note at the top, and services added and
    removed in the browser tab only, as there is no server to keep them."""

    repo_url: str
    built_at: str  # ISO 8601; the page script moves the "last check" times along from it


@dataclass(frozen=True)
class Incident:
    """Between these hours before now, each check fails with this probability."""

    from_hours_ago: float
    to_hours_ago: float
    failure_rate: float
    status_code: int | None  # None: the check timed out


@dataclass(frozen=True)
class Sample:
    id: int
    name: str
    url: str
    interval: int  # seconds between checks
    source: Source
    latency_ms: float  # typical latency of a successful check
    ttfb_share: float  # time to first byte, as a share of the latency
    incidents: tuple[Incident, ...] = ()
    checked: bool = True  # False: just added, waiting for its first check


# Real public services keep a clean record. The incidents belong to example.org hosts, which are
# reserved for documentation, so the demo claims no outage of a real service.
SAMPLES = (
    Sample(
        1,
        "Auth service",
        "https://auth.example.org/health",
        60,
        "ui",
        220,
        0.92,
        (
            Incident(20.0, 19.0, 0.1, 503),
            Incident(11.6, 11.0, 0.15, 503),
            Incident(76.0, 75.0, 0.2, None),
            Incident(130.0, 129.4, 0.3, 503),
        ),
    ),
    Sample(2, "Example domain", "https://example.com", 120, "file", 104, 0.94),
    Sample(3, "GitHub API", "https://api.github.com", 300, "file", 188, 0.76),
    Sample(
        4,
        "Payments API",
        "https://payments.example.org/health",
        60,
        "ui",
        210,
        0.9,
        (
            Incident(6.0, 5.0, 0.35, 502),
            Incident(3.0, 0.0, 1.0, None),
            Incident(56.0, 55.2, 0.5, 502),
        ),
    ),
    Sample(5, "PyPI", "https://pypi.org/simple/", 60, "ui", 412, 0.18),
    Sample(6, "Python.org", "https://www.python.org", 60, "file", 63, 0.97),
    Sample(
        7, "Staging API", "https://staging.example.org/health", 60, "ui", 150, 0.9, checked=False
    ),
)


@dataclass(frozen=True)
class Check:
    at: datetime
    ok: bool
    status_code: int | None
    latency_ms: float
    ttfb_ms: float | None
    error: str | None


def simulate(sample: Sample, now: datetime) -> list[Check]:
    """A week of checks of one service, oldest first; the same every time for the same now."""
    if not sample.checked:
        return []
    rng = random.Random(sample.id)
    # The latest check came a little before now, as it would on a live page.
    at = now - timedelta(seconds=rng.uniform(5, min(sample.interval, 150)))
    checks = []
    while at > now - HISTORY_SPAN:
        hours_ago = (now - at) / timedelta(hours=1)
        incident = next(
            (i for i in sample.incidents if i.to_hours_ago <= hours_ago < i.from_hours_ago), None
        )
        # Latency drifts over the day and runs higher during an incident.
        latency = sample.latency_ms * rng.lognormvariate(0, 0.15)
        latency *= 1 + 0.12 * math.sin(2 * math.pi * hours_ago / 24)
        if incident:
            latency *= 1.6
        if incident and rng.random() < incident.failure_rate:
            if incident.status_code is None:
                check = Check(
                    at,
                    False,
                    None,
                    TIMEOUT_S * 1000 + rng.uniform(1, 4),
                    None,
                    f"timed out after {TIMEOUT_S}s",
                )
            else:
                check = Check(
                    at,
                    False,
                    incident.status_code,
                    latency,
                    latency * sample.ttfb_share,
                    f"expected HTTP 200, got {incident.status_code}",
                )
        else:
            check = Check(at, True, 200, latency, latency * sample.ttfb_share, None)
        checks.append(check)
        at -= timedelta(seconds=sample.interval)
    return checks[::-1]


def summary(
    sample: Sample, checks: Sequence[Check], window: timedelta, now: datetime
) -> ServiceSummary:
    """The repository's summary row: the latest check, then the statistics over the window."""
    latest = checks[-1] if checks else None
    inside = [check for check in checks if check.at >= now - window]
    ok = sorted(check.latency_ms for check in inside if check.ok)
    return ServiceSummary(
        id=sample.id,
        name=sample.name,
        url=sample.url,
        interval_seconds=sample.interval,
        source=sample.source,
        last_ok=latest.ok if latest else None,
        last_status_code=latest.status_code if latest else None,
        last_latency_ms=latest.latency_ms if latest else None,
        last_ttfb_ms=latest.ttfb_ms if latest else None,
        last_error=latest.error if latest else None,
        last_checked_at=latest.at if latest else None,
        checks=len(inside),
        uptime_pct=round(100 * (len(ok) / len(inside)), 2) if inside else None,
        p95_latency_ms=percentile(ok, 0.95),
    )


def history(checks: Sequence[Check], window: timedelta, now: datetime) -> list[HistoryBucket]:
    """The window cut into view.BUCKETS buckets, oldest first, as the repository's history()."""
    start, width = now - window, window / view.BUCKETS
    buckets: list[list[Check]] = [[] for _ in range(view.BUCKETS)]
    for check in checks:
        if check.at >= start:
            buckets[min(int((check.at - start) / width), view.BUCKETS - 1)].append(check)
    result = []
    for bucket in buckets:
        ok = [check.latency_ms for check in bucket if check.ok]
        avg = sum(ok) / len(ok) if ok else None
        result.append(HistoryBucket(len(bucket), len(bucket) - len(ok), avg))
    return result


def percentile(ordered: Sequence[float], fraction: float) -> float | None:
    """PostgreSQL's percentile_cont: linear interpolation between the closest ranks."""
    if not ordered:
        return None
    position = fraction * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def render(window_hours: int, checks: dict[int, list[Check]], now: datetime, demo: Demo) -> str:
    window = timedelta(hours=window_hours)
    samples = sorted(SAMPLES, key=lambda sample: sample.name)  # the repository orders by name
    services = [summary(sample, checks[sample.id], window, now) for sample in samples]
    bars = {
        sample.id: history(checks[sample.id], window, now)
        for sample in samples
        if any(check.at >= now - window for check in checks[sample.id])
    }
    context = dashboard_context(services, bars, window_hours, "", now)
    context["window_links"] = [
        replace(link, href=WINDOW_HREFS[hours])
        for hours, link in zip(view.WINDOW_CHOICES, context["window_links"], strict=True)
    ]
    context["static_url"] = "static"  # relative: the site lives under /<repo>/ on GitHub Pages
    context["demo"] = demo
    context["new_row"] = new_row(window, now)
    return TEMPLATES.get_template("dashboard.html").render(context)


def new_row(window: timedelta, now: datetime) -> view.Row:
    """The row of a service added on the demo, which nothing checks: the page script copies it
    and fills in the id, the name, the URL and the interval."""
    blank = Sample(0, "", "", 60, "ui", 0, 0, checked=False)
    return view.rows([summary(blank, [], window, now)], {}, window, now)[0]


def build(out: Path, repo_url: str, now: datetime | None = None) -> None:
    """Write the demo site into out: a page per window, and the fonts with their license."""
    now = (now or datetime.now(UTC)).replace(microsecond=0)
    demo = Demo(repo_url=repo_url, built_at=now.isoformat())
    checks = {sample.id: simulate(sample, now) for sample in SAMPLES}
    out.mkdir(parents=True, exist_ok=True)
    for hours, page in PAGES.items():
        (out / page).write_text(render(hours, checks, now, demo), encoding="utf-8")
    shutil.copytree(STATIC, out / "static", dirs_exist_ok=True)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build the static demo of the dashboard.")
    parser.add_argument("out", type=Path, help="folder to write the site into")
    parser.add_argument("--repo-url", required=True, help="the repository the demo links to")
    args = parser.parse_args(argv)
    build(args.out, args.repo_url)
    print(f"Demo written to {args.out}")


if __name__ == "__main__":
    main()
