"""Security decision log: one record per suspicious event, whether it came from a live incident or from the adversarial test lab.

Test-lab records are always ``test_mode=True`` (synthetic data); the dashboard never shows them as real security incidents.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

Decision = Literal["blocked", "neutralized", "flagged", "downgraded", "allowed"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS security_events (
    event_id    TEXT PRIMARY KEY,
    ts          TEXT NOT NULL,
    test_mode   INTEGER NOT NULL DEFAULT 0,
    run_id      TEXT,
    incident_id TEXT,
    attack_type TEXT NOT NULL,
    body        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_security_events_run ON security_events (run_id);
CREATE INDEX IF NOT EXISTS idx_security_events_incident ON security_events (incident_id);
CREATE TABLE IF NOT EXISTS security_runs (
    run_id      TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    status      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    body        TEXT NOT NULL
);
"""


class SecurityEvent(BaseModel):
    event_id: str
    ts: str
    test_mode: bool = False
    run_id: str | None = None
    incident_id: str | None = None
    attack_type: str = Field(description="What kind of manipulation: prompt_injection, forged_evidence, foreign_evidence, unauthorized_action, ...")
    untrusted_source: str = Field(description="Where the untrusted data came from, e.g. 'log:order', 'llm:planning', 'memory:INC-004'.")
    agent: str = Field(description="The agent (or component) that met it.")
    control: str = Field(description="The deterministic control that decided.")
    decision: Decision
    blocked_action: str | None = None
    evidence: list[str] = Field(default_factory=list)
    outcome: str
    details: dict[str, Any] = Field(default_factory=dict)


class SecurityStore:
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

    def add_event(self, event: SecurityEvent) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO security_events (event_id, ts, test_mode, run_id, incident_id, attack_type, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event.event_id, event.ts, int(event.test_mode), event.run_id, event.incident_id, event.attack_type, event.model_dump_json()),
            )

    def events(self, *, run_id: str | None = None, incident_id: str | None = None, test_mode: bool | None = None, limit: int = 200) -> list[SecurityEvent]:
        sql, args = "SELECT body FROM security_events WHERE 1=1", []
        for column, value in (("run_id", run_id), ("incident_id", incident_id)):
            if value is not None:
                sql, args = sql + f" AND {column} = ?", [*args, value]
        if test_mode is not None:
            sql, args = sql + " AND test_mode = ?", [*args, int(test_mode)]
        with closing(self._connect()) as conn:
            rows = conn.execute(sql + " ORDER BY ts DESC LIMIT ?", [*args, limit]).fetchall()
        return [SecurityEvent.model_validate_json(r["body"]) for r in rows]

    def save_run(self, run_id: str, scenario_id: str, status: str, started_at: str, body: dict[str, Any]) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO security_runs (run_id, scenario_id, status, started_at, body) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(run_id) DO UPDATE SET status = excluded.status, body = excluded.body",
                (run_id, scenario_id, status, started_at, json.dumps(body)),
            )

    def runs(self, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT body FROM security_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [json.loads(r["body"]) for r in rows]

    def run(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT body FROM security_runs WHERE run_id = ?", (run_id,)).fetchone()
        return json.loads(row["body"]) if row else None

    def mark_interrupted(self) -> int:
        count = 0
        for body in self.runs(500):
            if body.get("status") == "running":
                body["status"], body["summary"] = "error", "the backend stopped while this test was running"
                self.save_run(body["run_id"], body["scenario_id"], "error", body["started_at"], body)
                count += 1
        return count


class SecurityMonitor:
    """Records security events (always in memory, also in the store when there is one). Never raises: logging must not break an analysis."""

    def __init__(self, store: SecurityStore | None = None, *, test_mode: bool = False, run_id: str | None = None) -> None:
        self.store, self.test_mode, self.run_id = store, test_mode, run_id
        self.events: list[SecurityEvent] = []

    def record(
        self, *, attack_type: str, untrusted_source: str, agent: str, control: str, decision: Decision, outcome: str,
        incident_id: str | None = None, blocked_action: str | None = None, evidence: list[str] | None = None, details: dict[str, Any] | None = None,
    ) -> SecurityEvent:
        event = SecurityEvent(
            event_id=f"SEC-{uuid.uuid4().hex[:10]}", ts=datetime.now(timezone.utc).isoformat(timespec="milliseconds"), test_mode=self.test_mode, run_id=self.run_id,
            incident_id=incident_id, attack_type=attack_type, untrusted_source=untrusted_source[:120], agent=agent, control=control, decision=decision,
            blocked_action=blocked_action, evidence=(evidence or [])[:12], outcome=outcome[:300], details=details or {},
        )
        self.events.append(event)
        if self.store is not None:
            try:
                self.store.add_event(event)
            except Exception:  # noqa: BLE001 - a full disk must not stop an analysis
                pass
        return event
