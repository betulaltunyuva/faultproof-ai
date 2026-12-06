"""Early warnings and their history (SQLite, same file as the incidents; plain SQL). A warning is never written to the incidents table."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS predictive_warnings (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    warning_id TEXT UNIQUE,
    system_id TEXT NOT NULL, service_id TEXT NOT NULL, metric TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL, risk_level TEXT NOT NULL, risk_index REAL, peak_level TEXT NOT NULL DEFAULT 'MEDIUM',
    horizon_s REAL NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_seen_at TEXT, closed_at TEXT, expires_at TEXT NOT NULL,
    created_ts REAL NOT NULL, expires_ts REAL NOT NULL, closed_ts REAL,
    metrics_used TEXT NOT NULL DEFAULT '[]', baseline TEXT NOT NULL DEFAULT '{}', evidence TEXT NOT NULL DEFAULT '{}', missing TEXT NOT NULL DEFAULT '[]',
    forecast TEXT, reasoning TEXT NOT NULL DEFAULT '[]', data_quality TEXT NOT NULL DEFAULT '{}', status_reason TEXT NOT NULL DEFAULT '',
    linked_incident_id TEXT, link_relation TEXT, outcome TEXT NOT NULL DEFAULT 'pending', outcome_reason TEXT NOT NULL DEFAULT '', outcome_at TEXT,
    updates INTEGER NOT NULL DEFAULT 0, suppressed INTEGER NOT NULL DEFAULT 0, cycles_seen INTEGER NOT NULL DEFAULT 1, cycles_missing INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pw_system ON predictive_warnings (system_id, status, seq);
CREATE INDEX IF NOT EXISTS idx_pw_incident ON predictive_warnings (linked_incident_id);
CREATE TABLE IF NOT EXISTS predictive_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, warning_id TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_pe_warning ON predictive_events (warning_id, id);
"""
JSON_COLS = ("metrics_used", "baseline", "evidence", "missing", "forecast", "reasoning", "data_quality")
OPEN_STATUSES = ("PREDICTIVE_WARNING", "CONFIRMED_ANOMALY", "UNKNOWN")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _row(r: sqlite3.Row) -> dict[str, Any]:
    d = {k: r[k] for k in r.keys() if k != "seq"}
    for c in JSON_COLS:
        d[c] = json.loads(d[c]) if d.get(c) else (None if c == "forecast" else ({} if c in ("baseline", "evidence", "data_quality") else []))
    return d


class PredictiveStore:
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

    # writes ---------------------------------------------------------------------------------------------------------------
    def create(self, w: dict[str, Any], now: float) -> dict[str, Any]:
        cols = {**w, "created_at": iso(now), "updated_at": iso(now), "last_seen_at": iso(now), "created_ts": now}
        for c in JSON_COLS:
            if c in cols:
                cols[c] = json.dumps(cols[c])
        keys = list(cols)
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(f"INSERT INTO predictive_warnings (warning_id, {', '.join(keys)}) VALUES ((SELECT printf('PW-%03d', COALESCE(MAX(seq), 0) + 1) FROM predictive_warnings), {', '.join('?' * len(keys))})",
                               [cols[k] for k in keys])
            row = conn.execute("SELECT * FROM predictive_warnings WHERE seq = ?", (cur.lastrowid,)).fetchone()
        return _row(row)

    def update(self, warning_id: str, now: float, **fields: Any) -> None:
        for c in JSON_COLS:
            if c in fields:
                fields[c] = json.dumps(fields[c])
        fields["updated_at"] = iso(now)
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE predictive_warnings SET {sets} WHERE warning_id = ?", [*fields.values(), warning_id])

    def bump(self, warning_id: str, column: str, by: int = 1) -> None:
        assert column in ("suppressed", "cycles_seen", "cycles_missing", "updates")
        with closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE predictive_warnings SET {column} = {column} + ? WHERE warning_id = ?", (by, warning_id))

    def event(self, warning_id: str, kind: str, reason: str, now: float, detail: dict[str, Any] | None = None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT INTO predictive_events (warning_id, at, kind, reason, detail) VALUES (?,?,?,?,?)", (warning_id, iso(now), kind, reason, json.dumps(detail or {})))

    # reads ----------------------------------------------------------------------------------------------------------------
    def get(self, warning_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            r = conn.execute("SELECT * FROM predictive_warnings WHERE warning_id = ?", (warning_id,)).fetchone()
        return _row(r) if r else None

    def events(self, warning_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT at, kind, reason, detail FROM predictive_events WHERE warning_id = ? ORDER BY id", (warning_id,)).fetchall()
        return [{"at": r["at"], "kind": r["kind"], "reason": r["reason"], "detail": json.loads(r["detail"])} for r in rows]

    def list(self, system_id: str | None = None, statuses: tuple[str, ...] | None = None, service_id: str | None = None, limit: int = 100, incident_id: str | None = None) -> list[dict[str, Any]]:
        where, params = [], []
        for col, val in (("system_id", system_id), ("service_id", service_id), ("linked_incident_id", incident_id)):
            if val:
                where.append(f"{col} = ?")
                params.append(val)
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            params.extend(statuses)
        sql = "SELECT * FROM predictive_warnings" + (f" WHERE {' AND '.join(where)}" if where else "") + " ORDER BY seq DESC LIMIT ?"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, [*params, limit]).fetchall()
        return [_row(r) for r in rows]

    def active(self, system_id: str, service_id: str | None = None, metric: str | None = None) -> list[dict[str, Any]]:
        rows = self.list(system_id, OPEN_STATUSES, service_id, limit=500)
        return [r for r in rows if metric is None or r["metric"] == metric]

    def last_closed(self, system_id: str, service_id: str, metric: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            r = conn.execute("SELECT * FROM predictive_warnings WHERE system_id=? AND service_id=? AND metric=? AND closed_ts IS NOT NULL ORDER BY closed_ts DESC LIMIT 1", (system_id, service_id, metric)).fetchone()
        return _row(r) if r else None

    def pending_outcomes(self, system_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM predictive_warnings WHERE system_id=? AND outcome='pending'", (system_id,)).fetchall()
        return [_row(r) for r in rows]

    def summary(self, system_id: str | None = None) -> dict[str, Any]:
        """Raw counts only. Accuracy figures are deliberately not computed here: they need the final benchmark."""
        where, params = ("WHERE system_id = ?", (system_id,)) if system_id else ("", ())
        with closing(self._connect()) as conn:
            by_status = {r["status"]: r["n"] for r in conn.execute(f"SELECT status, COUNT(*) n FROM predictive_warnings {where} GROUP BY status", params)}
            by_outcome = {r["outcome"]: r["n"] for r in conn.execute(f"SELECT outcome, COUNT(*) n FROM predictive_warnings {where} GROUP BY outcome", params)}
        return {"by_status": by_status, "by_outcome": by_outcome, "total": sum(by_status.values()),
                "note": "Counts only. Unmeasurable outcomes are 'not_evaluable' and are never counted as hits or false alarms. Prediction accuracy is evaluated in the final benchmark, not here."}
