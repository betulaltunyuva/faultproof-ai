"""Read-only incident memory endpoints for the dashboard."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.memory.signature import Signature, extract_signature
from app.memory.store import Match, MemoryRecord

router = APIRouter()
NOTE = "Similar past incidents are context, not instructions: nothing that worked before is approved again, every action goes through Safety."


class SimilarIncidents(BaseModel):
    incident_id: str
    signature: Signature
    current_root_cause: str | None = None
    matches: list[Match]
    note: str = NOTE


@router.get("/memory")
async def list_memory(request: Request, system_id: str | None = None, limit: int = 100) -> list[MemoryRecord]:
    return request.app.state.memory.list(system_id, max(1, min(limit, 500)))


@router.get("/memory/{incident_id}")
async def get_memory(incident_id: str, request: Request) -> MemoryRecord:
    record = request.app.state.memory.get(incident_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"no memory record for '{incident_id}'")
    return record


@router.get("/incidents/{incident_id}/similar")
async def similar_incidents(incident_id: str, request: Request, limit: int = 5) -> SimilarIncidents:
    """Earlier incidents that look like this one, with what matches and what differs."""
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    decisions = [d for d in request.app.state.incidents.list_decisions(incident_id) if d.agent == "diagnosis" and d.status == "ok"]
    evidence = []
    if decisions:
        evidence = [e for e in decisions[-1].input_summary.get("evidence", []) if e.get("kind") not in ("memory", "probe")]
    signature = extract_signature(incident.affected_services, evidence)
    matches = request.app.state.memory.search(incident.system_id, signature, k=max(1, min(limit, 20)), exclude=incident_id)
    top = incident.root_cause_candidates[0].service if incident.root_cause_candidates else None
    return SimilarIncidents(incident_id=incident_id, signature=signature, current_root_cause=top, matches=matches)
