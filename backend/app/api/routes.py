from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.adapters.system_registry import SystemRegistry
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


@router.get("/systems/{system_id}/status")
async def system_status(system_id: str, request: Request) -> SystemStatus:
    system = _system_or_404(request, system_id)
    return await probe_system(request.app.state.http, system)
