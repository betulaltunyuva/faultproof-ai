"""Where the time of an incident went, stage by stage, read only from what the agents recorded (nothing is estimated).

Every agent decision is stored when that agent FINISHES, so a stage lasts from the end of the previous recorded step to its own
decision. Two waits are taken apart from the decision they precede, because they are different work:

* **simulation**: the Counterfactual Recovery Simulator runs between Planning and the Safety decision; its own report has start and end.
* **approval**: waiting for a person (or the auto-approval rule) is its own "approval" decision.

``monitoring`` is the confirmation time: from the first failing check to the opened incident (the time a fault needs to show up in the
metric window before that first failing check is not known to the system and is not included; the Chaos Lab measures it as MTTD).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord

STAGES = ("monitoring", "diagnosis", "planning", "simulation", "safety", "approval", "recovery", "verification")


def _ts(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


def _iso(ts: float) -> str:
    from datetime import timezone

    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def incident_timeline(incident: IncidentRecord, decisions: list[AgentDecision], simulations: list[Any] | None = None) -> dict[str, Any]:
    """Segments in time order plus the total per stage. ``simulations``: the incident's SimulationReports (any round)."""
    segments: list[dict[str, Any]] = []

    def add(stage: str, round_: int, start: float, end: float) -> None:
        if end >= start:
            segments.append({"stage": stage, "round": round_, "started_at": _iso(start), "ended_at": _iso(end), "duration_s": round(end - start, 2)})

    detected = _ts(incident.detected_at)
    assert detected is not None
    first_bad = _ts(incident.first_bad_at)
    if first_bad is not None:
        add("monitoring", 1, first_bad, detected)

    sims: dict[int, list[tuple[float, float]]] = {}
    for rep in simulations or []:
        s, e = _ts(getattr(rep, "created_at", None)), _ts(getattr(rep, "finished_at", None))
        if s is not None and e is not None:
            sims.setdefault(int(getattr(rep, "round", 1)), []).append((s, e))

    cursor = detected
    for d in sorted(decisions, key=lambda d: (d.created_at, d.id or 0)):
        end = _ts(d.created_at)
        assert end is not None
        if d.agent == "orchestrator":  # the closing bookkeeping record, not a stage
            cursor = max(cursor, end)
            continue
        if d.agent == "safety":
            for s, e in sims.get(d.round, []):
                s, e = max(s, cursor), min(e, end)
                if e > s:
                    add("safety", d.round, cursor, s)
                    add("simulation", d.round, s, e)
                    cursor = e
        add(d.agent, d.round, cursor, end)
        cursor = max(cursor, end)

    totals: dict[str, float] = {}
    for seg in segments:
        totals[seg["stage"]] = round(totals.get(seg["stage"], 0.0) + seg["duration_s"], 2)
    ordered = {s: totals[s] for s in STAGES if s in totals} | {s: v for s, v in totals.items() if s not in STAGES}
    finished = any(d.agent == "orchestrator" for d in decisions)
    end = cursor if segments else detected
    return {
        "incident_id": incident.incident_id,
        "first_bad_at": incident.first_bad_at,
        "detected_at": incident.detected_at,
        "finished": finished,
        "ended_at": _iso(end),
        "detected_to_end_s": round(end - detected, 2),
        "first_bad_to_end_s": round(end - first_bad, 2) if first_bad is not None else None,
        "totals": ordered,
        "longest": max(ordered, key=ordered.get) if ordered else None,  # type: ignore[arg-type]
        "segments": segments,
    }
