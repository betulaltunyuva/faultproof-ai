"""Read-only view of the recovery strategy comparison: alternatives, why each was kept or eliminated, scores, simulation and the REAL outcome."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()


@router.get("/incidents/{incident_id}/strategies")
async def incident_strategies(incident_id: str, request: Request) -> list[dict[str, Any]]:
    if request.app.state.incidents.get(incident_id) is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    store = getattr(request.app.state, "strategies", None)
    return [s.model_dump() for s in store.for_incident(incident_id)] if store is not None else []
