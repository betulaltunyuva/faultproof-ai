"""SLO endpoints: current objectives per service, breach timeline, recovery before/after."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.schemas.system import SystemConfig
from app.slo import SloStore, collect_window, evaluate_slo
from app.tools.prometheus import PrometheusClient, PrometheusError

router = APIRouter()


def _system(request: Request, system_id: str) -> SystemConfig:
    system = request.app.state.registry.get(system_id)
    if system is None:
        raise HTTPException(status_code=404, detail=f"unknown system '{system_id}'")
    return system


def _store(request: Request) -> SloStore:
    store = getattr(request.app.state, "slo_store", None)
    if store is None:
        store = request.app.state.slo_store = SloStore(request.app.state.incidents.db_path)
    return store


@router.get("/systems/{system_id}/slo")
async def system_slo(system_id: str, request: Request) -> dict[str, Any]:
    """The objectives of the system and where each service stands right now (read from Prometheus), plus open breaches and how long they last."""
    system = _system(request, system_id)
    if system.slo is None or not system.slo.enabled:
        return {"system_id": system_id, "configured": False}
    out: dict[str, Any] = {"system_id": system_id, "configured": True, "targets": system.slo.targets.model_dump(), "overrides": {k: v.model_dump(exclude_none=True) for k, v in system.slo.services.items()},
                           "evaluation_window": system.slo.evaluation_window, "budget_window": system.slo.budget_window, "detect": system.slo.detect, "verify": system.slo.verify, "stabilization_s": system.slo.stabilization_s}
    if system.prometheus_url is None:
        return {**out, "report": None, "error": "no prometheus_url"}
    try:
        prom = PrometheusClient.for_system(request.app.state.http, system)
        window = await collect_window(prom, system.slo.evaluation_window)
        budget = await collect_window(prom, system.slo.budget_window) if system.slo.budget_window != system.slo.evaluation_window else window
        report = evaluate_slo(system, window, budget, system.slo.evaluation_window)
    except PrometheusError as exc:
        return {**out, "report": None, "error": str(exc)}
    return {**out, "report": report.model_dump(mode="json"), "open_breaches": _store(request).open_breaches(system_id)}


@router.get("/systems/{system_id}/slo/history")
async def system_slo_history(system_id: str, request: Request, minutes: int = 30) -> dict[str, Any]:
    _system(request, system_id)
    store = _store(request)
    minutes = max(1, min(minutes, 1440))
    return {"system_id": system_id, "minutes": minutes, "samples": store.samples(system_id, minutes), "breaches": store.breaches(system_id, limit=50)}


@router.get("/incidents/{incident_id}/slo")
async def incident_slo(incident_id: str, request: Request) -> dict[str, Any]:
    """Recovery before/after: the breaches that overlap the incident, and what each verification measured."""
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    decisions = request.app.state.incidents.list_decisions(incident_id)
    verifications = [
        {"round": d.round, "at": d.created_at, "state": d.output.get("state"), "verified": d.output.get("verified"), "summary": d.output.get("summary"), "slo": d.output.get("slo"), "scope": d.input_summary.get("scope")}
        for d in decisions
        if d.agent == "verification" and (d.output.get("slo") or d.output.get("state"))
    ]
    breaches = [b for b in _store(request).breaches(incident.system_id, since=incident.detected_at, limit=50)]
    return {"incident_id": incident_id, "system_id": incident.system_id, "breaches": breaches, "verifications": verifications}
