"""Durable orchestration state in the same SQLite file as the incident history.

Four tables, all created lazily (an older database simply gains them; no existing row is touched):

* ``orchestration_runs``  one row per analysis run of an incident: owner (worker id), lease, stage, status, resume counter.
* ``orchestration_checkpoints``  the LangGraph state at every stage boundary, with a checksum (a damaged row is skipped, never trusted).
* ``recovery_actions``  the action ledger: one row per attempt to change the real system, with a unique action id.
* ``service_locks``  one row per container a recovery is working on (service-level mutual exclusion across incidents and workers).

Every transition that decides who may act is ONE conditional statement inside ``BEGIN IMMEDIATE``, so two backend workers can never both win.
Docker actions can never be exactly-once from outside Docker; what this gives is "at most once per action id, and never repeated
without first finding out what happened" (see ``docs/CRASH_PROOF_ORCHESTRATION_REPORT.md``).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

SCHEMA = """
CREATE TABLE IF NOT EXISTS orchestration_runs (
    run_id           TEXT PRIMARY KEY,
    incident_id      TEXT NOT NULL,
    status           TEXT NOT NULL,
    stage            TEXT,
    round            INTEGER NOT NULL DEFAULT 1,
    owner_id         TEXT,
    lease_expires_at TEXT,
    started_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    finished_at      TEXT,
    resume_count     INTEGER NOT NULL DEFAULT 0,
    outcome          TEXT,
    note             TEXT NOT NULL DEFAULT '',
    history          TEXT NOT NULL DEFAULT '[]'
);
-- at most one unfinished run per incident, whatever the number of workers
CREATE UNIQUE INDEX IF NOT EXISTS uq_runs_active ON orchestration_runs (incident_id) WHERE finished_at IS NULL;

CREATE TABLE IF NOT EXISTS orchestration_checkpoints (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    incident_id TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    stage       TEXT NOT NULL,
    phase       TEXT NOT NULL,
    state       TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_run ON orchestration_checkpoints (run_id, id);

CREATE TABLE IF NOT EXISTS recovery_actions (
    action_id   TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    round       INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    target      TEXT,
    idem_key    TEXT NOT NULL,
    status      TEXT NOT NULL,
    owner_id    TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);
-- the same action of the same round can be live only once; a failed or never-applied one may be tried again
CREATE UNIQUE INDEX IF NOT EXISTS uq_actions_live ON recovery_actions (idem_key) WHERE status IN ('executing', 'executed', 'unknown');
CREATE INDEX IF NOT EXISTS idx_actions_incident ON recovery_actions (incident_id);

CREATE TABLE IF NOT EXISTS service_locks (
    resource    TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    owner_id    TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at  TEXT NOT NULL
);
"""

# run statuses (what the dashboard shows)
RUN_ACTIVE = ("running", "interrupted", "resuming", "awaiting_approval", "reconciliation_required")
RUN_FINAL = ("recovered", "completed", "failed", "needs_attention")
LIVE_ACTION = ("executing", "executed", "unknown")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _later(seconds: float, now: str | None = None) -> str:
    base = datetime.fromisoformat(now) if now else datetime.now(timezone.utc)
    return (base + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def checksum(state_json: str) -> str:
    return hashlib.sha256(state_json.encode("utf-8")).hexdigest()


class RunRecord(BaseModel):
    run_id: str
    incident_id: str
    status: str
    stage: str | None = None
    round: int = 1
    owner_id: str | None = None
    lease_expires_at: str | None = None
    started_at: str
    updated_at: str
    finished_at: str | None = None
    resume_count: int = 0
    outcome: str | None = None
    note: str = ""
    history: list[dict[str, Any]] = []


class ActionRecord(BaseModel):
    action_id: str
    incident_id: str
    round: int
    action_type: str
    target: str | None = None
    idem_key: str
    status: str  # executing | executed | failed | unknown | not_applied | reconciled
    owner_id: str | None = None
    created_at: str
    updated_at: str
    detail: str = ""


class Checkpoint(BaseModel):
    run_id: str
    seq: int
    stage: str
    phase: str  # enter | exit
    state: dict[str, Any]
    created_at: str


def display_state(run: RunRecord | None, lease_live: bool | None = None, incident_open: bool = True) -> str:
    """The state the dashboard shows. A run that claims to be 'running' but whose lease ran out is 'interrupted'."""
    if run is None:
        return "unknown"
    if run.finished_at is None and run.status in ("running", "awaiting_approval", "resuming") and lease_live is False:
        return "interrupted"
    return run.status


def idem_key(incident_id: str, round_: int, action_type: str, target: str | None) -> str:
    return f"{incident_id}|{round_}|{action_type}|{target or ''}"


class DurabilityStore:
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
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)  # explicit transactions below
        conn.row_factory = sqlite3.Row
        return conn

    # --- runs ---------------------------------------------------------------------------------

    @staticmethod
    def _run(row: sqlite3.Row) -> RunRecord:
        data = {k: row[k] for k in row.keys()}
        data["history"] = json.loads(data["history"] or "[]")
        return RunRecord.model_validate(data)

    def get_run(self, run_id: str) -> RunRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM orchestration_runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def active_run(self, incident_id: str) -> RunRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM orchestration_runs WHERE incident_id = ? AND finished_at IS NULL", (incident_id,)).fetchone()
        return self._run(row) if row else None

    def latest_run(self, incident_id: str) -> RunRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM orchestration_runs WHERE incident_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1", (incident_id,)).fetchone()
        return self._run(row) if row else None

    def list_runs(self, limit: int = 200) -> list[RunRecord]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM orchestration_runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
        return [self._run(r) for r in rows]

    def lease_live(self, run: RunRecord, now: str | None = None) -> bool:
        return bool(run.lease_expires_at and run.lease_expires_at > (now or _now()))

    def start_run(self, incident_id: str, owner_id: str, lease_s: float, round_: int = 1, now: str | None = None) -> RunRecord | None:
        """A new run. None when the incident already has an unfinished run (somebody else's, or an interrupted one to resume)."""
        stamp = now or _now()
        run_id = f"RUN-{uuid.uuid4().hex[:10]}"
        with closing(self._connect()) as conn:
            try:
                conn.execute(
                    "INSERT INTO orchestration_runs (run_id, incident_id, status, stage, round, owner_id, lease_expires_at, started_at, updated_at, history)"
                    " VALUES (?, ?, 'running', 'start', ?, ?, ?, ?, ?, ?)",
                    (run_id, incident_id, round_, owner_id, _later(lease_s, stamp), stamp, stamp, json.dumps([{"at": stamp, "status": "running", "stage": "start"}])),
                )
            except sqlite3.IntegrityError:
                return None
        return self.get_run(run_id)

    def claim_resume(self, incident_id: str, owner_id: str, lease_s: float, max_resumes: int, now: str | None = None) -> tuple[str, RunRecord | None]:
        """Take over an unfinished run whose lease has run out. One atomic statement: of several workers exactly one gets ``claimed``.

        Returns (verdict, run): ``claimed`` | ``busy`` (a live lease belongs to someone) | ``exhausted`` (resumed too often: finished as failed) | ``none``.
        """
        stamp = now or _now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM orchestration_runs WHERE incident_id = ? AND finished_at IS NULL", (incident_id,)).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return "none", None
                run = self._run(row)
                if run.lease_expires_at and run.lease_expires_at > stamp:
                    conn.execute("COMMIT")
                    return "busy", run
                if run.resume_count >= max_resumes:
                    history = run.history + [{"at": stamp, "status": "failed", "stage": run.stage, "note": f"resumed {run.resume_count} times already"}]
                    conn.execute(
                        "UPDATE orchestration_runs SET status='failed', finished_at=?, updated_at=?, outcome='resume_limit', note=?, history=? WHERE run_id=?",
                        (stamp, stamp, f"the run was interrupted {run.resume_count + 1} times (limit {max_resumes}); it is not resumed again", json.dumps(history), run.run_id),
                    )
                    conn.execute("COMMIT")
                    return "exhausted", self.get_run(run.run_id)
                history = run.history + [{"at": stamp, "status": "resuming", "stage": run.stage, "note": f"taken over from {run.owner_id}"}]
                conn.execute(
                    "UPDATE orchestration_runs SET status='resuming', owner_id=?, lease_expires_at=?, resume_count=resume_count+1, updated_at=?, history=? WHERE run_id=?",
                    (owner_id, _later(lease_s, stamp), stamp, json.dumps(history[-40:]), run.run_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return "claimed", self.get_run(run.run_id)

    def stale_runs(self, now: str | None = None) -> list[RunRecord]:
        """Unfinished runs nobody keeps alive (their lease ran out): the candidates to resume after a restart."""
        stamp = now or _now()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM orchestration_runs WHERE finished_at IS NULL AND (lease_expires_at IS NULL OR lease_expires_at <= ?) ORDER BY started_at", (stamp,)
            ).fetchall()
        return [self._run(r) for r in rows]

    def heartbeat(self, run_id: str, owner_id: str, lease_s: float) -> bool:
        stamp = _now()
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE orchestration_runs SET lease_expires_at=?, updated_at=? WHERE run_id=? AND owner_id=? AND finished_at IS NULL",
                (_later(lease_s, stamp), stamp, run_id, owner_id),
            )
        return cur.rowcount == 1

    def set_progress(self, run_id: str, owner_id: str, *, stage: str | None = None, status: str | None = None, round_: int | None = None, note: str | None = None) -> bool:
        """Update stage/status; only the owner of the run may. Every change of status is kept in the run's history."""
        stamp = _now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM orchestration_runs WHERE run_id=? AND owner_id=? AND finished_at IS NULL", (run_id, owner_id)).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return False
                run = self._run(row)
                history = run.history
                new_status = status or run.status
                if new_status != run.status or (stage and stage != run.stage):
                    history = (history + [{"at": stamp, "status": new_status, "stage": stage or run.stage, **({"note": note} if note else {})}])[-40:]
                conn.execute(
                    "UPDATE orchestration_runs SET status=?, stage=?, round=?, note=COALESCE(?, note), updated_at=?, history=? WHERE run_id=?",
                    (new_status, stage or run.stage, round_ or run.round, note, stamp, json.dumps(history), run_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return True

    def finish_run(self, run_id: str, status: str, outcome: str | None, note: str = "") -> None:
        stamp = _now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT history FROM orchestration_runs WHERE run_id=?", (run_id,)).fetchone()
                history = json.loads(row["history"] or "[]") if row else []
                history = (history + [{"at": stamp, "status": status, "note": note or outcome or ""}])[-40:]
                conn.execute(
                    "UPDATE orchestration_runs SET status=?, outcome=?, note=?, finished_at=?, updated_at=?, lease_expires_at=NULL, history=? WHERE run_id=?",
                    (status, outcome, note, stamp, stamp, json.dumps(history), run_id),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def interrupt_run(self, run_id: str, owner_id: str) -> None:
        """A clean shutdown: the run is marked interrupted with an already-expired lease, so the next start (or another worker) resumes it at once."""
        stamp = _now()
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE orchestration_runs SET status='interrupted', lease_expires_at=?, updated_at=? WHERE run_id=? AND owner_id=? AND finished_at IS NULL",
                (stamp, stamp, run_id, owner_id),
            )

    def release_hold(self, run_id: str) -> bool:
        """A person reconciled the unknown action: the run may be resumed (its lease is expired so the watcher picks it up)."""
        stamp = _now()
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE orchestration_runs SET status='interrupted', lease_expires_at=?, updated_at=? WHERE run_id=? AND finished_at IS NULL AND status='reconciliation_required'",
                (stamp, stamp, run_id),
            )
        return cur.rowcount == 1

    def hold_run(self, run_id: str, status: str, note: str) -> None:
        """Leave a run unfinished in a state that needs a person (e.g. reconciliation_required): nobody resumes it automatically."""
        stamp = _now()
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE orchestration_runs SET status=?, note=?, updated_at=?, lease_expires_at='9999-12-31T00:00:00+00:00' WHERE run_id=? AND finished_at IS NULL",
                (status, note, stamp, run_id),
            )

    # --- checkpoints --------------------------------------------------------------------------

    def save_checkpoint(self, run_id: str, incident_id: str, stage: str, phase: str, state: dict[str, Any]) -> int:
        payload = json.dumps(state, default=str, sort_keys=True)
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM orchestration_checkpoints WHERE run_id = ?", (run_id,)).fetchone()
            seq = int(row[0]) + 1
            conn.execute(
                "INSERT INTO orchestration_checkpoints (run_id, incident_id, seq, stage, phase, state, checksum, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, incident_id, seq, stage, phase, payload, checksum(payload), _now()),
            )
            # a run only needs its latest boundaries to resume; the history stays small
            conn.execute("DELETE FROM orchestration_checkpoints WHERE run_id = ? AND seq <= ?", (run_id, seq - 60))
        return seq

    def latest_checkpoint(self, run_id: str) -> tuple[Checkpoint | None, int]:
        """The newest checkpoint that is intact, and how many newer damaged ones were skipped (never trusted, never guessed)."""
        skipped = 0
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM orchestration_checkpoints WHERE run_id = ? ORDER BY id DESC", (run_id,)).fetchall()
        for row in rows:
            try:
                if checksum(row["state"]) != row["checksum"]:
                    raise ValueError("checksum mismatch")
                state = json.loads(row["state"])
                if not isinstance(state, dict) or "incident_id" not in state:
                    raise ValueError("not a state")
                return Checkpoint(run_id=row["run_id"], seq=row["seq"], stage=row["stage"], phase=row["phase"], state=state, created_at=row["created_at"]), skipped
            except (ValueError, TypeError):
                skipped += 1
        return None, skipped

    def checkpoints(self, run_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT seq, stage, phase, created_at, checksum FROM orchestration_checkpoints WHERE run_id = ? ORDER BY id DESC LIMIT ?", (run_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # --- action ledger ------------------------------------------------------------------------

    @staticmethod
    def _action(row: sqlite3.Row) -> ActionRecord:
        return ActionRecord.model_validate({k: row[k] for k in row.keys()})

    def begin_action(self, incident_id: str, round_: int, action_type: str, target: str | None, owner_id: str) -> tuple[ActionRecord | None, ActionRecord | None]:
        """Write the intent BEFORE the real call. Returns (new record, None), or (None, the live record that blocks a second one)."""
        stamp = _now()
        key = idem_key(incident_id, round_, action_type, target)
        action_id = f"ACT-{uuid.uuid4().hex[:12]}"
        with closing(self._connect()) as conn:
            open_one = conn.execute("SELECT action_id FROM recovery_actions WHERE target IS ? AND status IN ('executing', 'unknown') LIMIT 1", (target,)).fetchone()
            if open_one is not None:  # an earlier action on this service never reported back: nothing else may touch it until it is reconciled
                return None, self.get_action(open_one["action_id"])
            try:
                conn.execute(
                    "INSERT INTO recovery_actions (action_id, incident_id, round, action_type, target, idem_key, status, owner_id, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'executing', ?, ?, ?)",
                    (action_id, incident_id, round_, action_type, target, key, owner_id, stamp, stamp),
                )
            except sqlite3.IntegrityError:
                return None, self.live_action(incident_id, round_, action_type, target)
        return self.get_action(action_id), None

    def get_action(self, action_id: str) -> ActionRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM recovery_actions WHERE action_id = ?", (action_id,)).fetchone()
        return self._action(row) if row else None

    def live_action(self, incident_id: str, round_: int, action_type: str, target: str | None) -> ActionRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM recovery_actions WHERE idem_key = ? AND status IN ('executing', 'executed', 'unknown') ORDER BY created_at DESC LIMIT 1",
                (idem_key(incident_id, round_, action_type, target),),
            ).fetchone()
        return self._action(row) if row else None

    def finish_action(self, action_id: str, status: str, detail: str = "") -> None:
        with closing(self._connect()) as conn:
            conn.execute("UPDATE recovery_actions SET status=?, detail=?, updated_at=? WHERE action_id=?", (status, detail[:400], _now(), action_id))

    def list_actions(self, incident_id: str | None = None, limit: int = 200) -> list[ActionRecord]:
        where, params = ("WHERE incident_id = ?", (incident_id, limit)) if incident_id else ("", (limit,))
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM recovery_actions {where} ORDER BY created_at DESC LIMIT ?", params).fetchall()
        return [self._action(r) for r in rows]

    def unresolved_actions(self, incident_id: str | None = None) -> list[ActionRecord]:
        """Actions whose result nobody recorded (the process died while the executor was working)."""
        where, params = ("AND incident_id = ?", (incident_id,)) if incident_id else ("", ())
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM recovery_actions WHERE status IN ('executing', 'unknown') {where} ORDER BY created_at", params).fetchall()
        return [self._action(r) for r in rows]

    # --- service locks ------------------------------------------------------------------------

    def acquire_lock(self, resource: str, incident_id: str, owner_id: str, ttl_s: float) -> tuple[bool, str]:
        """One recovery at a time per service. Re-entrant for the same incident. An EXPIRED lock is only taken over when no action of
        its holder on that service is still unresolved: an expired lock around an action nobody has accounted for is not free."""
        stamp = _now()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM service_locks WHERE resource = ?", (resource,)).fetchone()
                if row is not None and row["incident_id"] != incident_id:
                    if row["expires_at"] > stamp:
                        conn.execute("COMMIT")
                        return False, f"'{resource}' is locked by {row['incident_id']} until {row['expires_at']}"
                    open_action = conn.execute(
                        "SELECT action_id FROM recovery_actions WHERE incident_id = ? AND target = ? AND status IN ('executing', 'unknown') LIMIT 1", (row["incident_id"], resource)
                    ).fetchone()
                    if open_action is not None:
                        conn.execute("COMMIT")
                        return False, f"the expired lock on '{resource}' belongs to {row['incident_id']} whose action {open_action['action_id']} is unresolved; reconcile it first"
                conn.execute(
                    "INSERT INTO service_locks (resource, incident_id, owner_id, acquired_at, expires_at) VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(resource) DO UPDATE SET incident_id=excluded.incident_id, owner_id=excluded.owner_id, acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
                    (resource, incident_id, owner_id, stamp, _later(ttl_s, stamp)),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return True, "acquired"

    def release_lock(self, resource: str, incident_id: str, owner_id: str) -> None:
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM service_locks WHERE resource = ? AND incident_id = ? AND owner_id = ?", (resource, incident_id, owner_id))

    def release_incident_locks(self, incident_id: str) -> int:
        with closing(self._connect()) as conn:
            cur = conn.execute("DELETE FROM service_locks WHERE incident_id = ?", (incident_id,))
        return cur.rowcount

    def locks(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM service_locks ORDER BY acquired_at").fetchall()
        return [dict(r) for r in rows]
