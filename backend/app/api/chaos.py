"""Chaos Lab API. Reading is open (like the rest of the dashboard API); starting and stopping is not.

Starting or stopping an experiment needs ``FAULTPROOF_CHAOS_LAB=1`` and then either a request from the local machine
or the shared secret in ``X-Lab-Token`` (``FAULTPROOF_LAB_TOKEN``). When a token is configured it is always required.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app.api.access import check_token_or_local
from app.chaos.lab import ChaosLab, LabBusy, LabError
from app.chaos.models import ExperimentDetail, ExperimentRecord, StartRequest
from app.chaos.store import export_csv, export_json

router = APIRouter(prefix="/chaos")


@dataclass
class LabAccess:
    enabled: bool = False
    token: str | None = None


def _lab(request: Request) -> ChaosLab:
    lab = getattr(request.app.state, "chaos", None)
    if lab is None:
        raise HTTPException(status_code=404, detail="the chaos lab is not available in this backend")
    return lab


def require_lab_access(request: Request) -> None:
    access: LabAccess = getattr(request.app.state, "lab_access", LabAccess())
    if not access.enabled:
        raise HTTPException(status_code=403, detail="the chaos lab is disabled (set FAULTPROOF_CHAOS_LAB=1 on the backend)")
    check_token_or_local(request, access.token, "x-lab-token", "the chaos lab")


@router.get("/status")
async def lab_status(request: Request) -> dict[str, object]:
    access: LabAccess = getattr(request.app.state, "lab_access", LabAccess())
    lab = getattr(request.app.state, "chaos", None)
    return {
        "available": lab is not None,
        "enabled": access.enabled,
        "token_required": bool(access.token),
        "active_experiment": lab.active_id if lab else None,
    }


@router.get("/scenarios")
async def list_scenarios(request: Request) -> list[dict[str, object]]:
    return _lab(request).scenarios()


@router.get("/experiments")
async def list_experiments(request: Request, limit: int = 30) -> list[ExperimentRecord]:
    return request.app.state.chaos_store.list(limit=max(1, min(limit, 200))) if hasattr(request.app.state, "chaos_store") else []


@router.post("/experiments", status_code=202, dependencies=[Depends(require_lab_access)])
async def start_experiment(body: StartRequest, request: Request) -> ExperimentRecord:
    try:
        return await _lab(request).start(body.scenario_id)
    except LabError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LabBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _detail_or_404(request: Request, experiment_id: str) -> ExperimentDetail:
    detail = _lab(request).detail(experiment_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"unknown experiment '{experiment_id}'")
    return detail


@router.get("/experiments/{experiment_id}")
async def get_experiment(experiment_id: str, request: Request) -> ExperimentDetail:
    return _detail_or_404(request, experiment_id)


@router.post("/experiments/{experiment_id}/stop", status_code=202, dependencies=[Depends(require_lab_access)])
async def stop_experiment(experiment_id: str, request: Request) -> dict[str, str]:
    _detail_or_404(request, experiment_id)
    if not _lab(request).stop(experiment_id):
        raise HTTPException(status_code=409, detail="this experiment is not running")
    return {"status": "stopping"}


@router.get("/experiments/{experiment_id}/export")
async def export_experiment(experiment_id: str, request: Request, format: str = "json") -> PlainTextResponse:
    detail = _detail_or_404(request, experiment_id)
    record = ExperimentRecord.model_validate(detail.model_dump(exclude={"stages", "events"}))
    if format == "csv":
        return PlainTextResponse(export_csv(record, detail.events), media_type="text/csv")
    if format == "json":
        return PlainTextResponse(export_json(record, detail.events), media_type="application/json")
    raise HTTPException(status_code=422, detail="format must be 'json' or 'csv'")
