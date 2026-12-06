"""Read-only view of the platform's own health: components, watchdog, circuit breakers, admission control and recent recovery events. Never shows keys."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.reliability.health import HealthMonitor
from app.reliability.runtime import DEPS

router = APIRouter(prefix="/reliability")


def _monitor(request: Request) -> HealthMonitor:
    mon = getattr(request.app.state, "health_monitor", None)
    if mon is None:
        mon = request.app.state.health_monitor = HealthMonitor(request.app.state)
    return mon


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    return await _monitor(request).snapshot()


@router.get("/watchdog")
async def watchdog(request: Request) -> dict[str, Any]:
    rel = getattr(request.app.state, "reliability", None)
    wd = getattr(request.app.state, "watchdog", None)
    if rel is None:
        return {"available": False}
    return {
        "available": wd is not None, "stage_timeout_s": rel.config.stage_timeout_s, "max_stuck_cancels": rel.config.max_stuck_cancels,
        "open_flags": rel.store.flags(open_only=True), "recent_flags": rel.store.flags(limit=20),
        "false_alarms_avoided": wd.false_alarms_avoided if wd else None,
        "rule": "a stage is stuck only when nothing inside it showed life for longer than its limit; long but active stages are left alone; waiting for a person is not watched",
    }


@router.get("/events")
async def events(request: Request, limit: int = 50) -> list[dict[str, Any]]:
    rel = getattr(request.app.state, "reliability", None)
    return rel.store.events(max(1, min(limit, 200))) if rel else []


@router.get("/breakers")
async def breakers() -> dict[str, Any]:
    return DEPS.snapshot()
