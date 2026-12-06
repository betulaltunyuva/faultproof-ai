"""Stored strategy comparisons (one row per incident, round and scope; the set itself is JSON). Plain SQL, like the other stores."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from app.agents.strategy import FailedAction, StrategySet, failed_actions_from

SCHEMA = """
CREATE TABLE IF NOT EXISTS strategy_sets (
    set_id      TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL,
    round       INTEGER NOT NULL,
    scope       TEXT NOT NULL,
    body        TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_strategy_incident ON strategy_sets (incident_id, round);
"""


class StrategyStore:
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

    def save(self, sset: StrategySet) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO strategy_sets (set_id, incident_id, round, scope, body, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(set_id) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at",
                (sset.set_id, sset.incident_id, sset.round, sset.scope, sset.model_dump_json(), sset.updated_at),
            )

    def get(self, set_id: str) -> StrategySet | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT body FROM strategy_sets WHERE set_id = ?", (set_id,)).fetchone()
        return StrategySet.model_validate_json(row["body"]) if row else None

    def for_incident(self, incident_id: str) -> list[StrategySet]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT body FROM strategy_sets WHERE incident_id = ? ORDER BY round, scope", (incident_id,)).fetchall()
        return [StrategySet.model_validate_json(r["body"]) for r in rows]

    def failed_actions(self, incident_id: str) -> list[FailedAction]:
        return failed_actions_from(self.for_incident(incident_id))

    def record_outcome(self, incident_id: str, round_: int, action_keys: set[tuple[str, str | None]], verified: bool, summary: str, now: str, scope: str | None = None) -> int:
        """What happened on the REAL system for the strategies whose steps are exactly the executed action(s). Kept apart from the simulation result."""
        changed = 0
        for sset in self.for_incident(incident_id):
            if sset.round != round_ or (scope is not None and sset.scope != scope) or sset.selected_plan_id is None:
                continue
            st = next((s for s in sset.strategies if s.plan_id == sset.selected_plan_id), None)
            if st is None or not action_keys & {(x["action"]["type"], x["action"].get("target")) for x in st.steps}:
                continue
            st.real_outcome = {"verified": verified, "summary": summary[:240], "at": now, "simulated_as": st.simulated}
            sset.updated_at = now
            self.save(sset)
            changed += 1
        return changed
