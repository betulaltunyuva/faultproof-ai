"""Async (queue + worker) endpoints: the live picture of a system's job processing and what Diagnosis/Verification recorded for an incident."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.asyncwork import assess_async, collect_async
from app.schemas.system import SystemConfig

router = APIRouter()


def _system(request: Request, system_id: str) -> SystemConfig:
    system = request.app.state.registry.get(system_id)
    if system is None:
        raise HTTPException(status_code=404, detail=f"unknown system '{system_id}'")
    return system


@router.get("/systems/{system_id}/async")
async def system_async(system_id: str, request: Request) -> dict[str, Any]:
    """Live measurement. ``configured: false`` for systems without queue + worker; values that are not exported are null (never invented)."""
    system = _system(request, system_id)
    cfg = system.async_work
    if cfg is None or not cfg.enabled:
        return {"system_id": system_id, "configured": False}
    out: dict[str, Any] = {"system_id": system_id, "configured": True, "worker": cfg.worker, "queue": cfg.queue, "window": cfg.window,
                           "thresholds": cfg.thresholds.model_dump(), "queue_persistent": cfg.queue_persistent, "verify_configured": bool(cfg.verify and cfg.verify.enabled)}
    if system.prometheus_url is None:
        return {**out, "available": False, "reason": "no Prometheus configured"}
    try:
        signals = await collect_async(request.app.state.http, system)
    except Exception as exc:  # noqa: BLE001
        return {**out, "available": False, "reason": f"could not be measured ({type(exc).__name__})"}
    return {**out, "available": True, "assessment": assess_async(system, signals).model_dump(mode="json")}


@router.get("/incidents/{incident_id}/async")
async def incident_async(incident_id: str, request: Request) -> dict[str, Any]:
    """The queue/worker state the diagnosis of this incident rested on, and every asynchronous verification (synthetic jobs) made afterwards."""
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    verifications = [
        {"round": d.round, "at": d.created_at, "state": d.output.get("state"), "verified": d.output.get("verified"), "async_check": d.output.get("async_check")}
        for d in request.app.state.incidents.list_decisions(incident_id)
        if d.agent == "verification" and d.output.get("async_check")
    ]
    return {"incident_id": incident_id, "system_id": incident.system_id, "at_diagnosis": incident.async_state, "verifications": verifications}
