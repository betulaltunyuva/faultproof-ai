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
