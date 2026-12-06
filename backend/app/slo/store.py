"""SLO samples and breach history (SQLite, same file as the incidents). Also the confirmation logic: a breach is real after N consecutive evaluations."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.slo.evaluator import SloReport

SCHEMA = """
CREATE TABLE IF NOT EXISTS slo_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT, system_id TEXT NOT NULL, service_id TEXT NOT NULL, ts TEXT NOT NULL, state TEXT NOT NULL,
    requests REAL, error_rate REAL, availability REAL, p95 REAL, p99 REAL, budget_consumed REAL
);
CREATE INDEX IF NOT EXISTS idx_slo_samples ON slo_samples (system_id, service_id, id);
CREATE TABLE IF NOT EXISTS slo_breaches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, system_id TEXT NOT NULL, service_id TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
    kinds TEXT NOT NULL DEFAULT '[]', peak_error_rate REAL, peak_p95 REAL, inherited_from TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_slo_breaches ON slo_breaches (system_id, service_id, id);
"""
KEEP_SAMPLES = 3000  # per system


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class SloStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._ready = False
        self._lock = threading.Lock()
        self._streak: dict[tuple[str, str], int] = {}  # consecutive breaching evaluations (in memory: after a restart confirmation starts again, never earlier)
        self._first: dict[tuple[str, str], str] = {}
        self.transient: dict[tuple[str, str], int] = {}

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

    def observe(self, report: SloReport, confirm: int, now: str | None = None) -> set[str]:
        """Store the evaluation and return the services whose breach is CONFIRMED (``confirm`` consecutive breaching evaluations)."""
        stamp = now or report.evaluated_at or _now()
        confirmed: set[str] = set()
        with closing(self._connect()) as conn, conn:
            for s in report.services:
                key = (report.system_id, s.service)
                conn.execute(
                    "INSERT INTO slo_samples (system_id, service_id, ts, state, requests, error_rate, availability, p95, p99, budget_consumed) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (report.system_id, s.service, stamp, s.state, s.requests, s.error_rate, s.availability, s.p95_s, s.p99_s, s.budget_consumed),
                )
                open_row = conn.execute("SELECT * FROM slo_breaches WHERE system_id=? AND service_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1", key).fetchone()
                if s.state == "breach":
                    if key not in self._first:
                        self._first[key] = stamp
                    self._streak[key] = self._streak.get(key, 0) + 1
                    if open_row is not None:
                        confirmed.add(s.service)
                        conn.execute(
                            "UPDATE slo_breaches SET kinds=?, peak_error_rate=MAX(COALESCE(peak_error_rate,0), ?), peak_p95=MAX(COALESCE(peak_p95,0), ?), inherited_from=? WHERE id=?",
                            (json.dumps(sorted({b.kind for b in s.breaches} | set(json.loads(open_row["kinds"])))), s.error_rate or 0, s.p95_s or 0, json.dumps(s.inherited_from), open_row["id"]),
                        )
                    elif self._streak[key] >= confirm:
                        confirmed.add(s.service)
                        conn.execute(
                            "INSERT INTO slo_breaches (system_id, service_id, started_at, kinds, peak_error_rate, peak_p95, inherited_from) VALUES (?,?,?,?,?,?,?)",
                            (*key, self._first[key], json.dumps(sorted(b.kind for b in s.breaches)), s.error_rate, s.p95_s, json.dumps(s.inherited_from)),
                        )
                elif s.state == "ok":  # only a verdict that says "fine" ends a breach; no traffic / too little data leaves it open
                    if 0 < self._streak.get(key, 0) < confirm and open_row is None:
                        self.transient[key] = self.transient.get(key, 0) + 1  # a short blip: remembered as transient, never alarmed
                    self._streak[key] = 0
                    self._first.pop(key, None)
                    if open_row is not None:
                        conn.execute("UPDATE slo_breaches SET ended_at=? WHERE id=?", (stamp, open_row["id"]))
                elif open_row is not None:
                    confirmed.add(s.service)  # still open: silence is not recovery
            conn.execute(
                "DELETE FROM slo_samples WHERE system_id=? AND id <= (SELECT MAX(id) FROM slo_samples WHERE system_id=?) - ?", (report.system_id, report.system_id, KEEP_SAMPLES)
            )
        return confirmed

    def open_breaches(self, system_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM slo_breaches WHERE system_id=? AND ended_at IS NULL", (system_id,)).fetchall()
        now = datetime.now(timezone.utc)
        out = []
        for r in rows:
            d = self._breach(r)
            d["duration_s"] = round((now - datetime.fromisoformat(r["started_at"])).total_seconds(), 1)
            out.append(d)
        return out

    @staticmethod
    def _breach(r: sqlite3.Row) -> dict[str, Any]:
        d = {k: r[k] for k in r.keys()}
        d["kinds"], d["inherited_from"] = json.loads(d["kinds"]), json.loads(d["inherited_from"])
        return d

    def breaches(self, system_id: str, since: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM slo_breaches WHERE system_id=? AND (? IS NULL OR ended_at IS NULL OR ended_at >= ?) ORDER BY id DESC LIMIT ?", (system_id, since, since, limit)
            ).fetchall()
        out = []
        for r in rows:
            d = self._breach(r)
            end = datetime.fromisoformat(r["ended_at"]) if r["ended_at"] else datetime.now(timezone.utc)
            d["duration_s"] = round((end - datetime.fromisoformat(r["started_at"])).total_seconds(), 1)
            out.append(d)
        return out

    def samples(self, system_id: str, minutes: int = 30, service: str | None = None) -> list[dict[str, Any]]:
        since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="milliseconds")
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM slo_samples WHERE system_id=? AND ts >= ? AND (? IS NULL OR service_id=?) ORDER BY id", (system_id, since, service, service)
            ).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]
