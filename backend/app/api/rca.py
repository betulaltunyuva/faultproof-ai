"""Root-cause reasoning of an incident: roles, time order, evidence quality, first and corrected diagnosis, recovery feedback."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()


@router.get("/incidents/{incident_id}/rca")
async def incident_rca(incident_id: str, request: Request) -> dict[str, Any]:
    """Nothing is invented: ``available`` is false until a diagnosis has produced the record (and for incidents older than this feature)."""
    repo = request.app.state.incidents
    incident = repo.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    system = request.app.state.registry.get(incident.system_id)
    graph = {s.id: list(s.dependencies) for s in system.services} if system else {}
    base = {"incident_id": incident_id, "system_id": incident.system_id, "affected_services": incident.affected_services, "dependencies": graph}
    if not incident.rca_state:
        return {**base, "available": False, "reason": "no diagnosis with causal reasoning is recorded for this incident"}
    decisions = [
        {"round": d.round, "at": d.created_at, "status": d.status, "source": d.output.get("source"), "reused": bool(d.output.get("reused_previous_result")), "top": (d.output.get("candidates") or [{}])[0].get("service")}
        for d in repo.list_decisions(incident_id) if d.agent == "diagnosis" and d.status == "ok"
    ]
    return {**base, "available": True, "rca": incident.rca_state, "diagnoses": decisions}
