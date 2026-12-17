# Async Service Monitor

[![CI](https://github.com/feltexer/async-service-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/feltexer/async-service-monitor/actions/workflows/ci.yml)

An asynchronous uptime and latency monitor for HTTP services. It checks every service on its own
schedule, stores each result in PostgreSQL, alerts when a service goes down or recovers, and shows
uptime and p95 latency through a REST API and a small dashboard.

**Stack:** Python 3.12 · asyncio · httpx · FastAPI · PostgreSQL 18 · asyncpg · Pydantic ·
Jinja2 · Docker Compose · pytest · GitHub Actions

## Features

- **Concurrent checks.** Each service runs in its own asyncio task on its own interval, so a slow
  service never delays the others. A semaphore caps the number of requests in flight.
- **Real HTTP checks.** One shared `httpx.AsyncClient` with keep-alive. Timeouts, DNS and
  connection errors, and unexpected status codes all become a failed check with a readable reason.
- **Validated configuration.** Services live in a TOML file validated by Pydantic: only
  `http(s)` URLs, sane intervals, a timeout shorter than the interval, unique names, no unknown
  keys. Database credentials come from the environment, never from the code.
- **History in PostgreSQL.** An asyncpg connection pool, parameterised SQL, upserts, a composite
  index for the time-range queries, and `LATERAL` joins with `percentile_cont` for the statistics.
- **Alerts on state changes.** Up → down and down → up are logged and, optionally, posted to a
  Slack-compatible webhook. A broken webhook or a database outage never stops the monitoring.
- **API and dashboard.** FastAPI with OpenAPI docs at `/docs`, plus a server-rendered dashboard
  with a search box that filters services by name or URL as you type.
- **One container.** The scheduler runs inside the FastAPI lifespan and shuts down cleanly.

## Architecture

```mermaid
flowchart LR
    toml[services.toml] --> catalog[catalog<br/>Pydantic validation]
    catalog --> scheduler

    subgraph app [FastAPI process]
        scheduler[Scheduler<br/>one task per service] --> checker[checker<br/>httpx]
        scheduler --> notifier[notifiers<br/>log · webhook]
        scheduler --> repo[repository<br/>asyncpg pool]
        api[REST API · dashboard] --> repo
    end

    checker -->|HTTP| services[(monitored services)]
    repo --> db[(PostgreSQL)]
    notifier -->|on up/down| hook[Slack-compatible webhook]
```

| Module | Responsibility |
|---|---|
| [`catalog.py`](src/service_monitor/catalog.py) | Load and validate `services.toml` |
| [`checker.py`](src/service_monitor/checker.py) | One HTTP check: send, time, classify |
| [`scheduler.py`](src/service_monitor/scheduler.py) | Per-service loops, concurrency limit, state-change alerts |
| [`notifier.py`](src/service_monitor/notifier.py) | Log and webhook alerts |
| [`repository.py`](src/service_monitor/repository.py) + [`schema.sql`](src/service_monitor/schema.sql) | All SQL: schema, upserts, statistics |
| [`api.py`](src/service_monitor/api.py) | FastAPI app, lifespan, routes, dashboard |
| [`cli.py`](src/service_monitor/cli.py) | `serve` and `check` commands |

## Quick start (Docker)

```bash
docker compose up --build
```

Open <http://127.0.0.1:8000> for the dashboard and <http://127.0.0.1:8000/docs> for the API.
Edit [`services.toml`](services.toml) and run `docker compose restart monitor` to change the list.

## Running on the host

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# One round of checks, printed as a table. No database needed; exits 1 if anything is down.
service-monitor check

# The full service: start only the database from Compose, then the app.
docker compose up -d db
cp .env.example .env                 # Windows: copy .env.example .env
service-monitor serve
```

```text
SERVICE             STATUS  HTTP  LATENCY  DETAIL
GitHub API          UP      200   212 ms
Python.org          UP      200   95 ms
Example domain      UP      200   140 ms
Always down (demo)  DOWN    503   610 ms   expected HTTP 200, got 503
```

## Configuration

**Services** are described in [`services.toml`](services.toml):

```toml
[[services]]
name = "GitHub API"             # unique
url = "https://api.github.com"  # http:// or https://
method = "GET"                  # GET or HEAD
expected_status = 200
interval = 30                   # seconds between checks (5..86400)
timeout = 5                     # seconds; must be shorter than interval
```

A service removed from the file is marked inactive; its history stays in the database.

**Settings** come from environment variables or a `.env` file:

| Variable | Default | Meaning |
|---|---|---|
| `MONITOR_DATABASE_URL` | — | PostgreSQL DSN; required for `serve` |
| `MONITOR_SERVICES_FILE` | `services.toml` | Path to the services file |
| `MONITOR_MAX_CONCURRENCY` | `20` | Checks in flight at the same time |
| `MONITOR_ALERT_WEBHOOK_URL` | — | Slack-compatible webhook for alerts |
| `MONITOR_HOST` / `MONITOR_PORT` | `127.0.0.1` / `8000` | Where the API listens |
| `MONITOR_LOG_LEVEL` | `INFO` | Log level |

## API

| Method | Path | Returns |
|---|---|---|
| `GET` | `/?q=github` | The dashboard (HTML); `q` keeps only services whose name or URL contains it |
| `GET` | `/health` | `{"status": "ok"}`, or 503 when the database is unreachable |
| `GET` | `/api/services?window_hours=24` | Every active service: latest check, uptime %, p95 latency |
| `GET` | `/api/services/{id}/checks?limit=50` | The latest checks of one service, newest first |

```json
{
  "id": 1,
  "name": "GitHub API",
  "url": "https://api.github.com/",
  "interval_seconds": 30,
  "last_ok": true,
  "last_status_code": 200,
  "last_latency_ms": 212.4,
  "last_error": null,
  "last_checked_at": "2026-12-17T12:00:00Z",
  "checks": 2880,
  "uptime_pct": 99.97,
  "p95_latency_ms": 310.2
}
```

## Tests

```bash
pytest                    # unit tests: checker, scheduler, catalog and API, no network or database

# Repository tests against a real PostgreSQL (the database is wiped):
docker compose up -d db
MONITOR_TEST_DATABASE_URL=postgresql://monitor:monitor@127.0.0.1:5433/monitor pytest

ruff check . && mypy      # lint and strict type checking
```

- The checker runs against `httpx.MockTransport`: real client code, no network.
- The scheduler gets a scripted checker and in-memory fakes, so alerts and the concurrency limit
  are tested deterministically.
- The API runs on FastAPI's `TestClient` with a fake repository injected through
  `dependency_overrides`.
- CI runs lint, mypy and every test, including the database ones against a PostgreSQL service
  container.

## Design decisions

| Decision | Why |
|---|---|
| A task per service instead of one `gather` per round | Services have different intervals, and one slow service must not hold back the rest |
| A semaphore on top of the tasks | Hundreds of services must not open hundreds of sockets at once |
| p95 over successful checks only | A timeout means "down", not "slow"; mixing them would hide real latency |
| A failed database write is logged, not raised | Monitoring has to keep running, and alerting, while the database is unavailable |
| Scheduler inside the FastAPI lifespan | One process and one container; start and shutdown are handled in one place |
| Raw SQL with asyncpg instead of an ORM | Two tables, a few queries: the SQL stays visible and the statistics use PostgreSQL features directly |

## Roadmap

- Retention: delete checks older than N days.
- Restore the last known state after a restart, so a restart does not re-send "down" alerts.
- Prometheus `/metrics` endpoint.
- Telegram notifier.
