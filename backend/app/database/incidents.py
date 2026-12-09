"""Incident history repository: plain SQL over the stdlib ``sqlite3`` module."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from app.schemas.decision import AgentDecision
from app.schemas.incident import FaultState, IncidentRecord, ProposedAction, RootCauseCandidate

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_JSON_COLUMNS = ("affected_services", "symptoms", "root_cause_candidates", "faults", "service_first_seen")


def _to_record(row: sqlite3.Row) -> IncidentRecord:
    data = {k: row[k] for k in row.keys() if k != "seq"}
    for column in _JSON_COLUMNS:
        data[column] = json.loads(data[column])
    data["diagnosis_inconclusive"] = bool(data["diagnosis_inconclusive"])
    data["async_state"] = json.loads(data["async_state"]) if data.get("async_state") else None
    data["rca_state"] = json.loads(data["rca_state"]) if data.get("rca_state") else None
    if data["proposed_action"] is not None:
        data["proposed_action"] = json.loads(data["proposed_action"])
    return IncidentRecord.model_validate(data)


def _to_decision(row: sqlite3.Row) -> AgentDecision:
    data = {k: row[k] for k in row.keys()}
    data["input_summary"] = json.loads(data["input_summary"])
    data["output"] = json.loads(data["output"])
    return AgentDecision.model_validate(data)


class IncidentRepository:
    """Opens a short-lived connection per call, so it is safe to use from any thread.

    The database file and schema are created lazily on first use.
    """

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
                    # Databases created before phase 4 lack the "round" column.
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_decisions)")}
                    if "round" not in columns:
                        conn.execute("ALTER TABLE agent_decisions ADD COLUMN round INTEGER NOT NULL DEFAULT 1")
                        conn.commit()
                    # Databases created before the hypothesis tests lack "diagnosis_inconclusive" (existing rows are kept).
                    incident_columns = {row[1] for row in conn.execute("PRAGMA table_info(incidents)")}
                    if "diagnosis_inconclusive" not in incident_columns:
                        conn.execute("ALTER TABLE incidents ADD COLUMN diagnosis_inconclusive INTEGER NOT NULL DEFAULT 0")
                        conn.commit()
                    for column, ddl in (
                        ("faults", "TEXT NOT NULL DEFAULT '[]'"),
                        ("recovery_state", "TEXT"),
                        ("service_first_seen", "TEXT NOT NULL DEFAULT '{}'"),
                    ):
                        if column not in incident_columns:  # databases from before multi-fault support keep every row
                            conn.execute(f"ALTER TABLE incidents ADD COLUMN {column} {ddl}")
                            conn.commit()
                    if "rca_state" not in incident_columns:  # databases from before advanced root-cause reasoning keep every row
                        conn.execute("ALTER TABLE incidents ADD COLUMN rca_state TEXT")
                        conn.commit()
                    if "async_state" not in incident_columns:  # databases from before async failure intelligence keep every row
                        conn.execute("ALTER TABLE incidents ADD COLUMN async_state TEXT")
                        conn.commit()
                    if "first_bad_at" not in incident_columns:  # databases from before the per-stage timeline keep every row
                        conn.execute("ALTER TABLE incidents ADD COLUMN first_bad_at TEXT")
                        conn.commit()
                    if "diagnosis_source" not in incident_columns:
                        conn.execute("ALTER TABLE incidents ADD COLUMN diagnosis_source TEXT NOT NULL DEFAULT 'llm'")
                        conn.commit()
                self._ready = True
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def create(self, system_id: str, affected_services: list[str], symptoms: list[str], now: str, first_bad_at: str | None = None) -> IncidentRecord:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO incidents (incident_id, system_id, affected_services, symptoms, detected_at, updated_at, service_first_seen, first_bad_at)
                VALUES (
                    (SELECT printf('INC-%03d', COALESCE(MAX(seq), 0) + 1) FROM incidents),
                    ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (system_id, json.dumps(affected_services), json.dumps(symptoms), now, now, json.dumps({s: now for s in affected_services}), first_bad_at),
            )
            row = conn.execute("SELECT * FROM incidents WHERE seq = ?", (cur.lastrowid,)).fetchone()
        return _to_record(row)

    def update_findings(self, incident_id: str, affected_services: list[str], symptoms: list[str], now: str) -> None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT service_first_seen FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
            seen = json.loads(row["service_first_seen"]) if row and row["service_first_seen"] else {}
            for service in affected_services:  # when each service was FIRST seen failing is kept, never overwritten
                seen.setdefault(service, now)
            conn.execute(
                "UPDATE incidents SET affected_services = ?, symptoms = ?, updated_at = ?, service_first_seen = ? WHERE incident_id = ?",
                (json.dumps(affected_services), json.dumps(symptoms), now, json.dumps(seen), incident_id),
            )

    def set_root_causes(self, incident_id: str, candidates: list[RootCauseCandidate], now: str) -> None:
        payload = json.dumps([c.model_dump() for c in candidates])
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE incidents SET root_cause_candidates = ?, updated_at = ? WHERE incident_id = ?",
                (payload, now, incident_id),
            )

    def set_diagnosis_inconclusive(self, incident_id: str, inconclusive: bool, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE incidents SET diagnosis_inconclusive = ?, updated_at = ? WHERE incident_id = ?",
                (1 if inconclusive else 0, now, incident_id),
            )

    def set_faults(self, incident_id: str, faults: list[FaultState], now: str, recovery_state: str | None = None) -> None:
        """Replace the incident's fault list (and, when given, its overall recovery state)."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE incidents SET faults = ?, recovery_state = COALESCE(?, recovery_state), updated_at = ? WHERE incident_id = ?",
                (json.dumps([f.model_dump() for f in faults]), recovery_state, now, incident_id),
            )

    def max_round(self, incident_id: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COALESCE(MAX(round), 0) FROM agent_decisions WHERE incident_id = ?", (incident_id,)).fetchone()
        return int(row[0])

    def set_rca_state(self, incident_id: str, state: dict | None, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE incidents SET rca_state = ?, updated_at = ? WHERE incident_id = ?", (json.dumps(state) if state else None, now, incident_id))

    def set_async_state(self, incident_id: str, state: dict | None, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE incidents SET async_state = ?, updated_at = ? WHERE incident_id = ?", (json.dumps(state) if state else None, now, incident_id))

    def set_diagnosis_source(self, incident_id: str, source: str, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE incidents SET diagnosis_source = ?, updated_at = ? WHERE incident_id = ?", (source, now, incident_id)
            )

    def set_proposed_action(self, incident_id: str, action: ProposedAction, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE incidents SET proposed_action = ?, updated_at = ? WHERE incident_id = ?",
                (json.dumps(action.model_dump()), now, incident_id),
            )

    def add_decision(
        self,
        incident_id: str,
        agent: str,
        attempt: int,
        status: str,
        input_summary: dict,
        output: dict,
        now: str,
        round: int = 1,
    ) -> int:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO agent_decisions (incident_id, agent, attempt, round, status, input_summary, output, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (incident_id, agent, attempt, round, status, json.dumps(input_summary), json.dumps(output), now),
            )
        return int(cur.lastrowid)

    def count_decisions(self, incident_id: str, agent: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM agent_decisions WHERE incident_id = ? AND agent = ?", (incident_id, agent)
            ).fetchone()
        return int(row[0])

    def set_stage_status(
        self,
        incident_id: str,
        now: str,
        *,
        safety_decision: str | None = None,
        recovery_status: str | None = None,
        verification_status: str | None = None,
    ) -> None:
        """Update the phase-4 status fields of an incident (only the ones given)."""
        updates = {
            "safety_decision": safety_decision,
            "recovery_status": recovery_status,
            "verification_status": verification_status,
        }
        given = {column: value for column, value in updates.items() if value is not None}
        if not given:
            return
        assignments = ", ".join(f"{column} = ?" for column in given)  # column names come from the dict above
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE incidents SET {assignments}, updated_at = ? WHERE incident_id = ?",
                (*given.values(), now, incident_id),
            )

    def list_decisions(self, incident_id: str) -> list[AgentDecision]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM agent_decisions WHERE incident_id = ? ORDER BY id", (incident_id,)
            ).fetchall()
        return [_to_decision(r) for r in rows]

    def open_incidents_without_decisions(self) -> list[IncidentRecord]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM incidents i
                WHERE i.status = 'open'
                  AND NOT EXISTS (SELECT 1 FROM agent_decisions d WHERE d.incident_id = i.incident_id)
                ORDER BY i.seq
                """
            ).fetchall()
        return [_to_record(r) for r in rows]

    def resolve(self, incident_id: str, now: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE incidents SET status = 'resolved', resolved_at = ?, updated_at = ? WHERE incident_id = ?",
                (now, now, incident_id),
            )

    def get(self, incident_id: str) -> IncidentRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)).fetchone()
        return _to_record(row) if row else None

    def get_open(self, system_id: str) -> IncidentRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM incidents WHERE system_id = ? AND status = 'open' ORDER BY seq DESC LIMIT 1",
                (system_id,),
            ).fetchone()
        return _to_record(row) if row else None

    def list(self, system_id: str | None = None, status: str | None = None, limit: int = 100) -> list[IncidentRecord]:
        clauses, params = [], []
        if system_id:
            clauses.append("system_id = ?")
            params.append(system_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM incidents {where} ORDER BY seq DESC LIMIT ?", (*params, limit)
            ).fetchall()
        return [_to_record(r) for r in rows]
