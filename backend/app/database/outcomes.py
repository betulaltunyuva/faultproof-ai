"""Stored recovery outcomes (one row per executed or deliberately not executed recovery step; the record itself is JSON). Plain SQL, like the other stores.

Only rows with ``trusted = 1`` (verified, with data) feed the decision engine; the others stay visible for explanation only.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from app.agents.adaptive import RecoveryOutcome

SCHEMA = """
CREATE TABLE IF NOT EXISTS recovery_outcomes (
    outcome_id  TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    system_id   TEXT NOT NULL,
    round       INTEGER NOT NULL,
    result      TEXT NOT NULL,
    trusted     INTEGER NOT NULL,
    body        TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_incident ON recovery_outcomes (incident_id, round);
CREATE INDEX IF NOT EXISTS idx_outcomes_system ON recovery_outcomes (system_id, trusted);
"""


class OutcomeStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._ready = False
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if not self._ready:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.executescript(SCHEMA)
                self._ready = True
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def save(self, o: RecoveryOutcome) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO recovery_outcomes (outcome_id, incident_id, system_id, round, result, trusted, body, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(outcome_id) DO UPDATE SET result = excluded.result, trusted = excluded.trusted, body = excluded.body, recorded_at = excluded.recorded_at",
                (o.outcome_id, o.incident_id, o.system_id, o.round, o.result, int(o.trusted), o.model_dump_json(), o.recorded_at),
            )

    def for_incident(self, incident_id: str) -> list[RecoveryOutcome]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT body FROM recovery_outcomes WHERE incident_id = ? ORDER BY round, outcome_id", (incident_id,)).fetchall()
        return [RecoveryOutcome.model_validate_json(r["body"]) for r in rows]

    def trusted_for_system(self, system_id: str, limit: int = 200) -> list[RecoveryOutcome]:
        """The outcomes the decision engine may learn from: verified, with data, success or analysed failure."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT body FROM recovery_outcomes WHERE system_id = ? AND trusted = 1 AND result IN ('success', 'failure') ORDER BY recorded_at DESC LIMIT ?", (system_id, limit)
            ).fetchall()
        return [RecoveryOutcome.model_validate_json(r["body"]) for r in rows]

    def stats(self, system_id: str | None = None) -> dict[str, int]:
        where, params = ("WHERE system_id = ?", (system_id,)) if system_id else ("", ())
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT result, trusted, COUNT(*) AS n FROM recovery_outcomes {where} GROUP BY result, trusted", params).fetchall()
        out: dict[str, int] = {"total": 0, "trusted": 0}
        for r in rows:
            out["total"] += r["n"]
            out[r["result"]] = out.get(r["result"], 0) + r["n"]
            if r["trusted"]:
                out["trusted"] += r["n"]
        return out
