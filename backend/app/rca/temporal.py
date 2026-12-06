"""TemporalEvidenceAnalyzer: who showed an anomaly first, and what that does (and does not) tell us.

Time is evidence of ORDER, never proof of CAUSE: a service that failed first may be the cause, or may simply have been noticed first.
The analyzer therefore only reports onsets and relations; ``causal.py`` uses them as a supporting or contradicting hint next to the
dependency graph and the other evidence.

It copes with the telemetry problems a real system has:
* missing timestamps (the service has no onset: relation ``unknown``),
* invalid timestamps (ignored and reported),
* timestamps in the future (clock skew; ignored and reported),
* delayed telemetry / small clock differences (``tolerance_s``; coarse sources such as the monitor's first sighting get a wider tolerance),
* records from before this incident (stale; ignored and reported).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.schemas.analysis import Evidence
from app.schemas.incident import IncidentRecord

TOLERANCE_S = 5.0  # onsets closer than this are "simultaneous"
COARSE_FACTOR = 3.0  # the monitor only sees a failure at its next round: its times are coarser
FUTURE_SKEW_S = 30.0  # a timestamp further in the future than this is a clock problem, not an event
STALE_S = 120.0  # an own-origin record older than the incident (minus this) belongs to an earlier problem
PASSIVE_EVENTS = {"request_completed", "service_started", "chaos_cleared", "order_created"}

Relation = Literal["before", "after", "simultaneous", "unknown"]


@dataclass(frozen=True)
class Onset:
    service: str
    at: datetime
    source: Literal["log", "trace", "async", "monitor"]
    evidence_id: str | None
    exact: bool  # False: coarse (the monitor's first sighting)

    def as_dict(self) -> dict[str, object]:
        return {"service": self.service, "at": self.at.isoformat(timespec="milliseconds"), "source": self.source, "evidence_id": self.evidence_id, "exact": self.exact}


@dataclass
class TemporalFindings:
    onsets: dict[str, Onset] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)  # invalid / future / stale / missing timestamps
    tolerance_s: float = TOLERANCE_S

    def ordered(self) -> list[Onset]:
        return sorted(self.onsets.values(), key=lambda o: (o.at, o.service))

    def first(self) -> Onset | None:
        ordered = self.ordered()
        return ordered[0] if ordered else None

    def relation(self, a: str, b: str) -> Relation:
        """How the onset of ``a`` relates to the onset of ``b`` (``before``: a showed its anomaly first)."""
        x, y = self.onsets.get(a), self.onsets.get(b)
        if x is None or y is None:
            return "unknown"
        tolerance = self.tolerance_s * (1 if x.exact and y.exact else COARSE_FACTOR)
        gap = (y.at - x.at).total_seconds()
        if abs(gap) <= tolerance:
            return "simultaneous"
        return "before" if gap > 0 else "after"

    def gap_s(self, a: str, b: str) -> float | None:
        x, y = self.onsets.get(a), self.onsets.get(b)
        return None if x is None or y is None else round((y.at - x.at).total_seconds(), 1)

    def as_dict(self) -> dict[str, object]:
        return {"onsets": [o.as_dict() for o in self.ordered()], "notes": self.notes, "tolerance_s": self.tolerance_s}


def parse_timestamp(value: object, now: datetime) -> tuple[datetime | None, str | None]:
    """``(time, None)`` or ``(None, why it was not usable)``. Naive times are taken as UTC."""
    if value is None or value == "":
        return None, "missing"
    try:
        text = str(value).strip()
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None, "invalid"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed > now + timedelta(seconds=FUTURE_SKEW_S):
        return None, "in the future (clock skew?)"
    return parsed, None


def _event(e: Evidence) -> str:
    parts = e.summary.split()
    return parts[1].lower() if len(parts) > 1 else ""


def analyze_temporal(
    incident: IncidentRecord,
    evidence: list[Evidence],
    anomalous: set[str] | None = None,
    now: datetime | None = None,
    tolerance_s: float = TOLERANCE_S,
) -> TemporalFindings:
    """Onset (first anomaly) per service from the evidence that carries a time, with the monitor's first sighting as a coarse fallback."""
    now = now or datetime.now(timezone.utc)
    detected, _ = parse_timestamp(incident.detected_at, now + timedelta(days=1))
    floor = detected - timedelta(seconds=STALE_S) if detected else None
    scope = set(anomalous) if anomalous is not None else set(incident.affected_services)
    found = TemporalFindings(tolerance_s=tolerance_s)
    best: dict[str, Onset] = {}
    problems: dict[str, int] = {"invalid": 0, "future": 0, "stale": 0}

    def offer(service: str, at: datetime, source: str, evidence_id: str | None, exact: bool) -> None:
        old = best.get(service)
        if old is None or at < old.at:
            best[service] = Onset(service, at, source, evidence_id, exact)  # type: ignore[arg-type]

    for e in evidence:
        if e.service not in scope or e.observed_at is None:
            continue
        if e.kind == "log" and _event(e) in PASSIVE_EVENTS:
            continue  # ordinary traffic is not an anomaly
        if e.kind not in ("log", "trace", "metric"):
            continue
        at, why = parse_timestamp(e.observed_at, now)
        if at is None:
            problems["future" if why and why.startswith("in the future") else "invalid"] += 1
            found.notes.append(f"{e.id}: timestamp {why}; not used for ordering")
            continue
        if floor is not None and at < floor:
            problems["stale"] += 1
            continue  # an older problem, not this incident
        offer(e.service, at, e.kind if e.kind != "metric" else "async", e.id, True)

    for service, text in incident.service_first_seen.items():
        if service in scope and service not in best:
            at, why = parse_timestamp(text, now + timedelta(days=1))
            if at is not None:
                offer(service, at, "monitor", None, False)
    if problems["stale"]:
        found.notes.append(f"{problems['stale']} record(s) older than this incident were ignored for ordering")
    for service in sorted(scope):
        if service not in best:
            found.notes.append(f"no usable timestamp for '{service}': its order relative to others is unknown")
    found.onsets = best
    return found
