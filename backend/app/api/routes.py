from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from app.adapters.system_registry import SystemRegistry
from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig, SystemStatus
from app.tools.health import probe_system

router = APIRouter(prefix="/api")


def _registry(request: Request) -> SystemRegistry:
    return request.app.state.registry


def _system_or_404(request: Request, system_id: str) -> SystemConfig:
    system = _registry(request).get(system_id)
    if system is None:
        raise HTTPException(status_code=404, detail=f"unknown system '{system_id}'")
    return system


@router.get("/health")
async def api_health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/systems")
async def list_systems(request: Request) -> list[SystemConfig]:
    return _registry(request).all()


@router.get("/systems/{system_id}")
async def get_system(system_id: str, request: Request) -> SystemConfig:
    return _system_or_404(request, system_id)


@router.get("/incidents")
async def list_incidents(
    request: Request, system_id: str | None = None, status: Literal["open", "resolved"] | None = None, limit: int = 100
) -> list[IncidentRecord]:
    return request.app.state.incidents.list(system_id=system_id, status=status, limit=max(1, min(limit, 500)))


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: str, request: Request) -> IncidentRecord:
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    return incident


@router.get("/incidents/{incident_id}/decisions")
async def get_incident_decisions(incident_id: str, request: Request) -> list[AgentDecision]:
    """Every agent run on this incident (input summary, output, status, time), oldest first."""
    if request.app.state.incidents.get(incident_id) is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    return request.app.state.incidents.list_decisions(incident_id)


@router.get("/systems/{system_id}/status")
async def system_status(system_id: str, request: Request) -> SystemStatus:
    system = _system_or_404(request, system_id)
    return await probe_system(request.app.state.http, system)
