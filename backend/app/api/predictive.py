"""Predictive Failure Detection endpoints (Feature 13). Everything here is read-only: nothing executes, restarts or changes a system.

``/systems/{id}/predictive`` is the live picture (read from Prometheus now, nothing stored); the warning endpoints read the stored history.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.predictive import PredictiveMonitor, PredictiveStore
from app.predictive.crosssystem import incident_view, shareable_precursors
from app.predictive.metrics import build_catalog, collect_series
from app.predictive.model import DISCLAIMER
from app.schemas.system import SystemConfig
from app.tools.prometheus import PrometheusClient, PrometheusError

router = APIRouter()


def _system(request: Request, system_id: str) -> SystemConfig:
    system = request.app.state.registry.get(system_id)
    if system is None:
        raise HTTPException(status_code=404, detail=f"unknown system '{system_id}'")
    return system


def _store(request: Request) -> PredictiveStore:
    store = getattr(request.app.state, "predictive_store", None)
    if store is None:
        store = request.app.state.predictive_store = PredictiveStore(request.app.state.incidents.db_path)
    return store


def _cfg_out(system: SystemConfig) -> dict[str, Any] | None:
    cfg = system.predictive
    return cfg.model_dump() if cfg and cfg.enabled else None


@router.get("/systems/{system_id}/predictive")
async def predictive_now(system_id: str, request: Request) -> dict[str, Any]:
    """Live risk per service from the metric history. ``configured: false`` when the system does not enable it; a service without enough data says so (UNKNOWN)."""
    system = _system(request, system_id)
    cfg = system.predictive
    if cfg is None or not cfg.enabled:
        return {"system_id": system_id, "configured": False}
    if system.prometheus_url is None:
        return {"system_id": system_id, "configured": True, "available": False, "reason": "no Prometheus configured", "config": _cfg_out(system), "disclaimer": DISCLAIMER}
    prom = PrometheusClient.for_system(request.app.state.http, system)
    store = _store(request)
    monitor = PredictiveMonitor(system, store, prom=prom)
    open_incident = request.app.state.incidents.get_open(system_id)
    a = await monitor.assess(open_services=set(open_incident.affected_services) if open_incident else set())
    return {"system_id": system_id, "configured": True, "available": a.unavailable is None, "reason": a.unavailable, "config": _cfg_out(system),
            "assessment": a.model_dump(mode="json"), "active_warnings": store.active(system_id), "disclaimer": DISCLAIMER}


@router.get("/systems/{system_id}/predictive/series")
async def predictive_series(system_id: str, request: Request, minutes: int = 15) -> dict[str, Any]:
    """The measured time series (Prometheus timestamps kept) the dashboard charts. Metrics the system does not export are listed as not measured."""
    system = _system(request, system_id)
    cfg = system.predictive
    if cfg is None or not cfg.enabled or system.prometheus_url is None:
        return {"system_id": system_id, "configured": bool(cfg and cfg.enabled), "series": []}
    minutes = max(2, min(minutes, 180))
    cfg = cfg.model_copy(update={"lookback_s": minutes * 60.0, "step_s": max(cfg.step_s, minutes * 60.0 / 240)})  # at most ~240 points
    catalog = build_catalog(system, cfg)
    prom = PrometheusClient.for_system(request.app.state.http, system)
    now = time.time()
    try:
        series, problems = await collect_series(prom, system, cfg, now, catalog)
    except PrometheusError as exc:
        return {"system_id": system_id, "configured": True, "available": False, "reason": str(exc), "series": []}
    meta = {c.name: c for c in catalog}
    return {"system_id": system_id, "configured": True, "available": True, "minutes": minutes, "step_s": cfg.step_s, "now": now, "problems": problems,
            "series": [{"service": s.service, "metric": s.metric, "label": meta[s.metric].label if s.metric in meta else s.metric, "unit": s.unit, "direction": s.direction,
                        "threshold": s.threshold, "note": s.note, "points": [[p.t, p.v] for p in s.points if p.t <= now]} for s in series]}


@router.get("/systems/{system_id}/predictive/warnings")
async def predictive_warnings(system_id: str, request: Request, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    _system(request, system_id)
    statuses = tuple(status.split(",")) if status else None
    return _store(request).list(system_id, statuses, limit=max(1, min(limit, 500)))


@router.get("/predictive/warnings/{warning_id}")
async def predictive_warning(warning_id: str, request: Request) -> dict[str, Any]:
    w = _store(request).get(warning_id)
    if w is None:
        raise HTTPException(status_code=404, detail=f"unknown warning '{warning_id}'")
    return {**w, "events": _store(request).events(warning_id), "disclaimer": DISCLAIMER}


@router.get("/predictive/summary")
async def predictive_summary(request: Request, system_id: str | None = None) -> dict[str, Any]:
    return _store(request).summary(system_id)


@router.get("/incidents/{incident_id}/predictive")
async def incident_predictive(incident_id: str, request: Request) -> dict[str, Any]:
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    return incident_view(_store(request), incident)


@router.get("/cross-system/precursors")
async def precursors(request: Request, system_id: str | None = None) -> list[dict[str, Any]]:
    """Abstract early-warning precursors that are shareable: only warnings that became real incidents with a verified recovery, from systems whose policy shares outcomes."""
    s = request.app.state
    systems = {x.system_id: x for x in s.registry.all()}
    return shareable_precursors(_store(request), systems, s.outcomes, s.incidents, system_id)
