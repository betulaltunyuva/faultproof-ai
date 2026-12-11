"""Learned anomaly detection status (read-only): the per-service models the Monitoring Agent trained and its latest verdicts."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()


def learned_detection_not_ready(app: Any, system_id: str, services: list[str]) -> str | None:
    """Why the learned anomaly detection cannot find a fault on ``services`` of a system right now (None: it can)."""
    system = app.state.registry.get(system_id)
    if system is None:
        return f"system '{system_id}' is not loaded"
    if system.monitoring is None or not system.monitoring.anomaly.enabled:
        return "the learned anomaly detection is off for this system (monitoring.anomaly.enabled)"
    agent = getattr(app.state, "monitors", {}).get(system_id)
    if agent is None or agent.anomaly is None:
        return "monitoring is not running (or the system has no Prometheus): the learned anomaly detection cannot judge"
    return agent.anomaly.not_ready_reason(services)


@router.get("/systems/{system_id}/anomaly")
async def anomaly_status(system_id: str, request: Request) -> dict[str, Any]:
    system = request.app.state.registry.get(system_id)
    if system is None:
        raise HTTPException(status_code=404, detail=f"unknown system '{system_id}'")
    if system.monitoring is None or not system.monitoring.anomaly.enabled:
        return {"system_id": system_id, "configured": False}
    agent = getattr(request.app.state, "monitors", {}).get(system_id)
    if agent is None or agent.anomaly is None:
        return {"system_id": system_id, "configured": True, "running": False, "reason": "monitoring is not running (or the system has no Prometheus)"}
    return {"system_id": system_id, "configured": True, "running": True, **agent.anomaly.status()}
