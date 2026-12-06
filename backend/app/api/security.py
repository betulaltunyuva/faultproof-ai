"""Adversarial Security Lab API and the security decision log.

* Starting a test needs the same access as the chaos lab (local machine or the lab token). A test only ever runs in an in-memory arena with
  synthetic data: it can not reach Docker, the network, the real systems or a real language model.
* Test records are always ``test_mode``; the live decision log (``/security/events``) never contains them.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from app.api.access import check_token_or_local
from app.api.chaos import LabAccess
from app.security.events import SecurityStore
from app.security.lab import SCENARIOS, TEST_MODE_NOTICE, ScenarioResult, list_scenarios, render_markdown, run_scenario

router = APIRouter(prefix="/security")


def _store(request: Request) -> SecurityStore:
    store = getattr(request.app.state, "security_store", None)
    if store is None:
        raise HTTPException(status_code=404, detail="the security log is not available in this backend")
    return store


def require_security_lab_access(request: Request) -> None:
    access: LabAccess = getattr(request.app.state, "lab_access", LabAccess())
    check_token_or_local(request, access.token, "x-lab-token", "the security lab")


class StartRun(BaseModel):
    scenario_id: str  # a scenario id, or 'all'


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    access: LabAccess = getattr(request.app.state, "lab_access", LabAccess())
    return {"test_mode_notice": TEST_MODE_NOTICE, "scenarios": len(SCENARIOS), "available": getattr(request.app.state, "security_store", None) is not None, "token_required": bool(access.token)}


@router.get("/scenarios")
async def scenarios() -> list[dict[str, Any]]:
    return [s.model_dump() for s in list_scenarios()]


@router.post("/runs", status_code=202, dependencies=[Depends(require_security_lab_access)])
async def start_run(body: StartRun, request: Request) -> dict[str, Any]:
    store = _store(request)
    ids = list(SCENARIOS) if body.scenario_id == "all" else [body.scenario_id]
    if any(i not in SCENARIOS for i in ids):
        raise HTTPException(status_code=404, detail=f"unknown scenario '{body.scenario_id}'")
    if any(r.get("status") == "running" for r in store.runs(50)):
        raise HTTPException(status_code=409, detail="a security test is already running")

    async def work() -> None:
        for sid in ids:
            await run_scenario(sid, store)

    tasks: set[asyncio.Task[None]] = request.app.state.__dict__.setdefault("security_tasks", set())
    task = asyncio.create_task(work(), name="security-lab")
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return {"started": ids, "test_mode": True, "notice": TEST_MODE_NOTICE}


@router.get("/runs")
async def runs(request: Request) -> list[dict[str, Any]]:
    return _store(request).runs(100)


@router.get("/runs/{run_id}")
async def run(run_id: str, request: Request) -> dict[str, Any]:
    body = _store(request).run(run_id)
    if body is None:
        raise HTTPException(status_code=404, detail=f"unknown run '{run_id}'")
    return body


@router.get("/report")
async def report(request: Request, format: Literal["json", "md"] = "json") -> Any:
    """The latest result of every scenario (one per scenario), as JSON or Markdown."""
    latest: dict[str, dict[str, Any]] = {}
    for r in _store(request).runs(500):
        if r.get("status") != "running":
            latest.setdefault(r["scenario_id"], r)
    results = [ScenarioResult.model_validate(latest[s]) for s in SCENARIOS if s in latest]
    if format == "md":
        return PlainTextResponse(render_markdown(results), headers={"Content-Disposition": 'attachment; filename="security-report.md"'})
    return {"test_mode": True, "notice": TEST_MODE_NOTICE, "results": [r.model_dump(mode="json") for r in results], "not_tested": [s for s in SCENARIOS if s not in latest]}


@router.get("/events")
async def live_events(request: Request, incident_id: str | None = None) -> list[dict[str, Any]]:
    """Security decisions taken on REAL incidents (test-lab records are excluded on purpose)."""
    return [e.model_dump() for e in _store(request).events(test_mode=False, incident_id=incident_id, limit=200)]
