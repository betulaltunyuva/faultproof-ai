-- Incident history. Plain SQL, executed with the stdlib sqlite3 module (no ORM).
-- List-valued columns hold JSON arrays as text.
CREATE TABLE IF NOT EXISTS incidents (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id         TEXT NOT NULL UNIQUE,
    system_id           TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    affected_services   TEXT NOT NULL DEFAULT '[]',
    symptoms            TEXT NOT NULL DEFAULT '[]',
    root_cause_candidates TEXT NOT NULL DEFAULT '[]',
    proposed_action     TEXT,
    safety_decision     TEXT NOT NULL DEFAULT 'pending',
    recovery_status     TEXT NOT NULL DEFAULT 'not_started',
    verification_status TEXT NOT NULL DEFAULT 'not_started',
    diagnosis_inconclusive INTEGER NOT NULL DEFAULT 0,
    diagnosis_source    TEXT NOT NULL DEFAULT 'llm',
    faults              TEXT NOT NULL DEFAULT '[]',
    recovery_state      TEXT,
    service_first_seen  TEXT NOT NULL DEFAULT '{}',
    async_state         TEXT,
    rca_state           TEXT,
    first_bad_at        TEXT,           -- Monitoring's first failing check of the streak that opened the incident (detected_at - first_bad_at = confirmation time)
    detected_at         TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    resolved_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_incidents_system_status ON incidents (system_id, status);

-- One row per agent run (an attempt that failed validation is recorded too).
CREATE TABLE IF NOT EXISTS agent_decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id   TEXT NOT NULL REFERENCES incidents (incident_id),
    agent         TEXT NOT NULL,
    attempt       INTEGER NOT NULL,
    round         INTEGER NOT NULL DEFAULT 1,  -- analysis round (a failed verification starts a new one)
    status        TEXT NOT NULL CHECK (status IN ('ok', 'invalid_output', 'error')),
    input_summary TEXT NOT NULL,
    output        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_decisions_incident ON agent_decisions (incident_id, id);
