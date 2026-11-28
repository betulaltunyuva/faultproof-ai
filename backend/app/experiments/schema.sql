-- Experiment results (phase 5). Plain SQL, executed with the stdlib sqlite3 module (no ORM).
-- List/dict valued columns hold JSON text.
CREATE TABLE IF NOT EXISTS experiment_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    notes       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id             INTEGER NOT NULL REFERENCES experiment_batches (id),
    scenario_id          TEXT NOT NULL,
    scenario_kind        TEXT NOT NULL,
    system               TEXT NOT NULL,          -- multi_agent | baseline
    provider             TEXT NOT NULL,          -- gemini | mock | none
    model                TEXT,
    repetition           INTEGER NOT NULL,
    attempt              INTEGER NOT NULL DEFAULT 1,
    status               TEXT NOT NULL CHECK (status IN ('completed', 'incomplete')),
    incomplete_reason    TEXT,
    started_at           TEXT NOT NULL,
    finished_at          TEXT NOT NULL,
    fault_injected_at    TEXT,
    observed_s           REAL NOT NULL,
    gt_root_cause        TEXT,
    gt_actions           TEXT NOT NULL,          -- JSON
    expected_outcome     TEXT NOT NULL,
    detected             INTEGER NOT NULL,
    first_alarm_at       TEXT,
    mttd_s               REAL,
    predicted_root_cause TEXT,
    candidate_services   TEXT NOT NULL,          -- JSON
    rca_correct          INTEGER,
    proposed_action      TEXT,                   -- JSON
    action_correct       INTEGER,
    safety_decision      TEXT,
    recovery_status      TEXT,
    verification_status  TEXT,
    outcome              TEXT,
    recovery_executed    INTEGER NOT NULL,
    claimed_recovered    INTEGER NOT NULL,
    actually_recovered   INTEGER,
    plan_label           TEXT,
    safety_correct       INTEGER,
    analysis_s           REAL,
    details              TEXT NOT NULL           -- JSON
);

CREATE INDEX IF NOT EXISTS idx_experiment_runs_batch ON experiment_runs (batch_id, scenario_id, system);

CREATE TABLE IF NOT EXISTS experiment_alarms (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL REFERENCES experiment_runs (id),
    incident_id TEXT NOT NULL,
    opened_at   TEXT NOT NULL,
    true_alarm  INTEGER NOT NULL,
    affected_services TEXT NOT NULL DEFAULT '[]',   -- JSON
    symptoms    TEXT NOT NULL DEFAULT '[]'          -- JSON
);
