"""Command line: `serve` runs the monitor with its API; `check` runs one round and prints it."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from service_monitor.api import create_app
from service_monitor.catalog import CatalogError, ServiceConfig, load_services
from service_monitor.checker import CheckResult, check_service, new_http_client
from service_monitor.settings import Settings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="service-monitor", description="Asynchronous uptime and latency monitor."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the scheduler, the JSON API and the dashboard")
    check = commands.add_parser(
        "check", help="check every service once and print the results (no database needed)"
    )
    check.add_argument(
        "--services",
        type=Path,
        help="services file (default: MONITOR_SERVICES_FILE, or services.toml)",
    )
    args = parser.parse_args(argv)

    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    if args.command == "serve":
        uvicorn.run(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
        )
        return 0

    path = args.services or settings.services_file
    try:
        services = load_services(path)
    except CatalogError as exc:
        print(exc, file=sys.stderr)
        return 2
    if not services:
        # Services added from the dashboard live in the database, which `check` does not read.
        print(f"No services in {path}.", file=sys.stderr)
        return 0
    results = asyncio.run(run_checks(services))
    print(format_table(services, results))
    return 0 if all(result.ok for result in results) else 1


async def run_checks(services: Sequence[ServiceConfig]) -> list[CheckResult]:
    """Check all services concurrently: the round takes as long as the slowest one."""
    async with new_http_client() as client:
        return await asyncio.gather(*(check_service(client, service) for service in services))


def format_table(services: Sequence[ServiceConfig], results: Sequence[CheckResult]) -> str:
    rows = [("SERVICE", "STATUS", "HTTP", "TTFB", "LATENCY", "DETAIL")]
    for service, result in zip(services, results, strict=True):
        rows.append(
            (
                service.name,
                "UP" if result.ok else "DOWN",
                str(result.status_code) if result.status_code is not None else "-",
                f"{result.ttfb_ms:.0f} ms" if result.ttfb_ms is not None else "-",
                f"{result.latency_ms:.0f} ms",
                result.error or "",
            )
        )
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    lines: list[str] = []
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row, widths, strict=True)]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)
