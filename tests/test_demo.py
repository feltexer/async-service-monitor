"""The static demo: its pages, and sample data that agrees with itself in every window."""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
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


@dataclass
class Row:
    attributes: dict[str, str | None]
    removable: bool = False
    in_template: bool = False  # the row the page script copies for a service added on the demo
    text: list[str] = field(default_factory=list)


class _Rows(HTMLParser):
    """The service rows of a page, the template row among them."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[Row] = []
        self._in_template = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "template":
            self._in_template = True
        elif tag == "tr" and "data-name" in attributes:
            self.rows.append(Row(attributes, in_template=self._in_template))
        elif tag == "button" and attributes.get("class") == "remove" and self.rows:
            self.rows[-1].removable = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "template":
            self._in_template = False

    def handle_data(self, data: str) -> None:
        if self.rows and data.strip():
            self.rows[-1].text.append(data.strip())


def rows(html: str) -> list[Row]:
    parser = _Rows()
    parser.feed(html)
    return parser.rows


def tile_value(html: str, tile: str) -> str:
    match = re.search(rf'id="{tile}".*?<span class="tile-value[^"]*">\s*([^<]*)', html, re.DOTALL)
    assert match is not None, tile
    return match[1].strip()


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
def test_pages_say_they_are_a_demo(site: Path, name: str) -> None:
    html = page(site, name)

    assert "Demo with sample data." in html
    assert "The services you add or remove stay in this tab." in " ".join(html.split())
    assert f'<a href="{REPO}">' in html
    assert 'data-demo data-built-at="2026-12-17T12:00:00+00:00"' in html
    assert 'href="/docs"' not in html  # no API behind the demo
    assert 'http-equiv="refresh"' not in html


@pytest.mark.parametrize("name", PAGES)
def test_services_are_added_and_removed_as_on_the_live_page(site: Path, name: str) -> None:
    html = page(site, name)
    services = [row for row in rows(html) if not row.in_template]

    assert 'id="add-toggle"' in html
    assert 'id="add-form"' in html
    assert "On the demo it is added to this tab only, and nothing checks it." in html
    # As on the live page, only the services added from the dashboard can be removed from it.
    removable = {sample.name for sample in demo.SAMPLES if sample.source == "ui"}
    assert {row.attributes["data-name"] for row in services if row.removable} == removable
    assert len(removable) < len(services)  # the file's services stay, so the table never empties


@pytest.mark.parametrize("name", PAGES)
def test_the_row_of_an_added_service_has_no_checks(site: Path, name: str) -> None:
    [template] = [row for row in rows(page(site, name)) if row.in_template]

    assert template.attributes["data-status"] == "none"
    assert template.attributes["data-checks"] == "0"
    assert "data-latency" not in template.attributes
    assert template.removable
    assert "No data yet" in template.text
    assert "every 1 min" in template.text  # the page script puts the service's own interval here


@pytest.mark.parametrize("name", PAGES)
def test_the_rows_hold_what_the_tiles_are_recounted_from(site: Path, name: str) -> None:
    # The page script recounts the tiles from the rows after a service is added or removed:
    # from the rows as built, it has to find what the server rendered.
    html = page(site, name)
    services = [row.attributes for row in rows(html) if not row.in_template]
    checks = sum(int(row["data-checks"] or 0) for row in services)
    latencies = [float(row["data-latency"] or 0) for row in services if "data-latency" in row]

    assert tile_value(html, "tile-checks") == f"{checks:,}"
    assert tile_value(html, "tile-latency") == f"{statistics.median(latencies):,.0f}"
    assert len(latencies) == sum(row["data-status"] == "up" for row in services)


def test_the_demo_shows_every_state_of_a_row(site: Path) -> None:
    html = page(site, "index.html")
    statuses = [row.attributes["data-status"] for row in rows(html) if not row.in_template]

    assert statuses.count("down") == 1
    assert statuses.count("none") == 1  # waiting for its first check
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
