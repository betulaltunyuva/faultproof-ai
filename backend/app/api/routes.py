from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request

from app.agents.state_reconcile import apply_reconciliation
from app.adapters.system_registry import SystemRegistry
from app.api.approvals import router as approvals_router
from app.api.chaos import router as chaos_router
from app.api.events import router as events_router
from app.api.experiments import router as experiments_router
from app.api.llm import router as llm_router
from app.api.memory import router as memory_router
from app.api.orchestration import router as orchestration_router
from app.api.security import router as security_router
from app.api.simulation import router as simulation_router
from app.api.asyncwork import router as async_router
from app.api.rca import router as rca_router
from app.api.predictive import router as predictive_router
from app.api.slo import router as slo_router
from app.api.adaptive import router as adaptive_router
from app.api.anomaly import router as anomaly_router
from app.api.crosssystem import router as crosssystem_router
from app.api.reliability import router as reliability_router
from app.api.strategy import router as strategy_router
from app.api.traces import router as traces_router
from app.api.history import MetricsHistory, fetch_history
from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig, SystemStatus
from app.tools.health import probe_system
from app.tools.prometheus import PrometheusError

router = APIRouter(prefix="/api")
router.include_router(events_router)
router.include_router(experiments_router)
router.include_router(chaos_router)
router.include_router(approvals_router)
router.include_router(traces_router)
router.include_router(memory_router)
router.include_router(llm_router)
router.include_router(simulation_router)
router.include_router(security_router)
router.include_router(strategy_router)
router.include_router(adaptive_router)
router.include_router(anomaly_router)
router.include_router(crosssystem_router)
router.include_router(reliability_router)
router.include_router(orchestration_router)
router.include_router(slo_router)
router.include_router(async_router)
router.include_router(rca_router)
router.include_router(predictive_router)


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
    repo = request.app.state.incidents
    # incidents with tracked faults are shown with their reconciled overall state (older records included)
    return [apply_reconciliation(i, repo.list_decisions(i.incident_id)) if i.faults else i for i in repo.list(system_id=system_id, status=status, limit=max(1, min(limit, 500)))]


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: str, request: Request) -> IncidentRecord:
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    return apply_reconciliation(incident, request.app.state.incidents.list_decisions(incident_id)) if incident.faults else incident


@router.get("/incidents/{incident_id}/decisions")
async def get_incident_decisions(incident_id: str, request: Request) -> list[AgentDecision]:
    """Every agent run on this incident (input summary, output, status, time), oldest first."""
    if request.app.state.incidents.get(incident_id) is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    return request.app.state.incidents.list_decisions(incident_id)


@router.get("/incidents/{incident_id}/timeline")
async def get_incident_timeline(incident_id: str, request: Request) -> dict:
    """Where the incident's time went, stage by stage (monitoring confirmation, diagnosis, planning, simulation, safety, approval, recovery, verification)."""
    from app.database.simulations import SimulationStore
    from app.timeline import incident_timeline

    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    store = getattr(request.app.state, "simulations", None) or SimulationStore(request.app.state.incidents.db_path)
    return incident_timeline(incident, request.app.state.incidents.list_decisions(incident_id), store.for_incident(incident_id))


@router.get("/systems/{system_id}/status")
async def system_status(system_id: str, request: Request) -> SystemStatus:
    system = _system_or_404(request, system_id)
    return await probe_system(request.app.state.http, system)


@router.get("/systems/{system_id}/metrics/history")
async def system_metrics_history(
    system_id: str, request: Request, minutes: int = 15, step_s: int = 10
) -> MetricsHistory:
    """Per-service error rate and p95 latency over the last ``minutes`` (read from Prometheus)."""
    system = _system_or_404(request, system_id)
    if system.prometheus_url is None:
        raise HTTPException(status_code=404, detail=f"system '{system_id}' has no prometheus_url")
    minutes = max(1, min(minutes, 180))
    step_s = max(5, min(step_s, 300))
    try:
        return await fetch_history(request.app.state.http, system, minutes, step_s)
    except PrometheusError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
