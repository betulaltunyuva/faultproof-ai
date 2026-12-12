"""LangGraph Orchestrator: runs the agent pipeline for an incident and records every step.

    START -> diagnosis -> planning -> safety --approved--> recovery -> verification --passed--> END
                 ^                      |                      |             |
                 |                      +--rejected--> END     +--failed--> END
                 |                                                          +--failed--> retry_gate
                 +----------- new round (only if the retry gate says a new attempt is safe) <--+
                                                                      retry gate refuses --> END

* Diagnosis and Planning may be retried (``analysis.max_analysis_attempts``) when their output is invalid.
* Recovery attempts are bounded by ``safety.max_recovery_attempts``; that also bounds the number of rounds.
* Without a recovery executor the graph stops after planning (analysis only, no action is ever taken).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypedDict

from app.rca.report import merge_rca
from app.schemas.analysis import DiagnosisResult

import httpx
from langgraph.graph import END, START, StateGraph

from app.adapters.system_registry import SystemRegistry
from app.anomaly import is_anomaly_symptom
from app.asyncwork.evidence import should_store_async_state
from app.agents.base import AgentRunError
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.adaptive import classify_failure
from app.agents.durable_nodes import DurabilityMixin
from app.agents.multi_fault_nodes import MultiFaultMixin, attempt_limit
from app.agents.simulation_nodes import SimulationMixin
from app.agents.strategy_nodes import StrategyMixin
from app.security.events import SecurityMonitor
from app.security.gate import ActionGate
from app.security.grant import GrantSigner
from app.config.settings import REPO_ROOT
from app.agents.planning_agent import PlanningAgent
from app.agents.recovery_agent import RecoveryAgent
from app.agents.safety_agent import Check, SafetyAgent
from app.agents.verification_agent import VerificationAgent
from app.database.approvals import ApprovalStore
from app.durability import DurabilityStore
from app.database.incidents import IncidentRepository
from app.crosssystem.engine import CrossSystemEngine
from app.crosssystem.store import TransferStore
from app.database.outcomes import OutcomeStore
from app.reliability import DEPS, PROGRESS, Reliability
from app.database.strategies import StrategyStore
from app.memory.recorder import build_record
from app.memory.store import MemoryStore
from app.llm.base import LLMProvider
from app.schemas.analysis import Evidence
from app.schemas.incident import FaultState, ProposedAction, RootCauseCandidate
from app.tools.executor_client import ExecutorClient

log = logging.getLogger("faultproof.orchestrator")

# Outcomes that are correct behaviour of the system (recorded with status "ok").
# partially_recovered / needs_attention / inconclusive are honest outcomes of a multi-fault incident, not crashes
GOOD_OUTCOMES = {"reconciliation_required", "slo_degraded", "completed", "recovered", "stopped_by_safety", "approval_denied", "approval_expired", "partially_recovered", "needs_attention", "inconclusive"}


class AnalysisState(TypedDict, total=False):
    incident_id: str
    round: int
    diagnosis_attempts: int
    diagnosis_ok: bool
    diagnosis_final: bool  # the diagnosis failed in a way another attempt cannot change (e.g. nothing could be measured): no retry, a person must look
    diagnosis_reused: bool  # the diagnosis found the evidence unchanged and did not ask the model again (planning then does not either)
    planning_attempts: int
    planning_ok: bool
    evidence: list[dict[str, Any]]
    safety_approved: bool
    risk: dict[str, Any]
    approval_ok: bool
    approval_id: str | None
    recovery_ok: bool
    verification_ok: bool
    retry_allowed: bool
    outcome: str
    multi: bool
    steps: list[dict[str, Any]]
    multi_executed: bool
    multi_state: str
    options: list[dict[str, Any]]
    simulation_ok: bool
    simulation_id: str
    strategy_stop: bool
    resume_at: str  # set by a resumed run: the node the graph starts at (empty = the normal entry)
    reconcile: bool  # a recovery action has an unknown outcome
    reconciled: bool
    verification_state: str  # FULLY_RECOVERED | PARTIALLY_RECOVERED | SLO_DEGRADED | FAILED | INCONCLUSIVE (last verification)
    recovery_ok_resumed: bool


@dataclass
class AnalysisOutcome:
    incident_id: str
    status: str  # completed | recovered | stopped_by_safety | approval_denied | approval_expired | recovery_failed | verification_failed | failed
    failed_stage: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Orchestrator(DurabilityMixin, MultiFaultMixin, SimulationMixin, StrategyMixin):
    def __init__(
        self,
        registry: SystemRegistry,
        http: httpx.AsyncClient,
        repo: IncidentRepository,
        llm: LLMProvider,
        executor: ExecutorClient | None = None,
        *,
        approvals: ApprovalStore | None = None,
        approval_poll_s: float = 1.0,
        memory: MemoryStore | None = None,
        simulator: Any = None,
        simulations: Any = None,
        security: SecurityMonitor | None = None,
        strategies: StrategyStore | None = None,
        outcomes: OutcomeStore | None = None,
        durability: DurabilityStore | None = None,
        worker_id: str | None = None,
        reliability: Reliability | None = None,
        cross: CrossSystemEngine | None = None,
        anomaly: Any = None,
        grant_signer: Any = None,
    ) -> None:
        self._anomaly_lookup = anomaly  # system id -> its learned anomaly detector (AnomalyMonitor) or None
        self._rel = reliability or Reliability(repo.db_path)  # backpressure, recovery slots, the platform's own event log
        self._dur = durability or DurabilityStore(repo.db_path)  # durable runs, checkpoints, action ledger and service locks
        self._worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"  # who owns a run's lease; every backend process has its own
        self._runs: dict[str, Any] = {}
        self._routes: dict[str, Any] = {}
        self._nodes: set[str] = set()
        self._strategies = strategies or StrategyStore(repo.db_path)  # comparison of alternative recovery strategies + what failed before
        self._outcomes = outcomes or OutcomeStore(repo.db_path)  # verified recovery outcomes: what the decision engine learns from
        self._cross = cross or CrossSystemEngine(TransferStore(repo.db_path), registry, self._outcomes, repo)  # verified experience of OTHER systems (off unless a system opts in)
        self._security = security or SecurityMonitor()
        if grant_signer is None and executor is not None:  # whoever can reach the executor signs through the gate, never around it
            grant_signer = GrantSigner.from_environment(REPO_ROOT)
        self._gate = ActionGate(approvals, self._security, grant_signer)  # the deterministic last check before any real action; it signs the executor's grant
        self._memory = memory
        self._simulator = simulator  # Counterfactual Recovery Simulator (optional: without it the pipeline is the earlier one)
        self._simulations = simulations
        self._busy_targets: set[str] = set()  # containers a recovery is working on right now
        self._approvals = approvals
        self._approval_poll_s = approval_poll_s
        self._registry = registry
        self._http = http
        self._repo = repo
        self._llm = llm
        self._executor = executor
        self._active: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._graph = self._build_graph()

    # --- graph ---------------------------------------------------------------------------

    def _build_graph(self) -> Any:
        g = StateGraph(AnalysisState)
        routes, nodes = self._routes, self._nodes
        routes.clear()
        nodes.clear()

        def node(name: str, fn: Any) -> None:  # every node writes a checkpoint before and after it runs
            g.add_node(name, self._durable_node(name, fn))
            nodes.add(name)

        def branch(src: str, route: Any, targets: list[str]) -> None:  # remembered, so a resumed run can tell what comes after a finished node
            routes[src] = route
            g.add_conditional_edges(src, route, targets)

        node("diagnosis", self._diagnosis_node)
        node("planning", self._planning_node)
        node("multi_planning", self._multi_planning_node)
        node("simulation", self._simulation_node)
        everything = ["diagnosis", "planning", "multi_planning", "simulation"]
        if self._executor is not None:
            everything += ["safety", "approval", "recovery", "verification", "retry_gate", "multi_execute", "multi_verify"]
        g.add_conditional_edges(START, lambda s: s.get("resume_at") if s.get("resume_at") in nodes else "diagnosis", everything)  # a resumed run starts where it stopped
        branch("diagnosis", self._after_diagnosis, ["diagnosis", "planning", "multi_planning", END])
        if self._executor is None:
            branch("planning", self._after_planning, ["planning", END])
            routes["multi_planning"] = lambda s: END
            g.add_edge("multi_planning", END)
            return g.compile()

        node("safety", self._safety_node)
        node("approval", self._approval_node)
        node("recovery", self._recovery_node)
        node("verification", self._verification_node)
        node("retry_gate", self._retry_gate_node)
        node("multi_execute", self._multi_execute_node)
        node("multi_verify", self._multi_verify_node)
        branch("multi_planning", lambda s: "simulation" if s.get("planning_ok") and not s.get("strategy_stop") else END, ["simulation", END])
        branch("simulation", self._after_simulation, ["safety", "multi_execute", END])
        routes["multi_execute"] = lambda s: "multi_verify"
        g.add_edge("multi_execute", "multi_verify")
        branch(
            "multi_verify",
            lambda s: "retry_gate" if s.get("multi_state") in ("PARTIALLY_RECOVERED", "FAILED", "SLO_DEGRADED") and s.get("multi_executed") else END,  # a round that did nothing cannot be repeated
            ["retry_gate", END],
        )
        branch("planning", self._after_planning, ["planning", "simulation", END])
        branch("safety", lambda s: "approval" if s.get("safety_approved") else END, ["approval", END])
        branch("approval", lambda s: "recovery" if s.get("approval_ok") else END, ["recovery", END])
        branch("recovery", lambda s: "verification" if s.get("recovery_ok") else END, ["verification", END])
        branch("verification", lambda s: END if s.get("verification_ok") else "retry_gate", ["retry_gate", END])
        branch("retry_gate", lambda s: "diagnosis" if s.get("retry_allowed") else END, ["diagnosis", END])
        return g.compile()

    def _system(self, incident_id: str):  # type: ignore[no-untyped-def]
        incident = self._repo.get(incident_id)
        return incident, self._registry.get(incident.system_id) if incident else None

    def _anomaly_for(self, incident: Any) -> Any:
        """The system's learned anomaly detector, but only for an incident it (partly) raised and only while its verdict counts
        (``detect`` on, models trained). Diagnosis then gets its verdicts as evidence, and Verification must see them normal again:
        a fault below the thresholds passes every threshold and SLO check before AND after a repair, so those alone prove nothing."""
        if self._anomaly_lookup is None or incident is None or not any(is_anomaly_symptom(s) for s in incident.symptoms):
            return None
        monitor = self._anomaly_lookup(incident.system_id)
        return monitor if monitor is not None and monitor.deciding else None

    def _max_attempts(self, incident_id: str) -> int:
        _, system = self._system(incident_id)
        return system.analysis.max_analysis_attempts if system else 1

    def _record(self, state: AnalysisState, agent: str, attempt: int, status: str, summary: dict, output: dict) -> None:
        self._repo.add_decision(
            state["incident_id"], agent, attempt, status, summary, output, _now(), round=state.get("round", 1)
        )

    @staticmethod
    def _reusable_diagnoses(history: list[Any]) -> dict[str, DiagnosisResult]:
        """Diagnoses of this incident by evidence fingerprint: when the evidence has not changed, asking the model again would be the same question."""
        out: dict[str, DiagnosisResult] = {}
        for d in history:
            fp = d.output.get("evidence_fingerprint") if d.agent == "diagnosis" and d.status == "ok" else None
            if not fp or not d.output.get("candidates"):
                continue
            try:
                out[str(fp)] = DiagnosisResult.model_validate({"candidates": d.output["candidates"], "uncertainties": d.output.get("uncertainties", [])})
            except Exception:  # noqa: BLE001 - an unreadable old record is simply not reused
                continue
        return out

    def _after_diagnosis(self, state: AnalysisState) -> str:
        if state.get("diagnosis_ok"):
            return "multi_planning" if state.get("multi") else "planning"
        if not state.get("diagnosis_final") and state.get("diagnosis_attempts", 0) < self._max_attempts(state["incident_id"]):
            return "diagnosis"
        return END

    def _after_simulation(self, state: AnalysisState) -> str:
        if not state.get("simulation_ok", True):
            return END
        return "multi_execute" if state.get("multi") else "safety"

    def _after_planning(self, state: AnalysisState) -> str:
        if state.get("planning_ok") and state.get("strategy_stop"):
            return END  # no safe strategy is left: NEEDS_ATTENTION, nothing is executed
        if state.get("planning_ok"):
            return "simulation" if self._executor is not None else END
        if state.get("planning_attempts", 0) < self._max_attempts(state["incident_id"]):
            return "planning"
        return END

    # --- nodes ---------------------------------------------------------------------------

    async def _diagnosis_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        attempt = state.get("diagnosis_attempts", 0) + 1
        incident, system = self._system(incident_id)
        agent = DiagnosisAgent(system, self._http, self._llm, self._memory, self._security, self._executor, anomaly=self._anomaly_for(incident))  # type: ignore[arg-type]
        history = self._repo.list_decisions(incident_id)
        reusable = self._reusable_diagnoses(history)
        try:
            run = await agent.run(incident, history, incident.rca_state, reusable, state.get("round", 1))  # type: ignore[arg-type]
        except AgentRunError as exc:
            self._record(state, "diagnosis", attempt, exc.status, exc.input_summary, {"error": exc.message, **({} if exc.retryable else {"retryable": False})})
            log.warning("%s: diagnosis attempt %d failed (%s): %s", incident_id, attempt, exc.status, exc.message)
            return {"diagnosis_attempts": attempt, "diagnosis_ok": False, "diagnosis_final": not exc.retryable}
        except Exception as exc:  # noqa: BLE001 - never lose an attempt silently
            self._record(state, "diagnosis", attempt, "error", {}, {"error": repr(exc)})
            log.exception("%s: diagnosis attempt %d crashed", incident_id, attempt)
            return {"diagnosis_attempts": attempt, "diagnosis_ok": False}

        output = run.result.model_dump()
        source = run.source if run.source == "fallback" else ("llm" if self._llm.is_live else "mock")
        output["source"] = source
        if run.fallback_reason:
            output["fallback_reason"] = run.fallback_reason
        if run.hypothesis is not None:
            output["hypothesis_testing"] = run.hypothesis.model_dump()
        if run.fingerprint:
            output["evidence_fingerprint"] = run.fingerprint
        if run.reused:
            output["reused_previous_result"] = True  # the evidence had not changed: the model was not asked the same question again
        if run.rca is not None:
            output["rca"] = {"verdict": run.rca["verdict"], "roles": {r["service"]: r["role"] for r in run.rca["causal"]["roles"]}}
        if run.integrity.dropped or run.integrity.conflicts or run.integrity.inconclusive:
            output["evidence_integrity"] = {"dropped": run.integrity.dropped, "conflicts": run.integrity.conflicts, "inconclusive": run.integrity.inconclusive, "reason": run.integrity.reason}
        self._record(state, "diagnosis", attempt, "ok", run.input_summary, output)
        # with several faults the verdict is per fault (a fault without evidence of its own is "inconclusive" and gets no action); the single
        # ranking's "inconclusive" only says the top two hypotheses were close, which is expected when there are two real causes
        self._repo.set_diagnosis_inconclusive(incident_id, (bool(run.hypothesis and run.hypothesis.inconclusive) and not run.multi) or run.integrity.inconclusive, _now())
        self._repo.set_diagnosis_source(incident_id, source, _now())
        self._repo.set_root_causes(
            incident_id,
            [RootCauseCandidate(service=c.service, reason=c.reason, evidence_ids=c.evidence_ids) for c in run.result.candidates],
            _now(),
        )
        if run.rca is not None:  # the reasoning record: roles, time order, evidence quality, first vs corrected diagnosis (kept per round in its history)
            self._repo.set_rca_state(incident_id, merge_rca(incident.rca_state, run.rca), _now())
        if agent.last_async is not None:  # the queue/worker picture this diagnosis rests on (Safety/Risk and the dashboard read it)
            # a later re-analysis (e.g. after the restart, when everything is healthy again) must not erase the picture that justified the action
            before = self._repo.get(incident_id)
            if should_store_async_state(before.async_state if before is not None else None, agent.last_async):
                self._repo.set_async_state(incident_id, agent.last_async.model_dump(mode="json"), _now())
        if run.multi:
            self._repo.set_faults(incident_id, run.faults, _now())
        return {
            "diagnosis_attempts": attempt,
            "diagnosis_ok": True,
            "evidence": [e.model_dump() for e in run.evidence],
            "multi": run.multi,
            "diagnosis_reused": bool(run.reused),
        }

    async def _planning_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        attempt = state.get("planning_attempts", 0) + 1
        incident, system = self._system(incident_id)  # re-read: it now carries the diagnosis
        agent = PlanningAgent(system, self._llm, self._memory, self._security)  # type: ignore[arg-type]
        evidence = [Evidence.model_validate(e) for e in state.get("evidence", [])]
        reusable = {str(d.output["planning_fingerprint"]): d.output for d in self._repo.list_decisions(incident_id)
                    if d.agent == "planning" and d.status == "ok" and d.output.get("planning_fingerprint") and d.output.get("options")} if state.get("diagnosis_reused") else {}  # no new evidence: no new model call
        try:
            run = await agent.run(incident, evidence, reusable)  # type: ignore[arg-type]
        except AgentRunError as exc:
            self._record(state, "planning", attempt, exc.status, exc.input_summary, {"error": exc.message})
            log.warning("%s: planning attempt %d failed (%s): %s", incident_id, attempt, exc.status, exc.message)
            return {"planning_attempts": attempt, "planning_ok": False}
        except Exception as exc:  # noqa: BLE001
            self._record(state, "planning", attempt, "error", {}, {"error": repr(exc)})
            log.exception("%s: planning attempt %d crashed", incident_id, attempt)
            return {"planning_attempts": attempt, "planning_ok": False}

        options, proposed = run.options, run.proposed_action
        sset = None
        try:
            options, sset = self.choose_single(state, incident, system, evidence, run.options)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001 - a bug in the comparison must never block or approve anything: fall back to the planner's order
            log.exception("%s: strategy selection crashed; using the planner's order", incident_id)
            options, sset = run.options, None
        stop = False
        if sset is not None and sset.decision == "selected" and options:
            proposed = ProposedAction(type=options[0]["type"], target=options[0]["target"])
        elif sset is not None and sset.decision == "needs_attention":
            stop, options, proposed = True, [], ProposedAction(type="no_action")
        out: dict[str, Any] = {"options": run.options, "proposed_action": proposed.model_dump(), "planning_fingerprint": run.fingerprint}
        if run.reused:
            out["reused_previous_result"] = True  # nothing new to ask the model: the earlier options for this very diagnosis and evidence stand
        if sset is not None:
            out["strategy"] = {"set_id": sset.set_id, "decision": sset.decision, "selected": sset.selected_plan_id, "rationale": sset.rationale}
            if sset.abstention:
                out["abstention"] = sset.abstention
            if sset.changes:
                out["decision_change"] = sset.changes[-1]
        self._record(state, "planning", attempt, "ok", run.input_summary, out)
        self._repo.set_proposed_action(incident_id, proposed, _now())
        if stop:
            if state.get("round", 1) > 1:  # the retry gate cleared the stage statuses; the earlier failed verification is still the last real result
                self._repo.set_stage_status(incident_id, _now(), verification_status="failed")
            log.info("%s: no safe strategy is left: %s", incident_id, sset.rationale if sset else "")  # type: ignore[union-attr]
            return {"planning_attempts": attempt, "planning_ok": True, "options": [], "strategy_stop": True, "outcome": (sset.abstention or {}).get("outcome", "needs_attention") if sset else "needs_attention"}
        return {"planning_attempts": attempt, "planning_ok": True, "options": options, "strategy_stop": False}

    async def _safety_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)
        used = self._repo.count_decisions(incident_id, "recovery")
        summary = {
            "proposed_action": incident.proposed_action.model_dump() if incident.proposed_action else None,  # type: ignore[union-attr]
            "recovery_attempts_used": used,
            "policy": system.safety.model_dump(),  # type: ignore[union-attr]
        }
        stale = self.plan_staleness(incident_id, state.get("round", 1), "incident") if not state.get("multi") else None
        if stale:  # the diagnosis moved since the plan was decided: the plan is not reviewed or run, the next analysis decides again
            self._record(state, "safety", 1, "ok", summary, {"decision": "rejected", "reasons": [f"stale plan: {stale}"], "checks": [{"rule": "plan_matches_current_diagnosis", "passed": False, "detail": stale}]})
            self._repo.set_stage_status(incident_id, _now(), safety_decision="rejected")
            self._security.record(attack_type="stale_plan", untrusted_source="earlier strategy decision", agent="safety", control="plan_basis_check", decision="blocked", incident_id=incident_id,
                                  blocked_action=f"{incident.proposed_action.type} {incident.proposed_action.target}" if incident.proposed_action else None, outcome=stale[:250])  # type: ignore[union-attr]
            return {"safety_approved": False, "outcome": "needs_attention"}
        try:
            verdict = await SafetyAgent(system, self._executor, self._http).review(incident, used)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - an unexpected failure must never turn into an approval
            self._record(state, "safety", 1, "error", summary, {"decision": "rejected", "reasons": [repr(exc)]})
            self._repo.set_stage_status(incident_id, _now(), safety_decision="rejected")
            log.exception("%s: safety review crashed; rejecting", incident_id)
            return {"safety_approved": False, "outcome": "stopped_by_safety"}

        self._record(state, "safety", 1, "ok", summary, verdict.as_output())
        self._repo.set_stage_status(incident_id, _now(), safety_decision="approved" if verdict.approved else "rejected")
        if verdict.approved and incident.proposed_action is not None:  # type: ignore[union-attr]
            self._gate.issue(incident_id, state.get("round", 1), incident.proposed_action, needs_human=bool(verdict.risk and verdict.risk.needs_approval))  # type: ignore[union-attr]
        elif not verdict.approved:
            self._security.record(
                attack_type="unsafe_action_refused", untrusted_source="agent output (planning)", agent="safety", control="safety_agent", decision="blocked", incident_id=incident_id,
                blocked_action=f"{incident.proposed_action.type} {incident.proposed_action.target}" if incident.proposed_action else None, outcome="; ".join(verdict.reasons)[:250],  # type: ignore[union-attr]
            )
        log.info("%s: safety %s %s", incident_id, "approved" if verdict.approved else "rejected", verdict.reasons)
        if verdict.approved:
            return {"safety_approved": True, "risk": verdict.risk.model_dump() if verdict.risk else {}}
        return {"safety_approved": False, "outcome": "stopped_by_safety"}

    async def _approval_node(self, state: AnalysisState) -> AnalysisState:
        """Risky actions wait for a human. Anything but an explicit, timely approval means: do not run."""
        incident_id = state["incident_id"]
        risk = state.get("risk") or {}
        if risk.get("decision") != "approval_required":
            return {"approval_ok": True}
        incident, system = self._system(incident_id)
        action = incident.proposed_action.model_dump()  # type: ignore[union-attr]
        summary = {"action": action, "risk_level": risk.get("level"), "auto_approve_up_to": risk.get("auto_approve_up_to")}
        if self._approvals is None:
            self._record(state, "approval", 1, "error", summary, {"decision": "rejected", "reason": "human approval is required but no approval store is available; failing closed"})
            self._repo.set_stage_status(incident_id, _now(), safety_decision="rejected")
            return {"approval_ok": False, "outcome": "approval_denied"}

        context = self.strategy_context(incident_id, state.get("round", 1))
        approval = self._approvals.request(incident_id, state.get("round", 1), action, {**risk, **({"strategy": context} if context else {})}, system.safety.risk.approval_timeout_s)  # type: ignore[union-attr]
        self._repo.set_stage_status(incident_id, _now(), safety_decision="awaiting_approval")
        log.info("%s: waiting for human approval %s (risk %s)", incident_id, approval.approval_id, risk.get("level"))
        try:
            while True:
                self._approvals.expire_due()
                current = self._approvals.get(approval.approval_id)
                if current is None or current.status != "pending":
                    break
                await asyncio.sleep(self._approval_poll_s)
        except asyncio.CancelledError:
            self._approvals.cancel(approval.approval_id, "the analysis was cancelled")
            raise
        status = current.status if current else "cancelled"
        output = {"decision": status, "approval_id": approval.approval_id, "decided_by": current.decided_by if current else None, "note": current.note if current else None}
        self._record(state, "approval", 1, "ok", summary, output)
        if status == "approved":
            self._repo.set_stage_status(incident_id, _now(), safety_decision="approved")
            self._gate.attach_approval(incident_id, state.get("round", 1), incident.proposed_action, approval.approval_id)  # type: ignore[union-attr, arg-type]
            return {"approval_ok": True, "approval_id": approval.approval_id}
        self._repo.set_stage_status(incident_id, _now(), safety_decision="rejected")
        return {"approval_ok": False, "outcome": "approval_expired" if status == "expired" else "approval_denied"}

    async def _recovery_node(self, state: AnalysisState) -> AnalysisState:
        """Nothing real is started unless the platform can (a) write its records, (b) reach a healthy executor, (c) spare a recovery slot. Refusals are recorded and nothing is executed."""
        incident_id = state["incident_id"]
        ok, why = self._rel.persistence_ok()
        if not ok:  # an action whose record cannot be written is not carried out: the run stays unfinished and is resumed once the database works
            self._rel.store.event("recovery_refused", "database", why, incident_id)
            log.error("%s: recovery refused: %s", incident_id, why)
            return {"recovery_ok": False, "outcome": "needs_attention"}
        if self._executor is not None and not DEPS.allow("executor"):
            self._record(state, "recovery", 1, "error", {}, {"error": "the recovery executor's circuit breaker is open after repeated failures: nothing was executed and nothing is reported as applied", "not_applied": True})
            self._rel.store.event("recovery_refused", "executor", "circuit breaker open", incident_id)
            return {"recovery_ok": False, "outcome": "needs_attention"}
        try:
            await asyncio.wait_for(self._rel.recovery_slots.acquire(), timeout=self._rel.config.recovery_slot_wait_s)
        except asyncio.TimeoutError:
            self._record(state, "recovery", 1, "error", {}, {"error": "recovery capacity is busy: deferred, nothing was executed", "not_applied": True})
            self._rel.store.event("recovery_deferred", "capacity", f"no recovery slot within {self._rel.config.recovery_slot_wait_s:.0f}s", incident_id)
            return {"recovery_ok": False, "outcome": "needs_attention"}
        try:
            return await self._recovery_node_inner(state)
        finally:
            self._rel.recovery_slots.release()

    async def _recovery_node_inner(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)
        action = incident.proposed_action  # type: ignore[union-attr]
        round_ = state.get("round", 1)
        summary = {"action": action.model_dump() if action else None}
        prior = self._dur.live_action(incident_id, round_, action.type, action.target) if action else None
        if prior is not None:  # this very action of this very round is already on record: it is never started again
            if prior.status == "executed":
                self._record(state, "recovery", 1, "ok", {**summary, "action_id": prior.action_id}, {"status": "executed", "detail": f"already carried out ({prior.action_id}); not executed again after the interruption", "resumed": True})
                self._repo.set_stage_status(incident_id, _now(), recovery_status="executed")
                return {"recovery_ok": True}
            self._record(state, "recovery", 1, "error", {**summary, "action_id": prior.action_id}, {"error": f"action {prior.action_id} is '{prior.status}': its outcome must be reconciled before anything is executed again"})
            return {"recovery_ok": False, "outcome": "reconciliation_required", "reconcile": True}
        record, why = self.begin_real_action(system, incident_id, round_, action.type, action.target) if action is not None and action.type != "no_action" else (None, None)
        if why:
            self._record(state, "recovery", 1, "error", summary, {"error": f"conflicting or duplicate execution prevented: {why}"})
            self._repo.set_stage_status(incident_id, _now(), recovery_status="failed")
            return {"recovery_ok": False, "outcome": "recovery_failed"}
        if self._approvals is not None and action is not None:
            # An approval is good for one execution, and one action runs once per round, whatever else happens.
            approval_id = state.get("approval_id")
            problem = None
            if approval_id and not self._approvals.consume(approval_id):
                problem = f"approval {approval_id} was already used"
            elif not self._approvals.claim_execution(incident_id, round_, f"{action.type}:{action.target}"):
                problem = f"'{action.type}' on '{action.target}' was already executed in this round"
            if problem:
                if record is not None:
                    self.end_real_action(record, "not_applied", problem)
                self._record(state, "recovery", 1, "error", summary, {"error": f"duplicate execution prevented: {problem}"})
                self._repo.set_stage_status(incident_id, _now(), recovery_status="failed")
                return {"recovery_ok": False, "outcome": "recovery_failed"}
        self._repo.set_stage_status(incident_id, _now(), recovery_status="in_progress")
        try:
            run = await RecoveryAgent(self._executor, self._gate, system).run(incident, round_, record.action_id if record else None)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - executor unreachable, not authorized, ...
            settled = await self.classify_execution_error(record, exc) if record is not None else "not_applied"
            if record is not None and settled != "unknown":
                self.end_real_action(record, settled, str(exc) or repr(exc))
            if settled == "unknown":  # the answer was lost and the executor cannot say: do NOT assume, do NOT repeat
                self._record(state, "recovery", 1, "error", {**summary, "action_id": record.action_id if record else None}, {"error": str(exc) or repr(exc), "reconciliation_required": True, "detail": "the outcome of this action is unknown"})
                self._repo.set_stage_status(incident_id, _now(), recovery_status="unknown")
                log.warning("%s: recovery outcome unknown (%s): reconciliation required", incident_id, exc)
                return {"recovery_ok": False, "outcome": "reconciliation_required", "reconcile": True}
            if settled == "executed":  # the answer was lost but the action did happen
                self._record(state, "recovery", 1, "ok", {**summary, "action_id": record.action_id if record else None}, {"status": "executed", "detail": "confirmed by the executor audit log after the answer was lost"})
                self._repo.set_stage_status(incident_id, _now(), recovery_status="executed")
                return {"recovery_ok": True}
            self._record(state, "recovery", 1, "error", summary, {"error": str(exc) or repr(exc)})
            self._repo.set_stage_status(incident_id, _now(), recovery_status="failed")
            log.warning("%s: recovery failed: %s", incident_id, exc)
            return {"recovery_ok": False, "outcome": "recovery_failed"}

        if record is not None:
            self.end_real_action(record, "executed" if run.succeeded else "failed", run.result.detail)
        self._record(state, "recovery", 1, "ok", {**summary, **({"action_id": record.action_id} if record else {})}, run.result.model_dump())
        self._repo.set_stage_status(incident_id, _now(), recovery_status="executed" if run.succeeded else "failed")
        log.info("%s: executor %s: %s", incident_id, run.result.status, run.result.detail)
        if run.succeeded:
            return {"recovery_ok": True}
        return {"recovery_ok": False, "outcome": "recovery_failed"}

    async def _verification_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)
        try:
            run = await VerificationAgent(system, self._http, anomaly=self._anomaly_for(incident)).run()  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - a crashed verification is a failed verification
            self._record(state, "verification", 1, "error", {}, {"verified": False, "error": repr(exc)})
            self._repo.set_stage_status(incident_id, _now(), verification_status="failed")
            return {"verification_ok": False}

        failure = self._failure_analysis(incident_id, system, state, run) if not run.verified else None
        self._record(
            state,
            "verification",
            1,
            "ok",
            {"endpoint": str(system.verification.endpoint), "required_passes": system.verification.required_passes},  # type: ignore[union-attr]
            {"verified": run.verified, "state": run.state, "summary": run.summary, "checks": run.checks, **({"slo": run.slo} if run.slo else {}), **({"async_check": run.async_check} if run.async_check else {}),
             **({"anomaly_check": run.anomaly_check} if run.anomaly_check else {}), **({"failure_analysis": failure} if failure else {})},
        )
        self._repo.set_stage_status(incident_id, _now(), verification_status="passed" if run.verified else "failed")
        log.info("%s: verification %s (%s)", incident_id, "passed" if run.verified else "FAILED", run.summary)
        incident_now, _ = self._system(incident_id)
        if incident_now is not None and incident_now.proposed_action is not None and not state.get("multi"):  # type: ignore[union-attr]
            a = incident_now.proposed_action  # type: ignore[union-attr]
            self.record_real_outcome(incident_id, state.get("round", 1), {(a.type, a.target)}, run.verified, run.summary, "incident")
        if run.verified:
            return {"verification_ok": True, "outcome": "recovered", "verification_state": "FULLY_RECOVERED"}
        return {"verification_ok": False, "verification_state": run.state or "FAILED"}

    def _failure_analysis(self, incident_id: str, system: Any, state: AnalysisState, run: Any) -> dict[str, Any] | None:
        """Why did this verification fail? A preliminary reading from this round's records; the final one is made when the outcome is recorded."""
        try:
            incident, _ = self._system(incident_id)
            action = incident.proposed_action  # type: ignore[union-attr]
            round_ = state.get("round", 1)
            rec = next((d for d in reversed(self._repo.list_decisions(incident_id)) if d.agent == "recovery" and d.round == round_), None)
            to_service = {s.container: s.id for s in system.services if s.container}
            ledger = self._dur.live_action(incident_id, round_, action.type, action.target) if action else None
            analysis = classify_failure(
                recovery=rec.output if rec else None, verification={"state": run.state, "summary": run.summary, "checks": run.checks, "slo": run.slo},
                target_services=[to_service.get(action.target or "", action.target or "")] if action else [], action_status=ledger.status if ledger else None,
            )
            return {**analysis.model_dump(), "diagnosis_review": "the next round re-diagnoses (unchanged evidence is not sent to the model again)" if analysis.return_to_diagnosis else "not indicated by this failure"}
        except Exception:  # noqa: BLE001 - analysis is a record, never a gate
            log.exception("%s: failure analysis failed", incident_id)
            return None

    async def _retry_gate_node(self, state: AnalysisState) -> AnalysisState:
        """"Is a new attempt safe?" Yes: start a new diagnosis round. No: stop and report."""
        incident_id = state["incident_id"]
        _, system = self._system(incident_id)
        used = self._repo.count_decisions(incident_id, "recovery")
        incident_now, _ = self._system(incident_id)
        limit = attempt_limit(system.safety.max_recovery_attempts, len(incident_now.faults)) if incident_now and incident_now.faults else None  # type: ignore[union-attr]
        verdict = SafetyAgent(system, self._executor).may_retry(used, limit)  # type: ignore[arg-type]
        open_actions = self._dur.unresolved_actions(incident_id)
        if verdict.approved and open_actions:  # a new round must never act on top of an action nobody has accounted for
            verdict.approved = False
            verdict.checks.append(Check("unresolved_action", False, f"action {open_actions[0].action_id} has no recorded outcome: it must be reconciled first"))
        elapsed = self._recovery_elapsed_s(incident_id)
        if verdict.approved and elapsed is not None and elapsed > system.strategy.max_total_recovery_s:  # type: ignore[union-attr]
            verdict.approved = False
            verdict.checks.append(Check("max_total_recovery_time", False, f"the first recovery action was {elapsed:.0f} s ago; the limit for one incident is {system.strategy.max_total_recovery_s:.0f} s"))  # type: ignore[union-attr]
        self._record(
            state,
            "safety",
            1,
            "ok",
            {"gate": "retry_after_failed_verification", "recovery_attempts_used": used},
            {"gate": "retry", **verdict.as_output()},
        )
        if not verdict.approved:
            log.info("%s: no further attempt is safe (%s); stopping", incident_id, verdict.reasons)
            # the honest last word of the verification: "partially recovered" / "up but missing its SLO" / "not enough data" are not plain failures
            last = {"SLO_DEGRADED": "slo_degraded", "PARTIALLY_RECOVERED": "partially_recovered", "INCONCLUSIVE": "inconclusive"}.get(state.get("verification_state", ""), "verification_failed")
            return {"retry_allowed": False, "outcome": state.get("outcome") if state.get("multi") else last}

        # New round: the incident shows the state of the current round only; history is in agent_decisions.
        self._repo.set_stage_status(
            incident_id, _now(), safety_decision="pending", recovery_status="not_started", verification_status="not_started"
        )
        return {
            "retry_allowed": True,
            "round": state.get("round", 1) + 1,
            "diagnosis_attempts": 0,
            "diagnosis_ok": False,
            "planning_attempts": 0,
            "planning_ok": False,
            "safety_approved": False,
            "recovery_ok": False,
            "verification_ok": False,
            "multi": False,
            "multi_executed": False,
        }

    def _recovery_elapsed_s(self, incident_id: str) -> float | None:
        first = next((d for d in self._repo.list_decisions(incident_id) if d.agent == "recovery"), None)
        if first is None:
            return None
        try:
            return (datetime.now(timezone.utc) - datetime.fromisoformat(first.created_at)).total_seconds()
        except ValueError:
            return None

    # --- running -------------------------------------------------------------------------

    async def analyze(self, incident_id: str) -> AnalysisOutcome:
        incident, system = self._system(incident_id)
        if incident is None or system is None:
            raise ValueError(f"cannot analyze unknown incident/system for {incident_id}")
        start = await self.open_run(incident_id, system)  # a fresh run, or an interrupted one taken over (exactly one worker wins)
        if start.skip:
            log.info("%s: not analysed here (%s)", incident_id, start.skip)
            return AnalysisOutcome(incident_id, start.skip)
        assert start.run is not None
        self._runs[incident_id] = start.run
        heartbeat = asyncio.create_task(self._heartbeat(start.run, system.durability.lease_s), name=f"heartbeat-{incident_id}")
        try:
            if start.hold:
                final: dict[str, Any] = {**start.state, "outcome": "reconciliation_required", "diagnosis_ok": True, "planning_ok": True}
            elif start.final:
                final = {**start.state, "diagnosis_ok": True, "planning_ok": True, **({"outcome": start.state["outcome"]} if start.state.get("outcome") else {})}
            else:
                final = await self._graph.ainvoke(start.state, {"recursion_limit": 100})
        except asyncio.CancelledError:
            self._dur.interrupt_run(start.run.run_id, self._worker_id)  # a clean shutdown: the next start resumes it at once
            raise
        except Exception:
            self._dur.finish_run(start.run.run_id, "failed", "crashed", "the analysis raised an unexpected error")
            raise
        finally:
            heartbeat.cancel()
            self._runs.pop(incident_id, None)
        if final.get("reconcile"):
            final["outcome"] = "reconciliation_required"

        if not final.get("diagnosis_ok") and final.get("diagnosis_final"):
            outcome = AnalysisOutcome(incident_id, "needs_attention", "diagnosis")  # nothing to analyse: no action is possible, a person must look
        elif not final.get("diagnosis_ok"):
            outcome = AnalysisOutcome(incident_id, "failed", "diagnosis")
        elif not final.get("planning_ok"):
            outcome = AnalysisOutcome(incident_id, "failed", "planning")
        else:
            outcome = AnalysisOutcome(incident_id, final.get("outcome") or "completed")
        self.finish_durable_run(start, outcome.status, final)

        recovery_report = self._recovery_report(incident_id, outcome.status, final.get("round", 1))
        self._repo.add_decision(
            incident_id,
            "orchestrator",
            1,
            "ok" if outcome.status in GOOD_OUTCOMES else "error",
            {
                "max_analysis_attempts": system.analysis.max_analysis_attempts,
                "max_recovery_attempts": system.safety.max_recovery_attempts,
                "recovery_enabled": self._executor is not None,
            },
            {
                "result": outcome.status,
                "failed_stage": outcome.failed_stage,
                "rounds": final.get("round", 1),
                "diagnosis_attempts": final.get("diagnosis_attempts", 0),
                "planning_attempts": final.get("planning_attempts", 0),
                "recovery_attempts": self._repo.count_decisions(incident_id, "recovery"),
                # why this round ended as it did, so a surprising result can be explained afterwards (Feature 9 phase 0)
                "round_facts": {"executed_an_action": bool(final.get("multi_executed")), "multi_state": final.get("multi_state"), "verification_state": final.get("verification_state"),
                                "outcome_state": final.get("outcome"), "previous_analyses": self._repo.count_decisions(incident_id, "orchestrator")},
                **({"run_id": start.run.run_id, "resumed": True, "resume_notes": start.notes[:6]} if start.resumed else {"run_id": start.run.run_id}),
                **({"recovery_report": recovery_report} if recovery_report else {}),
                **self._fault_summary(incident_id),
            },
            _now(),
            round=final.get("round", 1),
        )
        try:
            self.learn_from_run(incident_id, system)  # verified outcome records (what the decision engine may learn from later)
        except Exception:  # noqa: BLE001 - learning never affects the incident
            log.exception("%s: could not record recovery outcomes", incident_id)
        self._remember(incident_id, system, outcome.status)
        log.info("%s: analysis %s", incident_id, outcome.status)
        return outcome

    def _fault_summary(self, incident_id: str) -> dict[str, Any]:
        """Per-fault outcome in the final decision (empty for ordinary single-fault incidents)."""
        incident = self._repo.get(incident_id)
        if incident is None or not incident.faults:
            return {}
        return {
            "recovery_state": incident.recovery_state,
            "faults": [
                {"fault_id": f.fault_id, "root_cause": f.root_cause, "status": f.status, "action": f.action.model_dump() if f.action else None,
                 "recovery_status": f.recovery_status, "verification_status": f.verification_status, "attempts": f.attempts}
                for f in incident.faults
            ],
        }

    def reanalyze_if_new(self, incident_id: str) -> bool:
        """Monitoring still sees failures after the analysis: analyse again (bounded by ``analysis.max_reanalysis``).

        Two reasons: more services started failing, or the incident was declared recovered and, once the metric window has had
        time to forget the old errors, it is failing again (a second, masked cause). Anything else was already investigated.
        """
        if incident_id in self._active:
            return False
        incident, system = self._system(incident_id)
        if incident is None or system is None or incident.status != "open" or not system.analysis.multi_fault:
            return False
        decisions = self._repo.list_decisions(incident_id)
        finals = [d for d in decisions if d.agent == "orchestrator"]
        if not finals or len(finals) > system.analysis.max_reanalysis:
            return False  # never analysed yet (the normal path handles it) or the bound is used up
        # services already analysed; a diagnosis that ended "nothing measurable" also counts, or the same empty analysis would be repeated
        seen = {s for d in decisions if d.agent == "diagnosis" and (d.status == "ok" or d.output.get("retryable") is False) for s in d.input_summary.get("affected_services", [])}
        new = set(incident.affected_services) - seen
        persisting = False
        last = finals[-1]
        if last.output.get("result") == "recovered":
            wait = 10.0 + (system.monitoring.interval_s if system.monitoring else 10.0)
            if system.monitoring is not None and system.monitoring.window[:-1].isdigit():
                wait += float(system.monitoring.window[:-1]) * {"s": 1, "m": 60, "h": 3600}[system.monitoring.window[-1]]
            persisting = (datetime.now(timezone.utc) - datetime.fromisoformat(last.created_at)).total_seconds() > wait
        if not new and not persisting:
            return False
        if not incident.faults:  # the first analysis saw one cause: keep it as fault F1, so a second one shows up as such
            first = next((d for d in decisions if d.agent == "diagnosis" and d.status == "ok" and d.output.get("candidates")), None)
            if first is not None:
                done = last.output.get("result") == "recovered"
                self._repo.set_faults(
                    incident_id,
                    [FaultState(
                        fault_id="F1", root_cause=str(first.output["candidates"][0]["service"]),
                        affected_services=sorted(seen), evidence_ids=list(first.output["candidates"][0].get("evidence_ids", []))[:8],
                        status="recovered" if done else "detected", action=incident.proposed_action,
                        safety_decision=incident.safety_decision, recovery_status=incident.recovery_status,
                        verification_status="passed" if incident.verification_status == "passed" else incident.verification_status,
                        notes=["seeded from the first analysis, when only one cause was visible"],
                    )],
                    _now(),
                )
        log.info("%s: failures persist/new after the analysis (new services %s, persisting %s): analysing again", incident_id, sorted(new), persisting)
        self.schedule(incident_id)
        return True

    def _remember(self, incident_id: str, system: Any, status: str) -> None:
        """Store what happened (successes, failures, wrong diagnoses). Memory trouble never affects the incident."""
        if self._memory is None:
            return
        try:
            incident = self._repo.get(incident_id)
            if incident is not None:
                self._memory.save(build_record(system, incident, self._repo.list_decisions(incident_id), status, _now()))
        except Exception:  # noqa: BLE001
            log.exception("%s: could not write incident memory", incident_id)

    def _recovery_report(self, incident_id: str, result: str, round_: int) -> dict[str, Any] | None:
        """Risk before and after: what was judged, who approved, what ran, and whether the system is verified healthy."""
        current = [d for d in self._repo.list_decisions(incident_id) if d.round == round_]

        def last(agent: str):  # type: ignore[no-untyped-def]
            runs = [d for d in current if d.agent == agent]
            return runs[-1] if runs else None

        safety, approval, recovery, verification = last("safety"), last("approval"), last("recovery"), last("verification")
        risk = (safety.output.get("risk") if safety else None) or None
        if risk is None and recovery is None:
            return None
        executed = recovery is not None and recovery.status == "ok"
        verified = bool(verification and verification.output.get("verified")) if executed else None
        return {
            "risk_before": {k: risk[k] for k in ("level", "points", "decision", "expected_impact")} if risk else None,
            "approval": {k: approval.output.get(k) for k in ("decision", "approval_id", "decided_by")} if approval else None,
            "action_executed": executed,
            "verified_healthy": verified,
            "risk_after": (
                "no action was taken" if not executed
                else "resolved: the system was verified healthy" if verified
                else "unresolved: the action ran but the system is NOT verified healthy"
            ),
            "result": result,
        }

    def schedule(self, incident_id: str) -> None:
        """Start the analysis in the background (called when Monitoring opens an incident), within the admission limits: what does not fit waits, with a recorded reason."""
        if incident_id in self._active:
            return
        incident, _ = self._system(incident_id)
        system_id = incident.system_id if incident else "?"
        ok, why = self._rel.admission.admit(incident_id, system_id)
        if not ok:
            log.info("%s: analysis not started now: %s", incident_id, why)
            return
        self._start(incident_id)

    def _start(self, incident_id: str) -> None:
        self._active.add(incident_id)
        task = asyncio.create_task(self._run_background(incident_id), name=f"analysis-{incident_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def drain_deferred(self) -> int:
        """Start the waiting analyses that fit now (fairly across systems); sweep incidents whose admission was rejected because the waiting list was full."""
        started = 0
        adm = self._rel.admission
        while (nxt := adm.next_ready()) is not None:
            incident_id, system_id = nxt
            if incident_id in self._active:
                adm.deferred.pop(incident_id, None)
                continue
            ok, _ = adm.admit(incident_id, system_id)
            if not ok:
                break
            self._start(incident_id)
            started += 1
        if adm.sweep_needed and len(adm.deferred) < adm.cfg.max_queue:
            adm.sweep_needed = False
            for incident in self._repo.open_incidents_without_decisions():
                if incident.incident_id not in self._active and incident.incident_id not in adm.deferred:
                    self.schedule(incident.incident_id)
        return started

    def cancel_analysis(self, incident_id: str) -> bool:
        """Cancel the analysis task of one incident (the watchdog's safe stop). The crash-proof path marks the run interrupted and resumes it."""
        for task in list(self._tasks):
            if task.get_name() == f"analysis-{incident_id}" and not task.done():
                task.cancel()
                return True
        return False

    async def _run_background(self, incident_id: str) -> None:
        try:
            await self.analyze(incident_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("%s: analysis crashed", incident_id)
        finally:
            self._active.discard(incident_id)
            self._rel.admission.release(incident_id)
            PROGRESS.forget(incident_id)
        try:
            self.drain_deferred()
            self.reanalyze_if_new(incident_id)  # something new may have failed while we were busy
        except Exception:  # noqa: BLE001
            log.exception("%s: re-analysis check failed", incident_id)

    def resume_pending(self) -> None:
        """After a restart: analyze open incidents that were never analyzed, and resume the runs that were cut off (once their lease ran out)."""
        for incident in self._repo.open_incidents_without_decisions():
            self.schedule(incident.incident_id)
        self.resume_interrupted()

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
