"""Audit trail: every request the executor receives is stored with its outcome (plain SQL, sqlite3)."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from executor.models import AuditRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS executor_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    action      TEXT,
    target      TEXT,
    incident_id TEXT,
    status      TEXT NOT NULL,
    detail      TEXT NOT NULL,
    action_id   TEXT
);
-- One row per action id: the PRIMARY KEY is what makes "the same action id is carried out at most once" hold even when two
-- requests (or two executor processes) arrive at the same moment.
CREATE TABLE IF NOT EXISTS action_reservations (
    action_id  TEXT PRIMARY KEY,
    request_id INTEGER NOT NULL
);
"""


class AuditLog:
    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if not self._ready:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(self._path)) as conn:
                    conn.executescript(SCHEMA)
                    if "action_id" not in {r[1] for r in conn.execute("PRAGMA table_info(executor_requests)")}:  # audit logs from before action ids keep every row
                        conn.execute("ALTER TABLE executor_requests ADD COLUMN action_id TEXT")
                        conn.commit()
                    conn.execute(  # audit logs from before the reservation table: their action ids count as used
                        "INSERT OR IGNORE INTO action_reservations (action_id, request_id)"
                        " SELECT action_id, MIN(id) FROM executor_requests WHERE action_id IS NOT NULL GROUP BY action_id"
                    )
                    conn.commit()
                self._ready = True
        conn = sqlite3.connect(self._path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def begin(self, action: str | None, target: str | None, incident_id: str | None, action_id: str | None = None) -> int:
        """Record a request the moment it arrives (status ``received``); returns its id."""
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT INTO executor_requests (received_at, action, target, incident_id, status, detail, action_id)"
                " VALUES (?, ?, ?, ?, 'received', '', ?)",
                (now, action, target, incident_id, action_id),
            )
        return int(cur.lastrowid)

    def begin_once(self, action: str | None, target: str | None, incident_id: str | None, action_id: str) -> tuple[int, AuditRecord | None]:
        """Record a request AND reserve its action id in one write transaction.

        Returns ``(request id, None)`` when this request is the first with that id (it may act), or ``(request id, first request)``
        when the id was already reserved (it must not act). Atomic across threads and processes: the reservation is an
        ``INSERT OR IGNORE`` on a primary key inside ``BEGIN IMMEDIATE``.
        """
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        conn = self._connect()
        conn.isolation_level = None  # explicit transaction control
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "INSERT INTO executor_requests (received_at, action, target, incident_id, status, detail, action_id)"
                    " VALUES (?, ?, ?, ?, 'received', '', ?)",
                    (now, action, target, incident_id, action_id),
                )
                request_id = int(cur.lastrowid)
                reserved = conn.execute(
                    "INSERT OR IGNORE INTO action_reservations (action_id, request_id) VALUES (?, ?)", (action_id, request_id)
                ).rowcount == 1
                earlier = None
                if not reserved:
                    row = conn.execute(
                        "SELECT r.* FROM executor_requests r JOIN action_reservations a ON a.request_id = r.id WHERE a.action_id = ?",
                        (action_id,),
                    ).fetchone()
                    earlier = AuditRecord.model_validate(dict(row))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return request_id, earlier

    def finish(self, request_id: int, status: str, detail: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE executor_requests SET status = ?, detail = ? WHERE id = ?", (status, detail, request_id)
            )

    def find_by_action_id(self, action_id: str) -> AuditRecord | None:
        """The FIRST request that carried this action id (later ones are duplicates of it)."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM executor_requests WHERE action_id = ? ORDER BY id ASC LIMIT 1", (action_id,)).fetchone()
        return AuditRecord.model_validate(dict(row)) if row else None

    def list(self, incident_id: str | None = None, limit: int = 200) -> list[AuditRecord]:
        where, params = ("WHERE incident_id = ?", (incident_id,)) if incident_id else ("", ())
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM executor_requests {where} ORDER BY id DESC LIMIT ?", (*params, limit)
            ).fetchall()
        return [AuditRecord.model_validate(dict(r)) for r in rows]
