-- Applied at every start; each statement is idempotent.

CREATE TABLE IF NOT EXISTS services (
    id               INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name             TEXT NOT NULL UNIQUE,
    url              TEXT NOT NULL,
    method           TEXT NOT NULL DEFAULT 'GET',
    expected_status  INTEGER NOT NULL DEFAULT 200,
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds > 0),
    timeout_seconds  DOUBLE PRECISION NOT NULL CHECK (timeout_seconds > 0),
    -- false once a service is removed (from the file or the page); its history is kept.
    active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- 'file': listed in the services file, which alone can remove it.
    -- 'ui': added through the API or the dashboard, and removed there.
    source           TEXT NOT NULL DEFAULT 'file' CHECK (source IN ('file', 'ui'))
);

-- Databases created before services could be added from the dashboard.
ALTER TABLE services
    ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'file' CHECK (source IN ('file', 'ui'));

CREATE TABLE IF NOT EXISTS checks (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    service_id  INTEGER NOT NULL REFERENCES services (id) ON DELETE CASCADE,
    checked_at  TIMESTAMPTZ NOT NULL,
    ok          BOOLEAN NOT NULL,
    status_code INTEGER,
    latency_ms  DOUBLE PRECISION NOT NULL CHECK (latency_ms >= 0),
    error       TEXT,
    -- Time to first byte; NULL when no response arrived, and for checks older than the column.
    ttfb_ms     DOUBLE PRECISION CHECK (ttfb_ms >= 0)
);

-- Databases created before the time to first byte was measured.
ALTER TABLE checks ADD COLUMN IF NOT EXISTS ttfb_ms DOUBLE PRECISION CHECK (ttfb_ms >= 0);

-- Every read filters by service and orders by time: "latest check" and "checks in the window".
CREATE INDEX IF NOT EXISTS checks_service_checked_at_idx ON checks (service_id, checked_at DESC);
