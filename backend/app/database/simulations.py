"""Stored simulation reports (one row per simulation run; the report itself is JSON). Plain SQL, like the other stores."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from app.simulation.models import SimulationReport

SCHEMA = """
CREATE TABLE IF NOT EXISTS simulations (
    simulation_id TEXT PRIMARY KEY,
    incident_id   TEXT NOT NULL,
    round         INTEGER NOT NULL DEFAULT 1,
    status        TEXT NOT NULL,
    report        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_simulations_incident ON simulations (incident_id, round);
"""


class SimulationStore:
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

    def save(self, report: SimulationReport) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO simulations (simulation_id, incident_id, round, status, report, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(simulation_id) DO UPDATE SET status = excluded.status, report = excluded.report, updated_at = excluded.updated_at",
                (report.simulation_id, report.incident_id, report.round, report.status, report.model_dump_json(), report.created_at, report.finished_at or report.created_at),
            )

    def for_incident(self, incident_id: str) -> list[SimulationReport]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT report FROM simulations WHERE incident_id = ? ORDER BY created_at, simulation_id", (incident_id,)).fetchall()
        return [SimulationReport.model_validate_json(r["report"]) for r in rows]

    def get(self, simulation_id: str) -> SimulationReport | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT report FROM simulations WHERE simulation_id = ?", (simulation_id,)).fetchone()
        return SimulationReport.model_validate_json(row["report"]) if row else None

    def mark_interrupted(self) -> int:
        """After a restart nothing is running any more: a report still 'running' is closed honestly as an error."""
        count = 0
        for report in self._running():
            report.status, report.finished_at = "error", report.finished_at or report.created_at
            report.rationale = "the backend stopped while this simulation was running"
            report.decision = report.decision or "stop_automatic"
            self.save(report)
            count += 1
        return count

    def _running(self) -> list[SimulationReport]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT report FROM simulations WHERE status = 'running'").fetchall()
        return [SimulationReport.model_validate_json(r["report"]) for r in rows]
