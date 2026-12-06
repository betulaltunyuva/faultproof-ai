"""Orchestrator stage ``simulation``: between planning and the real Safety review.

    planning / multi_planning --> simulation --(a simulated plan recovered the sandbox)-----> safety / multi_execute (selected plan)
                                              |-(nothing could be simulated, system allows it)--> safety / multi_execute (original plan, reported as NOT simulated)
                                              '-(simulated and nothing was good enough / blocked)-> END (needs_attention, no automatic action)

* Candidate plans come from what Planning already produced (alternatives); nothing is invented here.
* The Safety Agent reviews every candidate twice and separately (may it be simulated? could it be applied for real?) before anything runs.
* The simulation never replaces the real Safety review, the risk assessment, the human approval or the one-shot ledger: those run again,
  step by step, on the selected plan, right before the real action.
* With the simulator absent or the system's ``simulation.enabled`` false this stage is a no-op and the pipeline is exactly the earlier one.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from app.agents.safety_agent import SafetyAgent
from app.schemas.analysis import PlanStep
from app.schemas.incident import FaultState
from app.simulation.candidates import multi_fault_candidates, single_fault_candidates
from app.security.integrity import verify_simulation_report
from app.simulation.models import SafetyReview, SimulationReport

log = logging.getLogger("faultproof.orchestrator")


class SimulationMixin:
    # provided by Orchestrator: _repo, _simulator, _simulations, _executor, _busy_targets, _system, _record

    async def _simulation_node(self, state: dict[str, Any]) -> dict[str, Any]:
        from app.agents.orchestrator import _now  # local import: orchestrator imports this module

        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)  # type: ignore[attr-defined]
        config = system.simulation if system else None
        simulator = getattr(self, "_simulator", None)
        if simulator is None or config is None or not config.enabled or incident is None:
            return {"simulation_ok": True}
        multi = bool(state.get("multi"))
        round_ = state.get("round", 1)
        if multi:
            steps = [PlanStep.model_validate(s) for s in state.get("steps", [])]
            faults = list(incident.faults)
            candidates = multi_fault_candidates(steps, config.max_candidates)
        else:
            top = incident.root_cause_candidates[0].service if incident.root_cause_candidates else ""
            faults = [FaultState(fault_id="F1", root_cause=top, affected_services=list(incident.affected_services), evidence_ids=incident.root_cause_candidates[0].evidence_ids if incident.root_cause_candidates else [])]
            candidates = single_fault_candidates(state.get("options", []), "F1", config.max_candidates)
        if not candidates:
            return {"simulation_ok": True}

        report = SimulationReport(
            simulation_id=f"SIM-{incident_id[4:]}-R{round_}-{uuid.uuid4().hex[:4]}", incident_id=incident_id, system_id=system.system_id,  # type: ignore[union-attr]
            round=round_, multi=multi, created_at=_now(), original_plan_id=candidates[0].plan_id,
        )
        safety = SafetyAgent(system, self._executor)  # type: ignore[arg-type, attr-defined, union-attr]
        reviews: dict[str, tuple[SafetyReview, SafetyReview]] = {}
        for plan in candidates:
            sim_v, real_v = safety.review_plan(plan.steps, frozenset(self._busy_targets))  # type: ignore[attr-defined]
            reviews[plan.plan_id] = (
                SafetyReview(approved=sim_v.approved, reasons=sim_v.reasons, checks=[c.as_dict() for c in sim_v.checks]),
                SafetyReview(approved=real_v.approved, reasons=real_v.reasons, checks=[c.as_dict() for c in real_v.checks]),
            )
        self._simulations.save(report)  # type: ignore[attr-defined]

        async def on_update(r: SimulationReport) -> None:
            self._simulations.save(r)  # type: ignore[attr-defined]

        try:
            await simulator.run(system, incident, candidates, faults, reviews, report, on_update)
        except asyncio.CancelledError:
            self._simulations.save(report)  # type: ignore[attr-defined]
            raise
        problems = verify_simulation_report(report)  # a result that says "apply plan X" must be backed by its own measurements
        if problems:
            self._security.record(  # type: ignore[attr-defined]
                attack_type="forged_simulation_result", untrusted_source="simulator report", agent="orchestrator", control="simulation_report_check", decision="downgraded", incident_id=incident_id,
                blocked_action=f"apply plan {report.selected_plan_id}", outcome="; ".join(problems)[:250],
            )
            report.decision, report.selected_plan_id = "stop_automatic", None
            report.rationale = "the simulation result was inconsistent with its own measurements and was not trusted: " + "; ".join(problems)
        self._simulations.save(report)  # type: ignore[attr-defined]
        try:  # the measurements change the ranking of the strategies (kept apart from what later happens on the real system)
            self.fold_simulation(state, incident, system, report, "plan" if multi else "incident")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - the comparison is advice; a bug in it must not change the simulation's own decision
            log.exception("%s: strategy comparison after the simulation failed", incident_id)
        self._simulations.save(report)  # type: ignore[attr-defined]
        decision, selected = report.decision, report.selected_plan_id
        log.info("%s: simulation %s -> %s (%s)", incident_id, report.simulation_id, decision, selected)

        if decision == "apply_selected" and selected:
            chosen = next(c for c in candidates if c.plan_id == selected)
            if multi:
                faults_by_id = {f.fault_id: f for f in incident.faults}
                new_steps = [PlanStep.model_validate(s) for s in chosen.steps]
                for step in new_steps:
                    for fid in step.fault_ids:
                        if fid in faults_by_id:
                            f = faults_by_id[fid]
                            f.action, f.rationale = step.action, step.rationale
                            f.notes.append(f"simulation {report.simulation_id}: plan {selected} ({chosen.label}) recovered the sandbox")
                self._repo.set_faults(incident_id, sorted(faults_by_id.values(), key=lambda f: int(f.fault_id[1:])), _now())  # type: ignore[attr-defined]
                self._repo.set_proposed_action(incident_id, new_steps[0].action, _now())  # type: ignore[attr-defined]
                return {"simulation_ok": True, "simulation_id": report.simulation_id, "steps": [s.model_dump() for s in new_steps]}
            first = PlanStep.model_validate(chosen.steps[0])
            self._repo.set_proposed_action(incident_id, first.action, _now())  # type: ignore[attr-defined]
            return {"simulation_ok": True, "simulation_id": report.simulation_id}

        if decision == "proceed_unsimulated":
            return {"simulation_ok": True, "simulation_id": report.simulation_id}

        # stop_automatic: simulated and not good enough (or blocked / cancelled): nothing is executed
        if multi:
            faults_by_id = {f.fault_id: f for f in incident.faults}
            for f in faults_by_id.values():
                if f.status != "recovered":
                    f.status = "needs_attention"  # type: ignore[assignment]
                    f.notes.append(f"simulation {report.simulation_id}: {report.rationale[:200]}")
            self._repo.set_faults(incident_id, sorted(faults_by_id.values(), key=lambda f: int(f.fault_id[1:])), _now(), "NEEDS_ATTENTION")  # type: ignore[attr-defined]
        return {"simulation_ok": False, "simulation_id": report.simulation_id, "outcome": "needs_attention"}
