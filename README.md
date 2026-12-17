# Async Service Monitor

[![CI](https://github.com/feltexer/async-service-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/feltexer/async-service-monitor/actions/workflows/ci.yml)

An asynchronous uptime and latency monitor for HTTP services. It checks every service on its own
schedule, stores each result in PostgreSQL, alerts when a service goes down or recovers, and shows
uptime and p95 latency through a REST API and a small dashboard.

**[Live demo](https://feltexer.github.io/async-service-monitor/)**: the dashboard with sample
data, on GitHub Pages. Search, filters, the windows and the themes all work, and services can be
added and removed (in your browser tab only: nothing is checked there).

![The dashboard: summary tiles, then a row per service with its status, uptime bars and a latency sparkline for the last 24 hours, TTFB, p95 and the time of the last check](docs/dashboard.png)

<sub>The dashboard with sample data: one service is down, one had a few failed checks, and one is
waiting for its first check.</sub>

**Stack:** Python 3.12 · asyncio · httpx · FastAPI · PostgreSQL 18 · asyncpg · Pydantic ·
Jinja2 · Docker Compose · pytest · GitHub Actions

## Features

- **Concurrent checks.** Each service runs in its own asyncio task on its own interval, so a slow
  service never delays the others. A semaphore caps the number of requests in flight.
- **Real HTTP checks.** One shared `httpx.AsyncClient` with keep-alive. Timeouts, DNS and
  connection errors, and unexpected status codes all become a failed check with a readable reason.
- **Two timings per check.** Time to first byte (until the response headers arrive) and latency
  (until the whole body is downloaded). The timeout is one deadline for the whole check, so a
  server that trickles its response cannot pass for healthy.
- **Validated configuration.** Services live in a TOML file validated by Pydantic: only
  `http(s)` URLs, sane intervals, a timeout shorter than the interval, unique names, no unknown
  keys. Database credentials come from the environment, never from the code.
- **History in PostgreSQL.** An asyncpg connection pool, parameterised SQL, upserts, a composite
  index for the time-range queries, and `LATERAL` joins with `percentile_cont` and `width_bucket`
  for the statistics.
- **Alerts on state changes.** Up → down and down → up are logged and, optionally, posted to a
  Slack-compatible webhook. A broken webhook or a database outage never stops the monitoring.
- **API and dashboard.** FastAPI with OpenAPI docs at `/docs`, plus a server-rendered dashboard:
  uptime bars and a latency sparkline per service over the last hour, day or week, the services
  that are down listed first, a search and status filter that work as you type, and a light and
  a dark theme: the system's until you pick one with the switch.
- **Manage services from the page.** Add a service or remove it on the dashboard (or through
  the API); it is checked at once, with no restart, and kept in PostgreSQL across restarts.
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
| [`view.py`](src/service_monitor/view.py) | What the dashboard shows: uptime bars, sparklines, summary |
| [`cli.py`](src/service_monitor/cli.py) | `serve` and `check` commands |
| [`demo.py`](src/service_monitor/demo.py) | The static demo for GitHub Pages: sample data through the real template |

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
SERVICE             STATUS  HTTP  TTFB    LATENCY  DETAIL
GitHub API          UP      200   140 ms  141 ms
Python.org          UP      200   129 ms  130 ms
Example domain      UP      200   88 ms   89 ms
```

## Configuration

**Services** come from two places:

- **The dashboard.** *Add service* takes a URL, and optionally a name (the URL's host by default),
  the interval, the method, the expected status and the timeout. *Remove* stops the checks.
  These services live in the database.
- **[`services.toml`](services.toml)**, for services kept under version control. They carry a
  lock on the dashboard and are removed from the file, not from the page: a service
  removed only from the page would come back at the next start. If the file and the page use the
  same name, the file wins. The file may be empty.

```toml
[[services]]
name = "GitHub API"             # unique
url = "https://api.github.com"  # http:// or https://
method = "GET"                  # GET or HEAD
expected_status = 200
interval = 300                  # seconds between checks (5..86400)
timeout = 5                     # seconds; must be shorter than interval
```

A removed service, from either place, is marked inactive and its history stays in the database.
Adding one with the same name again picks the history up.

There is no authentication: anyone who can open the dashboard can add services, and so make the
monitor send requests to any URL. Keep it on `127.0.0.1`, as the Compose file does, or behind a
proxy that asks for a login. The API accepts new services only as `application/json`, so another
website cannot add them through your browser.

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
| `GET` | `/?q=github&window_hours=24` | The dashboard (HTML); `q` keeps only services whose name or URL contains it |
| `GET` | `/health` | `{"status": "ok"}`, or 503 when the database is unreachable |
| `GET` | `/api/services?window_hours=24` | Every active service: latest check, uptime %, p95 latency |
| `GET` | `/api/services/{id}/checks?limit=50` | The latest checks of one service, newest first, each with `latency_ms` and `ttfb_ms` |
| `POST` | `/api/services` | Adds a service (JSON body, fields as in `services.toml`): 201, or 409 if the name is taken |
| `DELETE` | `/api/services/{id}` | Removes a service added through the API: 204, or 409 for one of `services.toml` |

```json
{
  "id": 1,
  "name": "GitHub API",
  "url": "https://api.github.com/",
  "interval_seconds": 300,
  "source": "file",
  "last_ok": true,
  "last_status_code": 200,
  "last_latency_ms": 212.4,
  "last_ttfb_ms": 201.7,
  "last_error": null,
  "last_checked_at": "2026-12-17T12:00:00Z",
  "checks": 288,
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

## Demo site

[`pages.yml`](.github/workflows/pages.yml) publishes a static copy of the dashboard to GitHub
Pages on every push to `main`, and once a day so that its dates stay recent. It renders the real
template, with a week of simulated checks behind every number, so the tiles, the bars and the
percentages of each window agree. Only `example.org` hosts have incidents: the demo shows no
outage of a real service. Services can be added and removed with the same form and buttons as on
the live page, but with no server behind the demo, the changes live in the tab's session storage:
the page script applies them to every window's page and recounts the tiles, an added service waits
for a first check that never comes, and a new tab starts from the sample data again.

```bash
python -m service_monitor.demo site --repo-url https://github.com/feltexer/async-service-monitor
python -m http.server -d site   # then open http://127.0.0.1:8000
```

## Design decisions

| Decision | Why |
|---|---|
| A task per service instead of one `gather` per round | Services have different intervals, and one slow service must not hold back the rest |
| A semaphore on top of the tasks | Hundreds of services must not open hundreds of sockets at once |
| p95 over successful checks only | A timeout means "down", not "slow"; mixing them would hide real latency |
| A failed database write is logged, not raised | Monitoring has to keep running, and alerting, while the database is unavailable |
| Scheduler inside the FastAPI lifespan | One process and one container; start and shutdown are handled in one place |
| Raw SQL with asyncpg instead of an ORM | Two tables, a few queries: the SQL stays visible and the statistics use PostgreSQL features directly |
| The dashboard's fonts are served by the app | The page loads nothing from other sites: it works without internet access, and visitors are not reported to a font CDN. Geist is under the SIL Open Font License, included next to the files |

## Roadmap

- Retention: delete checks older than N days.
- Restore the last known state after a restart, so a restart does not re-send "down" alerts.
- Prometheus `/metrics` endpoint.
- Telegram notifier.
