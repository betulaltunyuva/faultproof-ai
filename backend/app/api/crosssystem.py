"""Cross-System Intelligence (Feature 12), read-mostly: what experience of other systems was considered for an incident, what it changed and what really happened.

No endpoint executes anything. ``revalidate`` only re-checks provenance (it can only invalidate or restore derived records)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.api.access import check_origin
from app.crosssystem.engine import NOTE, CrossSystemEngine
from app.crosssystem.store import TransferStore

router = APIRouter()


def _engine(request: Request) -> CrossSystemEngine:
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is not None and getattr(orch, "_cross", None) is not None:
        return orch._cross
    eng = getattr(request.app.state, "cross", None)
    if eng is None:
        s = request.app.state
        eng = s.cross = CrossSystemEngine(TransferStore(s.incidents.db_path), s.registry, s.outcomes, s.incidents)
    return eng


@router.get("/cross-system/summary")
async def summary(request: Request) -> dict[str, Any]:
    return _engine(request).summary()


@router.get("/cross-system/records")
async def records(request: Request, include_invalid: bool = False, limit: int = 100) -> list[dict[str, Any]]:
    """The abstract, shareable view of stored experience (profile features and provenance only; never text, names or configuration)."""
    return [r.model_dump() for r in _engine(request).store.records(include_invalid=include_invalid, limit=max(1, min(limit, 500)))]


@router.post("/cross-system/revalidate")
async def revalidate(request: Request) -> dict[str, int]:
    # Changes stored state (record validity): like every other POST, refuse a request a foreign web page made the browser send.
    check_origin(request)
    return _engine(request).revalidate_all()


@router.get("/incidents/{incident_id}/cross-system")
async def incident_view(incident_id: str, request: Request) -> dict[str, Any]:
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    system = request.app.state.registry.get(incident.system_id)
    cfg = system.cross_system if system else None
    rows = _engine(request).store.feedback(incident_id)
    considered = any(r.get("verdicts") for r in rows)
    return {
        "incident_id": incident_id, "system_id": incident.system_id,
        "policy": cfg.model_dump(exclude={"weights"}) if cfg else None,
        "feedback": rows, "transferable_evidence": any(r.get("used") for r in rows),
        "message": None if considered else "No transferable evidence",
        "rule": NOTE,
    }
