"""Transferable experience and its feedback. Plain SQL like the other stores.

``transfer_records``  one row per VERIFIED recovery outcome of a system (abstract profile + provenance: source incident, outcome, system, time). Never raw text.
``transfer_feedback`` one row per (incident, round, plan): which transferred experience was considered, what it changed, what Safety / approval said and what really
                      happened. Rows are never deleted; a bad outcome stays on record.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.crosssystem.profile import FailureProfile

SCHEMA = """
CREATE TABLE IF NOT EXISTS transfer_records (
    record_id         TEXT PRIMARY KEY,
    source_incident   TEXT NOT NULL,
    source_outcome    TEXT NOT NULL,
    source_system     TEXT NOT NULL,
    action_type       TEXT NOT NULL,
    result            TEXT NOT NULL,
    failure_category  TEXT,
    slo_status        TEXT,
    profile           TEXT NOT NULL,
    recorded_at       TEXT NOT NULL,
    valid             INTEGER NOT NULL DEFAULT 1,
    invalid_reason    TEXT
);
CREATE INDEX IF NOT EXISTS idx_transfer_action ON transfer_records (action_type, valid);
CREATE INDEX IF NOT EXISTS idx_transfer_incident ON transfer_records (source_incident);
CREATE TABLE IF NOT EXISTS transfer_feedback (
    feedback_id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    system_id   TEXT NOT NULL,
    round       INTEGER NOT NULL,
    plan_id     TEXT NOT NULL,
    body        TEXT NOT NULL,
    real_result TEXT,
    recorded_at TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_incident ON transfer_feedback (incident_id);
"""


class TransferRecord(BaseModel):
    record_id: str
    source_incident: str
    source_outcome: str
    source_system: str
    action_type: str
    result: str  # success | failure
    failure_category: str | None = None
    slo_status: str | None = None
    profile: FailureProfile
    recorded_at: str
    valid: bool = True
    invalid_reason: str | None = None


class TransferStore:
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

    # --- records --------------------------------------------------------------------------------------------------------

    def save_record(self, r: TransferRecord) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO transfer_records (record_id, source_incident, source_outcome, source_system, action_type, result, failure_category, slo_status, profile, recorded_at, valid, invalid_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(record_id) DO UPDATE SET result = excluded.result, failure_category = excluded.failure_category,"
                " slo_status = excluded.slo_status, profile = excluded.profile, recorded_at = excluded.recorded_at",
                (r.record_id, r.source_incident, r.source_outcome, r.source_system, r.action_type, r.result, r.failure_category, r.slo_status, r.profile.model_dump_json(), r.recorded_at, int(r.valid), r.invalid_reason),
            )

    @staticmethod
    def _rec(row: sqlite3.Row) -> TransferRecord:
        d = {k: row[k] for k in row.keys()}
        d["profile"], d["valid"] = json.loads(d["profile"]), bool(d["valid"])
        return TransferRecord.model_validate(d)

    def records(self, action_type: str | None = None, include_invalid: bool = False, limit: int = 500) -> list[TransferRecord]:
        where, params = [], []
        if action_type:
            where.append("action_type = ?")
            params.append(action_type)
        if not include_invalid:
            where.append("valid = 1")
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM transfer_records {'WHERE ' + ' AND '.join(where) if where else ''} ORDER BY recorded_at DESC LIMIT ?", (*params, limit)).fetchall()
        return [self._rec(r) for r in rows]

    def set_validity(self, record_id: str, valid: bool, reason: str | None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE transfer_records SET valid = ?, invalid_reason = ? WHERE record_id = ?", (int(valid), reason, record_id))

    # --- feedback -------------------------------------------------------------------------------------------------------

    def save_feedback(self, feedback_id: str, incident_id: str, system_id: str, round_: int, plan_id: str, body: dict[str, Any], now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO transfer_feedback (feedback_id, incident_id, system_id, round, plan_id, body, real_result, recorded_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)"
                " ON CONFLICT(feedback_id) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at WHERE transfer_feedback.real_result IS NULL",
                (feedback_id, incident_id, system_id, round_, plan_id, json.dumps(body), now, now),
            )

    def feedback(self, incident_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        where, params = ("WHERE incident_id = ?", (incident_id, limit)) if incident_id else ("", (limit,))
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM transfer_feedback {where} ORDER BY incident_id, round, plan_id LIMIT ?", params).fetchall()
        return [{**json.loads(r["body"]), "feedback_id": r["feedback_id"], "real_result": r["real_result"], "updated_at": r["updated_at"]} for r in rows]

    def finalize_feedback(self, feedback_id: str, body: dict[str, Any], real_result: str, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE transfer_feedback SET body = ?, real_result = ?, updated_at = ? WHERE feedback_id = ?", (json.dumps(body), real_result, now, feedback_id))

    def counts(self) -> dict[str, int]:
        with closing(self._connect()) as conn:
            valid = conn.execute("SELECT COUNT(*) FROM transfer_records WHERE valid = 1").fetchone()[0]
            invalid = conn.execute("SELECT COUNT(*) FROM transfer_records WHERE valid = 0").fetchone()[0]
            fb = conn.execute("SELECT COUNT(*) FROM transfer_feedback").fetchone()[0]
        return {"records_valid": valid, "records_invalid": invalid, "feedback": fb}
