"""Incident memory: what happened before, what was concluded and what was tried, with a simple similarity search.

SQLite + weighted Jaccard similarity over the signature features: easy to read, test and explain. ``MemoryIndex``
is the seam where an embedding/vector index could be plugged in later without touching the agents.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from app.memory.signature import Signature, redact

WEIGHTS = {"affected": 0.35, "error_kinds": 0.35, "edges": 0.30}
MIN_SIMILARITY = 0.4
SEARCH_WINDOW = 500  # most recent records of the system that are compared

SCHEMA = """
CREATE TABLE IF NOT EXISTS incident_memory (
    incident_id          TEXT PRIMARY KEY,
    system_id            TEXT NOT NULL,
    recorded_at          TEXT NOT NULL,
    signature            TEXT NOT NULL,
    predicted_root_cause TEXT,
    confirmed_root_cause TEXT,
    diagnosis_correct    INTEGER,
    outcome              TEXT NOT NULL,
    actions              TEXT NOT NULL DEFAULT '[]',
    summary              TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_incident_memory_system ON incident_memory (system_id, recorded_at);
"""

ActionResult = Literal["success", "failed", "rejected"]


class PastAction(BaseModel):
    type: str
    target: str | None = None
    result: ActionResult


class MemoryRecord(BaseModel):
    incident_id: str
    system_id: str
    recorded_at: str
    signature: Signature
    predicted_root_cause: str | None = None
    confirmed_root_cause: str | None = Field(None, description="Known only after a verified recovery.")
    diagnosis_correct: bool | None = None
    outcome: str
    actions: list[PastAction] = Field(default_factory=list)
    summary: str = ""


class Match(BaseModel):
    record: MemoryRecord
    similarity: float
    matched: dict[str, list[str]]
    only_in_past: dict[str, list[str]]
    only_in_current: dict[str, list[str]]


class MemoryIndex(Protocol):
    def search(self, system_id: str, signature: Signature, k: int = 3, exclude: str | None = None) -> list[Match]: ...


def compare(current: Signature, past: Signature) -> tuple[float, dict[str, list[str]], dict[str, list[str]], dict[str, list[str]]]:
    """Weighted Jaccard over the features that either side has; matched / past-only / current-only per feature."""
    matched: dict[str, list[str]] = {}
    only_past: dict[str, list[str]] = {}
    only_current: dict[str, list[str]] = {}
    total_weight = score = 0.0
    for feature, weight in WEIGHTS.items():
        a, b = set(getattr(current, feature)), set(getattr(past, feature))
        matched[feature], only_past[feature], only_current[feature] = sorted(a & b), sorted(b - a), sorted(a - b)
        if a or b:
            total_weight += weight
            score += weight * len(a & b) / len(a | b)
    return (round(score / total_weight, 3) if total_weight else 0.0), matched, only_past, only_current


def _record(row: sqlite3.Row) -> MemoryRecord:
    data = {k: row[k] for k in row.keys()}
    data["signature"] = json.loads(data["signature"])
    data["actions"] = json.loads(data["actions"])
    data["diagnosis_correct"] = None if data["diagnosis_correct"] is None else bool(data["diagnosis_correct"])
    return MemoryRecord.model_validate(data)


class MemoryStore:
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

    def save(self, record: MemoryRecord) -> None:
        """Insert or replace the record of an incident (one per incident). Free text is redacted first."""
        record = record.model_copy(update={"summary": redact(record.summary)})
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO incident_memory (incident_id, system_id, recorded_at, signature, predicted_root_cause,"
                " confirmed_root_cause, diagnosis_correct, outcome, actions, summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.incident_id, record.system_id, record.recorded_at, record.signature.model_dump_json(),
                    record.predicted_root_cause, record.confirmed_root_cause,
                    None if record.diagnosis_correct is None else int(record.diagnosis_correct), record.outcome,
                    json.dumps([a.model_dump() for a in record.actions]), record.summary,
                ),
            )

    def get(self, incident_id: str) -> MemoryRecord | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM incident_memory WHERE incident_id = ?", (incident_id,)).fetchone()
        return _record(row) if row else None

    def list(self, system_id: str | None = None, limit: int = 100) -> list[MemoryRecord]:
        where, params = ("WHERE system_id = ?", (system_id, limit)) if system_id else ("", (limit,))
        with closing(self._connect()) as conn:
            rows = conn.execute(f"SELECT * FROM incident_memory {where} ORDER BY recorded_at DESC LIMIT ?", params).fetchall()
        return [_record(r) for r in rows]

    def search(self, system_id: str, signature: Signature, k: int = 3, exclude: str | None = None) -> list[Match]:
        """The ``k`` most similar earlier incidents of this system (at least ``MIN_SIMILARITY``), best first."""
        matches: list[Match] = []
        for record in self.list(system_id, SEARCH_WINDOW):
            if record.incident_id == exclude:
                continue
            score, matched, only_past, only_current = compare(signature, record.signature)
            if score >= MIN_SIMILARITY:
                matches.append(Match(record=record, similarity=score, matched=matched, only_in_past=only_past, only_in_current=only_current))
        newest_first = sorted(matches, key=lambda m: m.record.recorded_at, reverse=True)
        return sorted(newest_first, key=lambda m: -m.similarity)[:k]  # stable: equal scores keep the newest first


def annotate_options(options: list[dict[str, Any]], matches: list[Match], container_to_service: dict[str, str]) -> list[dict[str, Any]]:
    """Mark recovery options with what happened to the same action in similar incidents. Advice only: nothing is decided here."""
    for option in options:
        if option.get("type") == "no_action":
            continue
        warnings, notes = [], []
        for m in matches:
            for a in m.record.actions:
                if a.type == option.get("type") and a.target == option.get("target"):
                    label = f"{a.type} {a.target} {'worked' if a.result == 'success' else a.result} in {m.record.incident_id} (similarity {m.similarity:.2f})"
                    (notes if a.result == "success" else warnings).append(label)
        if warnings:
            option["history_warning"] = "; ".join(warnings)
        if notes:
            option["history_note"] = "; ".join(notes) + ": a hint, this action still goes through every safety check"
    return options
