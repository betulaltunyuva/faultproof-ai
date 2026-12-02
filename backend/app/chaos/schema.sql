-- Chaos Lab experiments (same SQLite file as the incident history). Plain SQL, no ORM.
CREATE TABLE IF NOT EXISTS chaos_experiments (
    experiment_id     TEXT PRIMARY KEY,
    scenario_id       TEXT NOT NULL,
    scenario_title    TEXT NOT NULL,
    system_id         TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('running', 'completed', 'stopped', 'failed', 'interrupted')),
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    fault_injected_at TEXT,
    incident_id       TEXT,
    report            TEXT
);

CREATE TABLE IF NOT EXISTS chaos_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id TEXT NOT NULL REFERENCES chaos_experiments (experiment_id),
    at            TEXT NOT NULL,
    type          TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_chaos_events_experiment ON chaos_events (experiment_id, id);
