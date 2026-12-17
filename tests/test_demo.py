"""The static demo: its pages, and sample data that agrees with itself in every window."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from service_monitor import demo

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
REPO = "https://github.com/owner/repo"
PAGES = sorted(demo.PAGES.values())


@pytest.fixture(scope="module")
def site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("site")
    demo.build(out, REPO, NOW)
    return out


def page(site: Path, name: str) -> str:
    return (site / name).read_text(encoding="utf-8")


def test_builds_a_page_per_window_and_the_fonts(site: Path) -> None:
    files = {path.relative_to(site).as_posix() for path in site.rglob("*") if path.is_file()}

    assert files == {
        "1h.html",
        "index.html",
        "7d.html",
        "static/fonts/Geist-Variable.woff2",
        "static/fonts/GeistMono-Variable.woff2",
        "static/fonts/OFL.txt",
    }


@pytest.mark.parametrize("name", PAGES)
def test_pages_load_only_their_own_files_by_relative_paths(site: Path, name: str) -> None:
    html = page(site, name)
    loaded = re.findall(r'<(?:link|script|img)\b[^>]*?\b(?:href|src)="([^"]*)"', html)
    loaded += re.findall(r'url\("([^"]*)"\)', html)

    assert len(loaded) == 5  # the icon, two preloads, two fonts
    # GitHub Pages serves the site under /<repo>/, so a path from the root would miss.
    assert [url for url in loaded if not url.startswith(("static/", "data:"))] == []


def test_window_links_lead_to_the_other_pages(site: Path) -> None:
    html = page(site, "1h.html")

    assert 'href="1h.html" data-window aria-current="page"' in html
    assert 'href="./" data-window>' in html
    assert 'href="7d.html" data-window>' in html


@pytest.mark.parametrize("name", PAGES)
def test_pages_say_they_are_a_demo_and_change_nothing(site: Path, name: str) -> None:
    html = page(site, name)

    assert "Demo with sample data." in html
    assert f'<a href="{REPO}">' in html
    assert 'data-demo data-built-at="2026-12-17T12:00:00+00:00"' in html
    assert 'id="add-toggle"' not in html
    assert 'id="add-form"' not in html
    assert 'class="remove"' not in html
    assert 'href="/docs"' not in html  # no API behind the demo
    assert 'http-equiv="refresh"' not in html


def test_the_demo_shows_every_state_of_a_row(site: Path) -> None:
    html = page(site, "index.html")

    assert html.count('<span class="pill down">Down</span>') == 1
    assert html.count('<span class="pill none">No data yet</span>') == 1
    assert '<span class="partial"' in html  # an hour with some failed checks


@pytest.mark.parametrize("hours", list(demo.PAGES))
def test_the_statistics_agree_with_the_bars(hours: int) -> None:
    window = timedelta(hours=hours)
    for sample in demo.SAMPLES:
        checks = demo.simulate(sample, NOW)
        summary = demo.summary(sample, checks, window, NOW)
        bars = demo.history(checks, window, NOW)

        assert sum(bar.checks for bar in bars) == summary.checks
        if summary.checks:
            failed = sum(bar.failed for bar in bars)
            ok_share = (summary.checks - failed) / summary.checks
            assert summary.uptime_pct == round(100 * ok_share, 2)
        else:
            assert summary.uptime_pct is None


def test_only_documentation_hosts_have_incidents() -> None:
    # The demo must not show an outage of a real service that never happened.
    for sample in demo.SAMPLES:
        if not all(check.ok for check in demo.simulate(sample, NOW)):
            host = urlsplit(sample.url).hostname or ""
            assert host.endswith(".example.org"), sample.name


def test_percentile_interpolates_like_postgresql() -> None:
    assert demo.percentile([1.0, 2.0, 3.0, 4.0], 0.95) == pytest.approx(3.85)
    assert demo.percentile([7.0], 0.95) == 7.0
    assert demo.percentile([], 0.95) is None
