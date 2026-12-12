"""Persistent side of the reliability layer: an event log, the watchdog's flags and a write probe. Plain SQL over sqlite3, same file as the other stores."""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.reliability.runtime import scrub

log = logging.getLogger("faultproof.reliability")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reliability_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    component   TEXT NOT NULL DEFAULT '',
    incident_id TEXT,
    run_id      TEXT,
    detail      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_rel_events_at ON reliability_events (id);
CREATE TABLE IF NOT EXISTS watchdog_flags (
    run_id            TEXT PRIMARY KEY,
    incident_id       TEXT NOT NULL,
    stage             TEXT NOT NULL,
    first_detected_at TEXT NOT NULL,
    last_detected_at  TEXT NOT NULL,
    idle_s            REAL NOT NULL,
    timeout_s         REAL NOT NULL,
    detections        INTEGER NOT NULL DEFAULT 1,
    cancels           INTEGER NOT NULL DEFAULT 0,
    action            TEXT NOT NULL DEFAULT 'recorded',
    resolved_at       TEXT
);
CREATE TABLE IF NOT EXISTS reliability_probe (id INTEGER PRIMARY KEY CHECK (id = 1), at TEXT NOT NULL);
-- Circuit breakers, written only when a breaker's state or failure streak changes; read back at startup.
CREATE TABLE IF NOT EXISTS breaker_state (
    name            TEXT PRIMARY KEY,
    state           TEXT NOT NULL,
    failures        INTEGER NOT NULL DEFAULT 0,
    opened_wall     REAL,
    cooldown_s      REAL NOT NULL,
    opened_count    INTEGER NOT NULL DEFAULT 0,
    last_fail_wall  REAL,
    last_error_kind TEXT,
    last_ok_wall    REAL,
    updated_at      TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class ReliabilityStore:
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
        conn = sqlite3.connect(self.db_path, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn

    # --- the write probe: "can critical records be persisted right now?" --------------------------------------------------------------------

    def probe_write(self) -> float:
        """Write and read back one row. Raises when the database cannot be written; returns the seconds it took."""
        import time

        started = time.monotonic()
        stamp = _now()
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT INTO reliability_probe (id, at) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET at = excluded.at", (stamp,))
            row = conn.execute("SELECT at FROM reliability_probe WHERE id = 1").fetchone()
        if row is None or row["at"] != stamp:
            raise sqlite3.DatabaseError("the probe row was not read back")
        return time.monotonic() - started

    # --- circuit breakers ------------------------------------------------------------------------------------------------------------------------

    def save_breaker(self, b: dict[str, Any]) -> None:
        """Best effort, like events: a breaker that cannot be stored still works in memory."""
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO breaker_state (name, state, failures, opened_wall, cooldown_s, opened_count, last_fail_wall, last_error_kind, last_ok_wall, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET state = excluded.state, failures = excluded.failures,"
                    " opened_wall = excluded.opened_wall, cooldown_s = excluded.cooldown_s, opened_count = excluded.opened_count,"
                    " last_fail_wall = excluded.last_fail_wall, last_error_kind = excluded.last_error_kind, last_ok_wall = excluded.last_ok_wall, updated_at = excluded.updated_at",
                    (b["name"], b["state"], b["failures"], b["opened_wall"], b["cooldown_s"], b["opened_count"], b["last_fail_wall"], b["last_error_kind"], b["last_ok_wall"], _now()),
                )
        except Exception:  # noqa: BLE001
            log.warning("breaker '%s' could not be stored", b.get("name"))

    def breakers(self) -> list[dict[str, Any]]:
        try:
            with closing(self._connect()) as conn:
                return [dict(r) for r in conn.execute("SELECT * FROM breaker_state ORDER BY name")]
        except Exception:  # noqa: BLE001
            log.warning("stored breakers could not be read; starting with closed breakers")
            return []

    # --- events -------------------------------------------------------------------------------------------------------------------------------

    def event(self, kind: str, component: str = "", detail: str = "", incident_id: str | None = None, run_id: str | None = None) -> bool:
        """Best effort: an event that cannot be written is logged and never breaks the caller (it is bookkeeping, not a decision)."""
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute("INSERT INTO reliability_events (at, kind, component, incident_id, run_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
                             (_now(), kind, component, incident_id, run_id, scrub(detail)))
            return True
        except Exception:  # noqa: BLE001
            log.warning("reliability event '%s' could not be stored", kind)
            return False

    def events(self, limit: int = 50, kinds: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        try:
            with closing(self._connect()) as conn:
                if kinds:
                    marks = ",".join("?" * len(kinds))
                    rows = conn.execute(f"SELECT * FROM reliability_events WHERE kind IN ({marks}) ORDER BY id DESC LIMIT ?", (*kinds, limit)).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM reliability_events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def count_events(self, kind: str) -> int:
        try:
            with closing(self._connect()) as conn:
                return int(conn.execute("SELECT COUNT(*) AS n FROM reliability_events WHERE kind = ?", (kind,)).fetchone()["n"])
        except Exception:  # noqa: BLE001
            return 0

    # --- watchdog flags -----------------------------------------------------------------------------------------------------------------------------

    def flag(self, run_id: str, incident_id: str, stage: str, idle_s: float, timeout_s: float, action: str, cancelled: bool = False) -> dict[str, Any]:
        stamp = _now()
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM watchdog_flags WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or row["resolved_at"] is not None or row["stage"] != stage:
                cancels = (row["cancels"] if row is not None else 0) + (1 if cancelled else 0)
                conn.execute(
                    "INSERT INTO watchdog_flags (run_id, incident_id, stage, first_detected_at, last_detected_at, idle_s, timeout_s, detections, cancels, action) VALUES (?,?,?,?,?,?,?,1,?,?)"
                    " ON CONFLICT(run_id) DO UPDATE SET stage=excluded.stage, first_detected_at=excluded.first_detected_at, last_detected_at=excluded.last_detected_at, idle_s=excluded.idle_s,"
                    " timeout_s=excluded.timeout_s, detections=1, cancels=excluded.cancels, action=excluded.action, resolved_at=NULL",
                    (run_id, incident_id, stage, stamp, stamp, idle_s, timeout_s, cancels, action),
                )
            else:
                conn.execute("UPDATE watchdog_flags SET last_detected_at=?, idle_s=?, detections=detections+1, cancels=cancels+?, action=? WHERE run_id=?",
                             (stamp, idle_s, 1 if cancelled else 0, action, run_id))
            return dict(conn.execute("SELECT * FROM watchdog_flags WHERE run_id = ?", (run_id,)).fetchone())

    def resolve_flag(self, run_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE watchdog_flags SET resolved_at = ? WHERE run_id = ? AND resolved_at IS NULL", (_now(), run_id))

    def flags(self, open_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        try:
            with closing(self._connect()) as conn:
                where = "WHERE resolved_at IS NULL" if open_only else ""
                return [dict(r) for r in conn.execute(f"SELECT * FROM watchdog_flags {where} ORDER BY last_detected_at DESC LIMIT ?", (limit,)).fetchall()]
        except Exception:  # noqa: BLE001
            return []

    def last_checkpoint_at(self, run_id: str) -> str | None:
        try:
            with closing(self._connect()) as conn:
                row = conn.execute("SELECT MAX(created_at) AS t FROM orchestration_checkpoints WHERE run_id = ?", (run_id,)).fetchone()
            return row["t"] if row else None
        except Exception:  # noqa: BLE001
            return None
