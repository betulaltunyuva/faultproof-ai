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
    detected_at         TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    resolved_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_incidents_system_status ON incidents (system_id, status);
