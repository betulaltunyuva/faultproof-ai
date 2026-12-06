"""Read-only view of adaptive recovery: the explainable decision record of an incident and the verified outcomes the engine may learn from."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.agents.adaptive import explain_incident

router = APIRouter()


@router.get("/incidents/{incident_id}/adaptive-recovery")
async def adaptive_recovery(incident_id: str, request: Request) -> dict[str, Any]:
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    strategies, outcomes = getattr(request.app.state, "strategies", None), getattr(request.app.state, "outcomes", None)
    sets = strategies.for_incident(incident_id) if strategies is not None else []
    stored = outcomes.for_incident(incident_id) if outcomes is not None else []
    record = explain_incident(incident, sets, stored, request.app.state.incidents.list_decisions(incident_id))
    system = request.app.state.registry.get(incident.system_id)
    record["learning"] = {
        "enabled": bool(system and system.strategy.adaptive.enabled),
        "system_outcomes": outcomes.stats(incident.system_id) if outcomes is not None else {},
        "rule": "only verified (trusted) outcomes feed back; a past success never bypasses Safety, human approval or the executor",
    }
    return record


@router.get("/adaptive-recovery/outcomes")
async def recovery_outcomes(request: Request, system_id: str | None = None) -> dict[str, Any]:
    outcomes = getattr(request.app.state, "outcomes", None)
    if outcomes is None:
        return {"stats": {}, "trusted": []}
    return {
        "stats": outcomes.stats(system_id),
        "trusted": [
            {"outcome_id": o.outcome_id, "incident_id": o.incident_id, "actions": o.actions, "result": o.result, "cause_services": o.cause_services,
             "failure": o.failure.category if o.failure else None, "slo": o.slo.get("status"), "reason": o.reason}
            for o in (outcomes.trusted_for_system(system_id) if system_id else [])
        ],
    }
