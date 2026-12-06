"""Human approvals for risky recovery actions, and the ledger that stops an action from running twice.

Plain SQL over sqlite3, in the same database file as the incident history. Every transition is a single conditional
UPDATE, so two clicks (or a click and an expiry) can never both win.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

ApprovalStatus = Literal["pending", "approved", "rejected", "expired", "cancelled"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    approval_id   TEXT PRIMARY KEY,
    incident_id   TEXT NOT NULL,
    round         INTEGER NOT NULL DEFAULT 1,
    action        TEXT NOT NULL,
    risk          TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'cancelled')),
    requested_at  TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    decided_at    TEXT,
    decided_by    TEXT,
    note          TEXT,
    consumed      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals (status, requested_at);

-- One row per executed recovery action: UNIQUE makes a second execution of the same action in the same round impossible.
CREATE TABLE IF NOT EXISTS recovery_ledger (
    incident_id TEXT NOT NULL,
    round       INTEGER NOT NULL,
    action_key  TEXT NOT NULL,
    claimed_at  TEXT NOT NULL,
    PRIMARY KEY (incident_id, round, action_key)
);
"""


class Approval(BaseModel):
    approval_id: str
    incident_id: str
    round: int
    action: dict[str, Any]
    risk: dict[str, Any]
    status: ApprovalStatus
    requested_at: str
    expires_at: str
    decided_at: str | None = None
    decided_by: str | None = None
    note: str | None = None
    consumed: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _approval(row: sqlite3.Row) -> Approval:
    data = {k: row[k] for k in row.keys()}
    data["action"], data["risk"], data["consumed"] = json.loads(data["action"]), json.loads(data["risk"]), bool(data["consumed"])
    return Approval.model_validate(data)


class ApprovalStore:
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

    def request(self, incident_id: str, round_: int, action: dict[str, Any], risk: dict[str, Any], timeout_s: float) -> Approval:
        now = datetime.now(timezone.utc)
        approval_id = f"APR-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO approvals (approval_id, incident_id, round, action, risk, status, requested_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    approval_id, incident_id, round_, json.dumps(action), json.dumps(risk),
                    now.isoformat(timespec="milliseconds"), (now + timedelta(seconds=timeout_s)).isoformat(timespec="milliseconds"),
                ),
            )
        return self.get(approval_id)  # type: ignore[return-value]

    def get(self, approval_id: str) -> Approval | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return _approval(row) if row else None

    def list(self, status: str | None = None, limit: int = 100) -> list[Approval]:
        where, params = ("WHERE status = ?", (status, limit)) if status else ("", (limit,))
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM approvals {where} ORDER BY requested_at DESC LIMIT ?", params).fetchall()
        return [_approval(r) for r in rows]

    def decide(self, approval_id: str, approve: bool, decided_by: str, note: str | None = None, now: str | None = None) -> bool:
        """Approve or reject a *pending, unexpired* approval. False if it already has a final state or ran out of time."""
        stamp = now or _now()
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ?, note = ?"
                " WHERE approval_id = ? AND status = 'pending' AND expires_at > ?",
                ("approved" if approve else "rejected", stamp, decided_by, note, approval_id, stamp),
            )
        return cur.rowcount == 1

    def expire_due(self, now: str | None = None) -> int:
        """Pending approvals past their deadline become 'expired' (the action is then never executed)."""
        stamp = now or _now()
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE approvals SET status = 'expired', decided_at = ?, decided_by = 'system', note = 'approval window elapsed'"
                " WHERE status = 'pending' AND expires_at <= ?",
                (stamp, stamp),
            )
        return cur.rowcount

    def cancel_pending(self, reason: str, now: str | None = None, keep_incidents: tuple[str, ...] = ()) -> int:
        """After a restart nobody is waiting for the old requests any more: they must not be approvable.

        ``keep_incidents``: incidents whose run is still alive in ANOTHER backend worker; their requests are not touched.
        """
        stamp = now or _now()
        marks = ", ".join("?" for _ in keep_incidents)
        keep = f" AND incident_id NOT IN ({marks})" if keep_incidents else ""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"UPDATE approvals SET status = 'cancelled', decided_at = ?, decided_by = 'system', note = ? WHERE status = 'pending'{keep}",
                (stamp, reason, *keep_incidents),
            )
        return cur.rowcount

    def cancel_for_incident(self, incident_id: str, reason: str) -> int:
        """A resumed run asks again; whatever the interrupted run had asked for must not stay approvable."""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE approvals SET status = 'cancelled', decided_at = ?, decided_by = 'system', note = ? WHERE status = 'pending' AND incident_id = ?",
                (_now(), reason, incident_id),
            )
        return cur.rowcount

    def unclaim_execution(self, incident_id: str, round_: int, action_key: str) -> bool:
        """Give back the one-shot claim of an action that was PROVEN never to have reached the executor (see crash-proof reconciliation)."""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM recovery_ledger WHERE incident_id = ? AND round = ? AND action_key = ?", (incident_id, round_, action_key))
        return cur.rowcount == 1

    def cancel(self, approval_id: str, reason: str) -> bool:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE approvals SET status = 'cancelled', decided_at = ?, decided_by = 'system', note = ?"
                " WHERE approval_id = ? AND status = 'pending'",
                (_now(), reason, approval_id),
            )
        return cur.rowcount == 1

    def consume(self, approval_id: str) -> bool:
        """Mark an approved request as used. True exactly once."""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE approvals SET consumed = 1 WHERE approval_id = ? AND status = 'approved' AND consumed = 0", (approval_id,)
            )
        return cur.rowcount == 1

    def claim_execution(self, incident_id: str, round_: int, action_key: str) -> bool:
        """True the first time an action is claimed for an incident round; False for every repeat."""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO recovery_ledger (incident_id, round, action_key, claimed_at) VALUES (?, ?, ?, ?)",
                (incident_id, round_, action_key, _now()),
            )
        return cur.rowcount == 1
