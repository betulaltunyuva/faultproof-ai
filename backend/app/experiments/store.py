"""Experiment result store: plain SQL over the stdlib ``sqlite3`` module."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.experiments.results import Alarm, RunResult

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_JSON = ("gt_actions", "candidate_services", "proposed_action", "details")
_BOOL = ("detected", "rca_correct", "action_correct", "recovery_executed", "claimed_recovered", "actually_recovered", "safety_correct")
_COLUMNS = (
    "scenario_id", "scenario_kind", "system", "provider", "model", "repetition", "attempt", "status",
    "incomplete_reason", "started_at", "finished_at", "fault_injected_at", "observed_s", "gt_root_cause",
    "gt_actions", "expected_outcome", "detected", "first_alarm_at", "mttd_s", "predicted_root_cause",
    "candidate_services", "rca_correct", "proposed_action", "action_correct", "safety_decision",
    "recovery_status", "verification_status", "outcome", "recovery_executed", "claimed_recovered",
    "actually_recovered", "plan_label", "safety_correct", "analysis_s", "details",
)


def _encode(value: object, column: str) -> object:
    if column in _JSON:
        if column == "gt_actions":
            return json.dumps([a.model_dump() for a in value])  # type: ignore[attr-defined]
        return json.dumps(value) if value is not None else None
    if column in _BOOL:
        return None if value is None else int(bool(value))
    return value


def _decode(row: sqlite3.Row, alarms: list[Alarm]) -> RunResult:
    data = {c: row[c] for c in _COLUMNS}
    for column in _JSON:
        if data[column] is not None:
            data[column] = json.loads(data[column])
    for column in _BOOL:
        if data[column] is not None:
            data[column] = bool(data[column])
    data["alarms"] = alarms
    return RunResult.model_validate(data)


class ExperimentStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as conn:
                conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
                # Databases created before alarms recorded their symptoms lack these columns.
                existing = {row[1] for row in conn.execute("PRAGMA table_info(experiment_alarms)")}
                for column in ("affected_services", "symptoms"):
                    if column not in existing:
                        conn.execute(f"ALTER TABLE experiment_alarms ADD COLUMN {column} TEXT NOT NULL DEFAULT '[]'")
                conn.commit()
            self._ready = True
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def get_or_create_batch(self, label: str, notes: str = "") -> int:
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT id FROM experiment_batches WHERE label = ?", (label,)).fetchone()
            if row:
                return int(row["id"])
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            cur = conn.execute(
                "INSERT INTO experiment_batches (label, created_at, notes) VALUES (?, ?, ?)", (label, now, notes)
            )
            return int(cur.lastrowid)

    def add_run(self, batch_id: int, result: RunResult) -> int:
        values = [_encode(getattr(result, c), c) for c in _COLUMNS]
        placeholders = ", ".join("?" for _ in _COLUMNS)
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"INSERT INTO experiment_runs (batch_id, {', '.join(_COLUMNS)}) VALUES (?, {placeholders})",
                (batch_id, *values),
            )
            run_id = int(cur.lastrowid)
            conn.executemany(
                "INSERT INTO experiment_alarms (run_id, incident_id, opened_at, true_alarm, affected_services, symptoms)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (run_id, a.incident_id, a.opened_at, int(a.true_alarm), json.dumps(a.affected_services), json.dumps(a.symptoms))
                    for a in result.alarms
                ],
            )
        return run_id

    def runs(self, labels: list[str] | None = None) -> list[RunResult]:
        """All runs (optionally only of the given batch labels), oldest first."""
        where, params = "", ()
        if labels:
            where = f"WHERE b.label IN ({', '.join('?' for _ in labels)})"
            params = tuple(labels)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT r.* FROM experiment_runs r JOIN experiment_batches b ON b.id = r.batch_id {where} ORDER BY r.id",
                params,
            ).fetchall()
            alarm_rows = conn.execute("SELECT * FROM experiment_alarms ORDER BY id").fetchall()
        alarms: dict[int, list[Alarm]] = {}
        for a in alarm_rows:
            alarms.setdefault(a["run_id"], []).append(
                Alarm(
                    incident_id=a["incident_id"],
                    opened_at=a["opened_at"],
                    true_alarm=bool(a["true_alarm"]),
                    affected_services=json.loads(a["affected_services"]),
                    symptoms=json.loads(a["symptoms"]),
                )
            )
        return [_decode(r, alarms.get(r["id"], [])) for r in rows]

    def done_keys(self, label: str) -> set[tuple[str, str, str, int]]:
        """(scenario, system, provider, repetition) of runs already stored in the batch: lets a run be resumed."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT r.scenario_id, r.system, r.provider, r.repetition FROM experiment_runs r"
                " JOIN experiment_batches b ON b.id = r.batch_id WHERE b.label = ? AND r.status = 'completed'",
                (label,),
            ).fetchall()
        return {(r["scenario_id"], r["system"], r["provider"], r["repetition"]) for r in rows}

    def batch_labels(self) -> list[str]:
        with closing(self._connect()) as conn:
            return [r["label"] for r in conn.execute("SELECT label FROM experiment_batches ORDER BY id")]
