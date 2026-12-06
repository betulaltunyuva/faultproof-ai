"""Crash-proof orchestration: what every run is doing, what happened after a restart, and the one human decision (reconciliation)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.approvals import require_approver
from app.durability import ActionRecord, DurabilityStore, RunRecord, display_state

router = APIRouter(prefix="/orchestration")

DASHBOARD_STATES = ("running", "interrupted", "resuming", "awaiting_approval", "reconciliation_required", "recovered", "failed", "needs_attention", "completed")


def _store(request: Request) -> DurabilityStore:
    return request.app.state.durability


def _view(store: DurabilityStore, run: RunRecord) -> dict[str, Any]:
    state = display_state(run, store.lease_live(run))
    return {**run.model_dump(), "state": state, "lease_live": store.lease_live(run)}


@router.get("/runs")
async def list_runs(request: Request, limit: int = 100) -> list[dict[str, Any]]:
    store = _store(request)
    return [_view(store, r) for r in store.list_runs(max(1, min(limit, 500)))]


@router.get("/summary")
async def summary(request: Request) -> dict[str, Any]:
    store = _store(request)
    counts = {s: 0 for s in DASHBOARD_STATES}
    for run in store.list_runs(500):
        state = display_state(run, store.lease_live(run))
        counts[state] = counts.get(state, 0) + 1
    return {"counts": counts, "locks": store.locks(), "unresolved_actions": [a.model_dump() for a in store.unresolved_actions()]}


@router.get("/incidents/{incident_id}")
async def incident_run(incident_id: str, request: Request) -> dict[str, Any]:
    """The latest run of one incident: its state, the stages it went through, its checkpoints, and every recovery action with its id and result."""
    store = _store(request)
    run = store.latest_run(incident_id)
    actions = [a.model_dump() for a in store.list_actions(incident_id)]
    if run is None:
        return {"incident_id": incident_id, "run": None, "actions": actions, "checkpoints": []}
    return {"incident_id": incident_id, "run": _view(store, run), "actions": actions, "checkpoints": store.checkpoints(run.run_id, 30)}


class Reconcile(BaseModel):
    resolution: Literal["action_applied", "action_not_applied"]
    decided_by: str = Field("operator", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9 _.@-]+$")
    note: str | None = Field(None, max_length=300)


@router.post("/runs/{run_id}/reconcile", dependencies=[Depends(require_approver)])
async def reconcile(run_id: str, body: Reconcile, request: Request) -> dict[str, Any]:
    """A person states what really happened to the action whose outcome was unknown. The run is then resumed (nothing is executed by this call)."""
    store = _store(request)
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"unknown run '{run_id}'")
    if run.status != "reconciliation_required" or run.finished_at is not None:
        raise HTTPException(status_code=409, detail=f"run {run_id} is '{run.status}', not waiting for reconciliation")
    resolved: list[ActionRecord] = store.unresolved_actions(run.incident_id)
    new_status = "executed" if body.resolution == "action_applied" else "not_applied"
    for action in resolved:
        store.finish_action(action.action_id, new_status, f"reconciled by {body.decided_by}: {body.note or body.resolution}")
        if new_status == "not_applied" and action.target and getattr(request.app.state, "approvals", None) is not None:
            request.app.state.approvals.unclaim_execution(action.incident_id, action.round, f"{action.action_type}:{action.target}")
    store.release_hold(run_id)
    return {"run_id": run_id, "resolved_actions": [a.action_id for a in resolved], "new_action_status": new_status, "state": "interrupted (will be resumed)"}
