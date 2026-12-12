"""LangGraph nodes for incidents with several independent faults. Mixed into the Orchestrator; the single-fault nodes are untouched.

    diagnosis --(2+ independent causes, or a multi-fault history)--> multi_planning --> multi_execute --> multi_verify
                                                                                                           |-- fully recovered / needs attention / inconclusive --> END
                                                                                                           '-- partial / failed --> retry_gate (bounded) --> diagnosis

* ``multi_planning``: one plan per fault, merged into ordered, traceable steps (``recovery_plan.py``).
* ``multi_execute``: strictly one step at a time. Every step is checked by the Safety Agent on its own (its own risk, its own
  human approval if risky), goes through the one-shot ledger, and is executed only by the recovery executor. A step whose
  prerequisite did not recover is not run. After a step, ITS fault is verified (its services, not just the end-to-end check).
* ``multi_verify``: the end-to-end check, then an honest overall state: FULLY_RECOVERED only if every fault was verified AND the
  real transaction works; otherwise PARTIALLY_RECOVERED / FAILED / NEEDS_ATTENTION / INCONCLUSIVE.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.agents.state_reconcile import reconcile_state
from app.agents.base import AgentRunError
from app.agents.planning_agent import PlanningAgent
from app.agents.recovery_agent import RecoveryAgent
from app.agents.safety_agent import SafetyAgent
from app.agents.verification_agent import VerificationAgent, verify_fault
from app.schemas.analysis import Evidence, PlanStep
from app.schemas.incident import FaultState, RecoveryState, RootCauseCandidate

log = logging.getLogger("faultproof.orchestrator")

STATE_TO_OUTCOME = {
    "FULLY_RECOVERED": "recovered",
    "PARTIALLY_RECOVERED": "partially_recovered",
    "SLO_DEGRADED": "slo_degraded",
    "FAILED": "recovery_failed",
    "NEEDS_ATTENTION": "needs_attention",
    "INCONCLUSIVE": "inconclusive",
}


def aggregate_recovery(faults: list[FaultState], end_to_end_ok: bool | None, end_to_end_state: str | None = None) -> RecoveryState:
    """The overall state, from the faults and the real end-to-end check. Never optimistic."""
    if not faults:
        return "INCONCLUSIVE"
    recovered = [f for f in faults if f.status == "recovered"]
    if len(recovered) == len(faults):
        if end_to_end_ok:
            return "FULLY_RECOVERED"
        return "SLO_DEGRADED" if end_to_end_state == "SLO_DEGRADED" else "PARTIALLY_RECOVERED"  # all faults repaired, yet the system is still not healthy / still misses its objectives
    if recovered:
        return "PARTIALLY_RECOVERED"
    if any(f.status == "failed" for f in faults):
        return "FAILED"
    if all(f.status == "inconclusive" for f in faults):
        return "INCONCLUSIVE"
    return "NEEDS_ATTENTION"


def attempt_limit(max_recovery_attempts: int, fault_count: int) -> int:
    """Recovery actions allowed per incident: the policy's limit plus one more for each additional fault."""
    return max_recovery_attempts + max(0, fault_count - 1)


class MultiFaultMixin:
    # provided by Orchestrator: _repo, _http, _llm, _executor, _approvals, _approval_poll_s, _memory, _system, _record, _busy_targets
    _busy_targets: set[str]

    def _save(self, incident_id: str, faults: dict[str, FaultState], now: str, recovery_state: str | None = None) -> None:
        self._repo.set_faults(incident_id, sorted(faults.values(), key=lambda f: int(f.fault_id[1:])), now, recovery_state)  # type: ignore[attr-defined]

    # --- planning -------------------------------------------------------------------------------

    async def _multi_planning_node(self, state: dict[str, Any]) -> dict[str, Any]:
        from app.agents.orchestrator import _now  # local import: orchestrator imports this module

        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)  # type: ignore[attr-defined]
        faults = {f.fault_id: f for f in incident.faults}  # type: ignore[union-attr]
        limit_per_fault = system.safety.max_recovery_attempts  # type: ignore[union-attr]
        open_ids: list[str] = []
        for f in faults.values():
            if f.status == "recovered":
                continue
            if f.status == "inconclusive":
                f.notes.append("no evidence of its own: no automatic action")
            elif f.attempts >= limit_per_fault:
                f.status = "needs_attention"
                f.notes.append(f"{f.attempts} recovery attempt(s) did not fix it: a person should look")
            elif len(open_ids) >= system.analysis.max_faults:  # type: ignore[union-attr]
                f.status = "needs_attention"
                f.notes.append(f"more than {system.analysis.max_faults} faults at once: this one is left for a person")  # type: ignore[union-attr]
            else:
                open_ids.append(f.fault_id)
        evidence = [Evidence.model_validate(e) for e in state.get("evidence", [])]
        agent = PlanningAgent(system, self._llm, self._memory, self._security)  # type: ignore[arg-type, attr-defined]
        plan, answers = await agent.run_faults(incident, evidence, [faults[i] for i in open_ids])  # type: ignore[arg-type]
        summary = {"multi_fault": True, "faults": [{"fault_id": f.fault_id, "root_cause": f.root_cause, "affected": f.affected_services, "evidence": f.evidence_ids} for f in faults.values()]}

        if answers and all(isinstance(a, str) for a in answers.values()):
            # the model could not plan anything (unavailable...): no model, no plan, no automatic action
            self._record(state, "planning", state.get("planning_attempts", 0) + 1, "error", summary, {"error": "; ".join(sorted(set(answers.values())))[:300]})  # type: ignore[attr-defined]
            return {"planning_attempts": state.get("planning_attempts", 0) + 1, "planning_ok": False}

        sset = None
        try:  # compare whole-plan alternatives (risk, interruption of other faults, overlap, history); an eliminated plan is never executed
            chosen_steps, sset = self.choose_multi(state, incident, system, evidence, plan.steps)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            chosen_steps = plan.steps
        if sset is not None and sset.decision == "selected":
            if [s.model_dump() for s in chosen_steps] != [s.model_dump() for s in plan.steps]:
                plan.notes.append(f"strategy comparison replaced the plan as built by {sset.selected_plan_id}: {sset.rationale[:200]}")
            plan.steps = chosen_steps
        elif sset is not None and sset.decision == "needs_attention":
            for f in faults.values():
                if f.status != "recovered":
                    f.status = "needs_attention"
                    f.notes.append("no safe strategy is left: " + sset.rationale[:200])
            self._save(incident_id, faults, _now())
            self._record(state, "planning", state.get("planning_attempts", 0) + 1, "ok", summary, {"multi_fault": True, "steps": [], "unplanned": {}, "notes": plan.notes, "options": [], "proposed_action": None,  # type: ignore[attr-defined]
                                                                                         "strategy": {"set_id": sset.set_id, "decision": sset.decision, "rationale": sset.rationale}})
            return {"planning_attempts": state.get("planning_attempts", 0) + 1, "planning_ok": True, "steps": [], "strategy_stop": True, "outcome": (sset.abstention or {}).get("outcome", "needs_attention")}
        for step in plan.steps:
            for fid in step.fault_ids:
                f = faults[fid]
                f.status, f.action, f.rationale, f.expected_impact = "planned", step.action, step.rationale, step.expected_impact
        for fid, why in plan.unplanned.items():
            if fid in faults and faults[fid].status != "recovered":
                faults[fid].status = "needs_attention"
                faults[fid].notes.append(why)
        self._save(incident_id, faults, _now())
        proposed = plan.steps[0].action if plan.steps else None
        if proposed is not None:
            self._repo.set_proposed_action(incident_id, proposed, _now())  # type: ignore[attr-defined]
        self._record(  # type: ignore[attr-defined]
            state, "planning", state.get("planning_attempts", 0) + 1, "ok", summary,
            {"multi_fault": True, "steps": [s.model_dump() for s in plan.steps], "unplanned": plan.unplanned, "notes": plan.notes,
             "options": [], "proposed_action": proposed.model_dump() if proposed else None},
        )
        return {"planning_attempts": state.get("planning_attempts", 0) + 1, "planning_ok": True, "steps": [s.model_dump() for s in plan.steps], "strategy_stop": False}

    # --- execution ------------------------------------------------------------------------------

    async def _await_human(self, state: dict[str, Any], incident_id: str, system: Any, step: PlanStep, risk: dict[str, Any]) -> tuple[str, str | None]:
        """Ask a person; returns (status, approval_id). Anything but an explicit, timely 'approved' means: do not run."""
        from app.agents.orchestrator import _now

        action = step.action.model_dump()
        summary = {"action": action, "risk_level": risk.get("level"), "auto_approve_up_to": risk.get("auto_approve_up_to"), "step_id": step.step_id, "fault_ids": step.fault_ids}
        if self._approvals is None:  # type: ignore[attr-defined]
            self._record(state, "approval", 1, "error", summary, {"decision": "rejected", "reason": "human approval is required but no approval store is available; failing closed"})  # type: ignore[attr-defined]
            return "rejected", None
        context = self.strategy_context(incident_id, state.get("round", 1))  # type: ignore[attr-defined]
        approval = self._approvals.request(incident_id, state.get("round", 1), action, {**risk, **({"strategy": context} if context else {})}, system.safety.risk.approval_timeout_s)  # type: ignore[attr-defined]
        self._repo.set_stage_status(incident_id, _now(), safety_decision="awaiting_approval")  # type: ignore[attr-defined]
        self.set_run_status(incident_id, "awaiting_approval", f"waiting for a person: {step.action.type} {step.action.target}")  # type: ignore[attr-defined]
        try:
            while True:
                self._approvals.expire_due()  # type: ignore[attr-defined]
                current = self._approvals.get(approval.approval_id)  # type: ignore[attr-defined]
                if current is None or current.status != "pending":
                    break
                await asyncio.sleep(self._approval_poll_s)  # type: ignore[attr-defined]
        except asyncio.CancelledError:
            self._approvals.cancel(approval.approval_id, "the analysis was cancelled")  # type: ignore[attr-defined]
            raise
        status = current.status if current else "cancelled"
        self.set_run_status(incident_id, "running")  # type: ignore[attr-defined]
        self._record(state, "approval", 1, "ok", summary, {"decision": status, "approval_id": approval.approval_id, "decided_by": current.decided_by if current else None, "note": current.note if current else None})  # type: ignore[attr-defined]
        return status, approval.approval_id

    async def _multi_execute_node(self, state: dict[str, Any]) -> dict[str, Any]:
        from app.agents.orchestrator import _now

        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)  # type: ignore[attr-defined]
        faults = {f.fault_id: f for f in incident.faults}  # type: ignore[union-attr]
        steps = [PlanStep.model_validate(s) for s in state.get("steps", [])]
        limit = attempt_limit(system.safety.max_recovery_attempts, len(faults))  # type: ignore[union-attr]
        carried_out: set[str] = set()
        executed_any = False
        round_ = state.get("round", 1)

        def mark(ids: list[str], status: str, note: str | None = None, **fields: Any) -> None:
            for fid in ids:
                f = faults[fid]
                f.status = status  # type: ignore[assignment]
                for k, v in fields.items():
                    setattr(f, k, v)
                if note:
                    f.notes.append(note)
            self._save(incident_id, faults, _now())

        reconcile = False
        stale = self.plan_staleness(incident_id, round_, "plan")  # type: ignore[attr-defined]
        if stale:  # the diagnosis moved since the plan was decided: nothing of it is executed
            self._record(state, "safety", 1, "ok", {"gate": "plan_basis"}, {"decision": "rejected", "reasons": [f"stale plan: {stale}"]})  # type: ignore[attr-defined]
            for f in faults.values():
                if f.status != "recovered":
                    f.status = "needs_attention"
                    f.notes.append("stale plan: " + stale[:200])
            self._save(incident_id, faults, _now())
            return {"recovery_ok": False, "multi_executed": False}

        async def verify_step(step: PlanStep) -> None:
            """This fault's own verification (its services only), after its action was carried out."""
            # Services that ALSO fail because of another, still unrepaired fault are judged by the end-to-end check, not by this fault:
            # otherwise a shared victim (e.g. the gateway) would make a correct repair look like a failure.
            shared = {s for other in faults.values() if other.fault_id not in step.fault_ids and other.status != "recovered" for s in other.affected_services}
            roots = {faults[fid].root_cause for fid in step.fault_ids}
            services = sorted({s for fid in step.fault_ids for s in faults[fid].affected_services if s in roots or s not in shared})
            check = await verify_fault(system, self._http, services)  # type: ignore[arg-type, attr-defined]
            self._record(  # type: ignore[attr-defined]
                state, "verification", 1, "ok",
                {"scope": "fault", "step_id": step.step_id, "fault_ids": step.fault_ids, "services": services},
                {"verified": check.state == "passed", "state": check.state, "summary": check.summary, "checks": check.checks, "fault_ids": step.fault_ids},
            )
            self.record_real_outcome(incident_id, round_, {(step.action.type, step.action.target)}, check.state == "passed", check.summary, "plan")  # type: ignore[attr-defined]
            status = {"passed": "recovered", "failed": "failed", "inconclusive": "inconclusive"}[check.state]
            mark(step.fault_ids, status, None, verification_status=check.state, verification_summary=check.summary)

        for step in steps:
            if all(faults[fid].status == "recovered" for fid in step.fault_ids):  # carried out AND verified before an interruption
                carried_out.add(step.step_id)
                continue
            earlier = self._dur.live_action(incident_id, round_, step.action.type, step.action.target)  # type: ignore[attr-defined]
            if earlier is not None and earlier.status == "executed":
                # this very action was carried out before the run was interrupted: nothing is approved or executed again, only its result is checked
                self._record(state, "recovery", 1, "ok", {"step_id": step.step_id, "fault_ids": step.fault_ids, "action": step.action.model_dump(), "action_id": earlier.action_id},  # type: ignore[attr-defined]
                             {"status": "executed", "detail": f"already carried out ({earlier.action_id}); not executed again after the interruption", "resumed": True})
                for fid in step.fault_ids:
                    if faults[fid].recovery_status != "executed":
                        faults[fid].attempts += 1
                executed_any = True
                carried_out.add(step.step_id)
                mark(step.fault_ids, "recovering", None, recovery_status="executed", safety_decision="approved")
                await verify_step(step)
                continue
            if earlier is not None:  # executing / unknown: its outcome is not known; it is neither repeated nor skipped silently
                reconcile = True
                mark(step.fault_ids, "needs_attention", f"action {earlier.action_id} has an unknown outcome ({earlier.status}): reconcile before anything is executed again", recovery_status="unknown")
                continue
            waiting = [d for d in step.depends_on if d not in carried_out]
            if waiting:
                mark(step.fault_ids, "needs_attention", f"{step.step_id} was not run: it needs {waiting} to have been carried out first", safety_decision="skipped")
                continue
            current, _ = self._system(incident_id)  # type: ignore[attr-defined]
            view = current.model_copy(  # type: ignore[union-attr]
                update={
                    "proposed_action": step.action,
                    "root_cause_candidates": [RootCauseCandidate(service=faults[step.fault_ids[0]].root_cause, reason=step.rationale, evidence_ids=faults[step.fault_ids[0]].evidence_ids)],
                    "affected_services": sorted({s for fid in step.fault_ids for s in faults[fid].affected_services}),
                    "faults": list(faults.values()),
                    "safety_decision": "pending",
                    "diagnosis_inconclusive": False,  # judged per fault: a fault without evidence never reaches a step
                }
            )
            used = self._repo.count_decisions(incident_id, "recovery")  # type: ignore[attr-defined]
            summary = {"step_id": step.step_id, "fault_ids": step.fault_ids, "proposed_action": step.action.model_dump(), "recovery_attempts_used": used, "attempt_limit": limit}
            try:
                verdict = await SafetyAgent(system, self._executor, getattr(self, "_http", None)).review(view, used, limit)  # type: ignore[arg-type, attr-defined]
            except Exception as exc:  # noqa: BLE001 - never turn an error into an approval
                self._record(state, "safety", 1, "error", summary, {"decision": "rejected", "reasons": [repr(exc)]})  # type: ignore[attr-defined]
                mark(step.fault_ids, "needs_attention", "safety review crashed: rejected", safety_decision="rejected")
                continue
            self._record(state, "safety", 1, "ok", summary, verdict.as_output())  # type: ignore[attr-defined]
            risk_level = verdict.risk.level if verdict.risk else None
            if not verdict.approved:
                mark(step.fault_ids, "needs_attention", "Safety rejected the action: " + "; ".join(verdict.reasons)[:240], safety_decision="rejected", risk_level=risk_level)
                continue
            self._gate.issue(incident_id, round_, step.action, needs_human=bool(verdict.risk and verdict.risk.needs_approval))  # type: ignore[attr-defined]
            approval_id: str | None = None
            if verdict.risk is not None and verdict.risk.needs_approval:
                mark(step.fault_ids, "awaiting_approval", None, risk_level=risk_level)
                status, approval_id = await self._await_human(state, incident_id, system, step, verdict.risk.model_dump())
                if status != "approved":
                    mark(step.fault_ids, "needs_attention", f"human approval: {status}", safety_decision="rejected")
                    continue
                self._gate.attach_approval(incident_id, round_, step.action, approval_id)  # type: ignore[attr-defined, arg-type]
            mark(step.fault_ids, "recovering", None, safety_decision="approved", risk_level=risk_level)
            self._repo.set_stage_status(incident_id, _now(), safety_decision="approved", recovery_status="in_progress")  # type: ignore[attr-defined]

            target = step.action.target or ""
            key = f"{step.action.type}:{step.action.target}"
            problem = None
            record = None
            if target in self._busy_targets:  # type: ignore[attr-defined]
                problem = f"'{target}' is already being worked on by another recovery"
            else:  # service lock (shared by every incident and every backend worker) + the action id written BEFORE the call
                record, problem = self.begin_real_action(system, incident_id, round_, step.action.type, step.action.target)  # type: ignore[attr-defined]
            if problem is None and self._approvals is not None:  # type: ignore[attr-defined]
                if approval_id and not self._approvals.consume(approval_id):  # type: ignore[attr-defined]
                    problem = f"approval {approval_id} was already used"
                elif not self._approvals.claim_execution(incident_id, round_, key):  # type: ignore[attr-defined]
                    problem = f"'{key}' was already executed in this round"
            if problem:
                if record is not None:
                    self.end_real_action(record, "not_applied", problem)  # type: ignore[attr-defined]
                self._record(state, "recovery", 1, "error", {"step_id": step.step_id, "fault_ids": step.fault_ids, "action": step.action.model_dump()}, {"error": f"duplicate or conflicting execution prevented: {problem}"})  # type: ignore[attr-defined]
                mark(step.fault_ids, "failed", problem, recovery_status="failed")
                continue

            self._busy_targets.add(target)  # type: ignore[attr-defined]
            unknown = False
            try:
                run = await RecoveryAgent(self._executor, self._gate, system).run(view.model_copy(update={"safety_decision": "approved"}), round_, record.action_id if record else None)  # type: ignore[arg-type, attr-defined]
                self._record(state, "recovery", 1, "ok", {"step_id": step.step_id, "fault_ids": step.fault_ids, "action": step.action.model_dump(), **({"action_id": record.action_id} if record else {})}, run.result.model_dump())  # type: ignore[attr-defined]
                succeeded, detail = run.succeeded, run.result.detail
                if record is not None:
                    self.end_real_action(record, "executed" if succeeded else "failed", detail)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - executor unreachable, not authorized...
                settled = await self.classify_execution_error(record, exc) if record is not None else "not_applied"  # type: ignore[attr-defined]
                succeeded, detail = settled == "executed", str(exc)
                unknown = settled == "unknown"
                if record is not None and not unknown:
                    self.end_real_action(record, settled, detail)  # type: ignore[attr-defined]
                self._record(state, "recovery", 1, "ok" if succeeded else "error", {"step_id": step.step_id, "fault_ids": step.fault_ids, "action": step.action.model_dump()},  # type: ignore[attr-defined]
                             {"status": "executed", "detail": "confirmed by the executor audit log after the answer was lost"} if succeeded else {"error": str(exc) or repr(exc), **({"reconciliation_required": True} if unknown else {})})
            finally:
                self._busy_targets.discard(target)  # type: ignore[attr-defined]
            for fid in step.fault_ids:
                faults[fid].attempts += 1
            if unknown:
                reconcile = True
                mark(step.fault_ids, "needs_attention", "the outcome of this action is unknown (the executor did not answer): it is not repeated; reconcile it first", recovery_status="unknown")
                continue
            if not succeeded:
                mark(step.fault_ids, "failed", f"the executor did not carry the action out: {detail[:160]}", recovery_status="failed")
                continue
            executed_any = True
            carried_out.add(step.step_id)
            mark(step.fault_ids, "recovering", None, recovery_status="executed")
            await verify_step(step)

        # A round that carried nothing out (e.g. a re-analysis that found nothing to do) must not turn a repair of an earlier round
        # into "failed": the incident's status follows the faults - a failed one wins, then one carried out before, else nothing.
        failed_any = any(f.recovery_status == "failed" for f in faults.values())
        executed_before = any(f.recovery_status == "executed" for f in faults.values())
        self._repo.set_stage_status(  # type: ignore[attr-defined]
            incident_id, _now(),
            safety_decision="approved" if any(f.safety_decision == "approved" for f in faults.values()) else "rejected",
            recovery_status="executed" if executed_any else ("failed" if failed_any else ("executed" if executed_before else "not_started")),
        )
        return {"recovery_ok": executed_any, "multi_executed": executed_any, **({"reconcile": True} if reconcile else {})}

    # --- verification ---------------------------------------------------------------------------

    async def _multi_verify_node(self, state: dict[str, Any]) -> dict[str, Any]:
        from app.agents.orchestrator import _now

        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)  # type: ignore[attr-defined]
        faults = {f.fault_id: f for f in incident.faults}  # type: ignore[union-attr]
        end_to_end: bool | None = None
        end_state: str | None = None
        # A round that executed nothing (e.g. the monitor saw a new symptom after a verified recovery and the incident was analysed again) must
        # not turn "no check was made" into PARTIALLY_RECOVERED. If every fault is recovered, look at the system as it is now.
        recheck = not state.get("multi_executed") and bool(faults) and all(f.status == "recovered" for f in faults.values())
        if state.get("multi_executed") or recheck:
            try:
                run = await VerificationAgent(system, self._http, anomaly=self._anomaly_for(incident)).run()  # type: ignore[arg-type, attr-defined]
                end_to_end, end_state = run.verified, run.state
                self._record(state, "verification", 1, "ok", {"scope": "end_to_end", "endpoint": str(system.verification.endpoint), "required_passes": system.verification.required_passes, **({"reason": "no action in this round; every fault was already recovered, so the system is checked as it is now"} if recheck else {})}, {"verified": run.verified, "state": run.state, "summary": run.summary, "checks": run.checks, **({"slo": run.slo} if run.slo else {}), **({"anomaly_check": run.anomaly_check} if run.anomaly_check else {})})  # type: ignore[attr-defined, union-attr]
            except Exception as exc:  # noqa: BLE001 - a crashed verification is a failed verification
                end_to_end = False
                self._record(state, "verification", 1, "error", {"scope": "end_to_end"}, {"verified": False, "error": repr(exc)})  # type: ignore[attr-defined]
        overall = aggregate_recovery(list(faults.values()), end_to_end, end_state)
        fully = overall == "FULLY_RECOVERED"
        self._save(incident_id, faults, _now(), overall)
        verification_status = "passed" if fully else ("failed" if any(f.attempts for f in faults.values()) else "not_started")
        reconciled = reconcile_state(self._repo.get(incident_id), self._repo.list_decisions(incident_id))  # type: ignore[attr-defined, arg-type]
        if reconciled.changed:  # the single source of truth for the overall state (see state_reconcile)
            overall, verification_status, fully = reconciled.recovery_state, reconciled.verification_status, reconciled.recovery_state == "FULLY_RECOVERED"  # type: ignore[assignment]
            self._save(incident_id, faults, _now(), overall)
            log.info("%s: state reconciled: %s", incident_id, "; ".join(reconciled.reasons))
        self._repo.set_stage_status(incident_id, _now(), verification_status=verification_status)  # type: ignore[attr-defined]
        log.info("%s: multi-fault result %s (%s)", incident_id, overall, {f.fault_id: f.status for f in faults.values()})
        return {"verification_ok": fully, "outcome": STATE_TO_OUTCOME[overall], "multi_state": overall}
