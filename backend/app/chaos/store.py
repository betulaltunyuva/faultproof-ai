"""SQLite storage for Chaos Lab experiments and their event history."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from app.chaos.models import ExperimentEvent, ExperimentRecord, ExperimentReport

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def _record(row: sqlite3.Row) -> ExperimentRecord:
    data = {k: row[k] for k in row.keys()}
    data["report"] = ExperimentReport.model_validate_json(data["report"]) if data["report"] else None
    return ExperimentRecord.model_validate(data)


class ChaosStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._ready = False
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if not self._ready:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self.db_path)) as conn:
                    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
                self._ready = True
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def create(self, experiment_id: str, scenario_id: str, title: str, system_id: str, now: str) -> ExperimentRecord:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO chaos_experiments (experiment_id, scenario_id, scenario_title, system_id, status, started_at)"
                " VALUES (?, ?, ?, ?, 'running', ?)",
                (experiment_id, scenario_id, title, system_id, now),
            )
        return self.get(experiment_id)  # type: ignore[return-value]

    def get(self, experiment_id: str) -> ExperimentRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM chaos_experiments WHERE experiment_id = ?", (experiment_id,)).fetchone()
        return _record(row) if row else None

    def list(self, limit: int = 50) -> list[ExperimentRecord]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM chaos_experiments ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [_record(r) for r in rows]

    def running(self) -> list[ExperimentRecord]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM chaos_experiments WHERE status = 'running'").fetchall()
        return [_record(r) for r in rows]

    def set_injected(self, experiment_id: str, at: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE chaos_experiments SET fault_injected_at = ? WHERE experiment_id = ?", (at, experiment_id))

    def set_incident(self, experiment_id: str, incident_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE chaos_experiments SET incident_id = ? WHERE experiment_id = ?", (incident_id, experiment_id))

    def finish(self, experiment_id: str, status: str, now: str, report: ExperimentReport | None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE chaos_experiments SET status = ?, finished_at = ?, report = ? WHERE experiment_id = ?",
                (status, now, report.model_dump_json() if report else None, experiment_id),
            )

    def add_event(self, experiment_id: str, at: str, type_: str, detail: dict | None = None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO chaos_events (experiment_id, at, type, detail) VALUES (?, ?, ?, ?)",
                (experiment_id, at, type_, json.dumps(detail or {})),
            )

    def events(self, experiment_id: str) -> list[ExperimentEvent]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, at, type, detail FROM chaos_events WHERE experiment_id = ? ORDER BY id", (experiment_id,)
            ).fetchall()
        return [ExperimentEvent(seq=r["id"], at=r["at"], type=r["type"], detail=json.loads(r["detail"])) for r in rows]


def export_json(record: ExperimentRecord, events: list[ExperimentEvent]) -> str:
    return json.dumps({"experiment": record.model_dump(), "events": [e.model_dump() for e in events]}, indent=2, ensure_ascii=False)


def export_csv(record: ExperimentRecord, events: list[ExperimentEvent]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["experiment_id", "scenario_id", "seq", "at", "event", "detail"])
    for e in events:
        writer.writerow([record.experiment_id, record.scenario_id, e.seq, e.at, e.type, json.dumps(e.detail, ensure_ascii=False)])
    return out.getvalue()
