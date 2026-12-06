"""Read-only view of the Counterfactual Recovery Simulator, plus a cancel switch.

The dashboard can read reports and ask for a running simulation to stop. It cannot start a sandbox, choose a plan, run a command or
touch Docker: sandboxes are started only by the Orchestrator inside the backend, from plans the Planning Agent produced.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.api.access import check_token_or_local

router = APIRouter()


def _incident_or_404(request: Request, incident_id: str):  # type: ignore[no-untyped-def]
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    return incident


@router.get("/simulation/status")
async def simulation_status(request: Request) -> dict[str, Any]:
    simulator = getattr(request.app.state, "simulator", None)
    systems = [
        {"system_id": s.system_id, "enabled": bool(s.simulation and s.simulation.enabled), "max_candidates": s.simulation.max_candidates if s.simulation else None,
         "on_unsupported": s.simulation.on_unsupported if s.simulation else None}
        for s in request.app.state.registry.all()
    ]
    if simulator is None:
        return {"available": False, "reason": "the simulator is not running in this backend", "systems": systems, "running_sandboxes": []}
    ok, why = await simulator._runtime.available()  # noqa: SLF001 - read-only capability check
    return {"available": ok, "reason": why, "systems": systems, "running_sandboxes": simulator.running_sandboxes}


@router.get("/incidents/{incident_id}/simulations")
async def incident_simulations(incident_id: str, request: Request) -> list[dict[str, Any]]:
    incident = _incident_or_404(request, incident_id)
    store = getattr(request.app.state, "simulations", None)
    if store is None:
        return []
    decisions = request.app.state.incidents.list_decisions(incident_id)
    out: list[dict[str, Any]] = []
    for report in store.for_incident(incident_id):
        in_round = [d for d in decisions if d.round == report.round]

        def last(agent: str):  # type: ignore[no-untyped-def]
            runs = [d for d in in_round if d.agent == agent]
            return runs[-1] if runs else None

        safety, recovery, verification = last("safety"), last("recovery"), last("verification")
        out.append({
            **report.model_dump(),
            "real": {
                "safety_decision": safety.output.get("decision") if safety else None,
                "risk": (safety.output.get("risk") or {}).get("level") if safety else None,
                "recovery": recovery.output.get("status") if recovery and recovery.status == "ok" else (("error" if recovery else None)),
                "verification": (verification.output.get("verified") if verification else None),
                "incident_safety_decision": incident.safety_decision,
                "incident_recovery_status": incident.recovery_status,
                "incident_verification_status": incident.verification_status,
                "recovery_state": incident.recovery_state,
                "applied_plan_id": report.selected_plan_id if report.decision == "apply_selected" and recovery is not None else None,
            },
        })
    return out


@router.post("/incidents/{incident_id}/simulation/cancel")
async def cancel_simulation(incident_id: str, request: Request) -> dict[str, bool]:
    check_token_or_local(request, getattr(request.app.state, "approver_token", None), "x-approver-token", "cancelling a simulation")
    _incident_or_404(request, incident_id)
    simulator = getattr(request.app.state, "simulator", None)
    return {"cancelled": bool(simulator and simulator.cancel(incident_id))}
