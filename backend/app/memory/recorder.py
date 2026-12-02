"""Turns a finished analysis (incident + agent decisions) into one memory record, including failures and wrong diagnoses."""

from __future__ import annotations

from typing import Any

from app.memory.signature import extract_signature, redact
from app.memory.store import MemoryRecord, PastAction
from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig


def build_record(system: SystemConfig, incident: IncidentRecord, decisions: list[AgentDecision], outcome: str, now: str) -> MemoryRecord:
    to_service = {s.container: s.id for s in system.services if s.container}
    diagnoses = [d for d in decisions if d.agent == "diagnosis" and d.status == "ok"]
    evidence: list[dict[str, Any]] = []
    predicted: str | None = None
    if diagnoses:
        last = diagnoses[-1]
        evidence = [e for e in last.input_summary.get("evidence", []) if e.get("kind") not in ("memory", "probe")]
        first = diagnoses[0].output.get("candidates") or []  # the FIRST diagnosis: later rounds may correct it
        predicted = str(first[0]["service"]) if first else None

    actions: list[PastAction] = []
    for i, d in enumerate(decisions):
        if d.agent == "recovery":
            action = d.input_summary.get("action") or {}
            verified = next((x for x in decisions[i + 1 :] if x.agent == "verification" and x.round == d.round), None)
            ok = d.status == "ok" and verified is not None and bool(verified.output.get("verified"))
            actions.append(PastAction(type=str(action.get("type")), target=action.get("target"), result="success" if ok else "failed"))
        elif d.agent == "safety" and d.output.get("decision") == "rejected" and "gate" not in d.input_summary:
            action = d.input_summary.get("proposed_action") or {}
            if action.get("type") not in (None, "no_action"):
                actions.append(PastAction(type=str(action.get("type")), target=action.get("target"), result="rejected"))
        elif d.agent == "approval" and d.output.get("decision") in ("rejected", "expired"):
            action = d.input_summary.get("action") or {}
            actions.append(PastAction(type=str(action.get("type")), target=action.get("target"), result="rejected"))

    worked = next((a for a in actions if a.result == "success" and a.target in to_service), None)
    confirmed = to_service[worked.target] if worked and worked.target else None
    correct = None if confirmed is None or predicted is None else confirmed == predicted
    steps = ", ".join(f"{a.type} {a.target}: {a.result}" for a in actions) or "no action executed"
    summary = f"{outcome}; first diagnosis '{predicted}'; {steps}" + ("" if correct is not False else f"; the fix was on '{confirmed}': the first diagnosis was wrong")
    return MemoryRecord(
        incident_id=incident.incident_id,
        system_id=incident.system_id,
        recorded_at=now,
        signature=extract_signature(incident.affected_services, evidence),
        predicted_root_cause=predicted,
        confirmed_root_cause=confirmed,
        diagnosis_correct=correct,
        outcome=outcome,
        actions=actions,
        summary=redact(summary),
    )
