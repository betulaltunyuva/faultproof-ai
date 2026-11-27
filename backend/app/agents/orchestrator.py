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
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from app.adapters.system_registry import SystemRegistry
from app.agents.base import AgentRunError
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.planning_agent import PlanningAgent
from app.agents.recovery_agent import RecoveryAgent
from app.agents.safety_agent import SafetyAgent
from app.agents.verification_agent import VerificationAgent
from app.database.incidents import IncidentRepository
from app.llm.base import LLMProvider
from app.schemas.analysis import Evidence
from app.schemas.incident import RootCauseCandidate
from app.tools.executor_client import ExecutorClient

log = logging.getLogger("faultproof.orchestrator")

# Outcomes that are correct behaviour of the system (recorded with status "ok").
GOOD_OUTCOMES = {"completed", "recovered", "stopped_by_safety"}


class AnalysisState(TypedDict, total=False):
    incident_id: str
    round: int
    diagnosis_attempts: int
    diagnosis_ok: bool
    planning_attempts: int
    planning_ok: bool
    evidence: list[dict[str, Any]]
    safety_approved: bool
    recovery_ok: bool
    verification_ok: bool
    retry_allowed: bool
    outcome: str


@dataclass
class AnalysisOutcome:
    incident_id: str
    status: str  # completed | recovered | stopped_by_safety | recovery_failed | verification_failed | failed
    failed_stage: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Orchestrator:
    def __init__(
        self,
        registry: SystemRegistry,
        http: httpx.AsyncClient,
        repo: IncidentRepository,
        llm: LLMProvider,
        executor: ExecutorClient | None = None,
    ) -> None:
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
        g.add_node("diagnosis", self._diagnosis_node)
        g.add_node("planning", self._planning_node)
        g.add_edge(START, "diagnosis")
        g.add_conditional_edges("diagnosis", self._after_diagnosis, ["diagnosis", "planning", END])
        if self._executor is None:
            g.add_conditional_edges("planning", self._after_planning, ["planning", END])
            return g.compile()

        g.add_node("safety", self._safety_node)
        g.add_node("recovery", self._recovery_node)
        g.add_node("verification", self._verification_node)
        g.add_node("retry_gate", self._retry_gate_node)
        g.add_conditional_edges("planning", self._after_planning, ["planning", "safety", END])
        g.add_conditional_edges("safety", lambda s: "recovery" if s.get("safety_approved") else END, ["recovery", END])
        g.add_conditional_edges("recovery", lambda s: "verification" if s.get("recovery_ok") else END, ["verification", END])
        g.add_conditional_edges(
            "verification", lambda s: END if s.get("verification_ok") else "retry_gate", ["retry_gate", END]
        )
        g.add_conditional_edges(
            "retry_gate", lambda s: "diagnosis" if s.get("retry_allowed") else END, ["diagnosis", END]
        )
        return g.compile()

    def _system(self, incident_id: str):  # type: ignore[no-untyped-def]
        incident = self._repo.get(incident_id)
        return incident, self._registry.get(incident.system_id) if incident else None

    def _max_attempts(self, incident_id: str) -> int:
        _, system = self._system(incident_id)
        return system.analysis.max_analysis_attempts if system else 1

    def _record(self, state: AnalysisState, agent: str, attempt: int, status: str, summary: dict, output: dict) -> None:
        self._repo.add_decision(
            state["incident_id"], agent, attempt, status, summary, output, _now(), round=state.get("round", 1)
        )

    def _after_diagnosis(self, state: AnalysisState) -> str:
        if state.get("diagnosis_ok"):
            return "planning"
        if state.get("diagnosis_attempts", 0) < self._max_attempts(state["incident_id"]):
            return "diagnosis"
        return END

    def _after_planning(self, state: AnalysisState) -> str:
        if state.get("planning_ok"):
            return "safety" if self._executor is not None else END
        if state.get("planning_attempts", 0) < self._max_attempts(state["incident_id"]):
            return "planning"
        return END

    # --- nodes ---------------------------------------------------------------------------

    async def _diagnosis_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        attempt = state.get("diagnosis_attempts", 0) + 1
        incident, system = self._system(incident_id)
        agent = DiagnosisAgent(system, self._http, self._llm)  # type: ignore[arg-type]
        try:
            run = await agent.run(incident)  # type: ignore[arg-type]
        except AgentRunError as exc:
            self._record(state, "diagnosis", attempt, exc.status, exc.input_summary, {"error": exc.message})
            log.warning("%s: diagnosis attempt %d failed (%s): %s", incident_id, attempt, exc.status, exc.message)
            return {"diagnosis_attempts": attempt, "diagnosis_ok": False}
        except Exception as exc:  # noqa: BLE001 - never lose an attempt silently
            self._record(state, "diagnosis", attempt, "error", {}, {"error": repr(exc)})
            log.exception("%s: diagnosis attempt %d crashed", incident_id, attempt)
            return {"diagnosis_attempts": attempt, "diagnosis_ok": False}

        self._record(state, "diagnosis", attempt, "ok", run.input_summary, run.result.model_dump())
        self._repo.set_root_causes(
            incident_id,
            [RootCauseCandidate(service=c.service, reason=c.reason, evidence_ids=c.evidence_ids) for c in run.result.candidates],
            _now(),
        )
        return {
            "diagnosis_attempts": attempt,
            "diagnosis_ok": True,
            "evidence": [e.model_dump() for e in run.evidence],
        }

    async def _planning_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        attempt = state.get("planning_attempts", 0) + 1
        incident, system = self._system(incident_id)  # re-read: it now carries the diagnosis
        agent = PlanningAgent(system, self._llm)  # type: ignore[arg-type]
        evidence = [Evidence.model_validate(e) for e in state.get("evidence", [])]
        try:
            run = await agent.run(incident, evidence)  # type: ignore[arg-type]
        except AgentRunError as exc:
            self._record(state, "planning", attempt, exc.status, exc.input_summary, {"error": exc.message})
            log.warning("%s: planning attempt %d failed (%s): %s", incident_id, attempt, exc.status, exc.message)
            return {"planning_attempts": attempt, "planning_ok": False}
        except Exception as exc:  # noqa: BLE001
            self._record(state, "planning", attempt, "error", {}, {"error": repr(exc)})
            log.exception("%s: planning attempt %d crashed", incident_id, attempt)
            return {"planning_attempts": attempt, "planning_ok": False}

        self._record(
            state,
            "planning",
            attempt,
            "ok",
            run.input_summary,
            {"options": run.options, "proposed_action": run.proposed_action.model_dump()},
        )
        self._repo.set_proposed_action(incident_id, run.proposed_action, _now())
        return {"planning_attempts": attempt, "planning_ok": True}

    async def _safety_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        incident, system = self._system(incident_id)
        used = self._repo.count_decisions(incident_id, "recovery")
        summary = {
            "proposed_action": incident.proposed_action.model_dump() if incident.proposed_action else None,  # type: ignore[union-attr]
            "recovery_attempts_used": used,
            "policy": system.safety.model_dump(),  # type: ignore[union-attr]
        }
        try:
            verdict = await SafetyAgent(system, self._executor).review(incident, used)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - an unexpected failure must never turn into an approval
            self._record(state, "safety", 1, "error", summary, {"decision": "rejected", "reasons": [repr(exc)]})
            self._repo.set_stage_status(incident_id, _now(), safety_decision="rejected")
            log.exception("%s: safety review crashed; rejecting", incident_id)
            return {"safety_approved": False, "outcome": "stopped_by_safety"}

        self._record(state, "safety", 1, "ok", summary, verdict.as_output())
        self._repo.set_stage_status(incident_id, _now(), safety_decision="approved" if verdict.approved else "rejected")
        log.info("%s: safety %s %s", incident_id, "approved" if verdict.approved else "rejected", verdict.reasons)
        if verdict.approved:
            return {"safety_approved": True}
        return {"safety_approved": False, "outcome": "stopped_by_safety"}

    async def _recovery_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        incident, _ = self._system(incident_id)
        action = incident.proposed_action  # type: ignore[union-attr]
        summary = {"action": action.model_dump() if action else None}
        self._repo.set_stage_status(incident_id, _now(), recovery_status="in_progress")
        try:
            run = await RecoveryAgent(self._executor).run(incident)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - executor unreachable, not authorized, ...
            self._record(state, "recovery", 1, "error", summary, {"error": str(exc) or repr(exc)})
            self._repo.set_stage_status(incident_id, _now(), recovery_status="failed")
            log.warning("%s: recovery failed: %s", incident_id, exc)
            return {"recovery_ok": False, "outcome": "recovery_failed"}

        self._record(state, "recovery", 1, "ok", summary, run.result.model_dump())
        self._repo.set_stage_status(incident_id, _now(), recovery_status="executed" if run.succeeded else "failed")
        log.info("%s: executor %s: %s", incident_id, run.result.status, run.result.detail)
        if run.succeeded:
            return {"recovery_ok": True}
        return {"recovery_ok": False, "outcome": "recovery_failed"}

    async def _verification_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        _, system = self._system(incident_id)
        try:
            run = await VerificationAgent(system, self._http).run()  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 - a crashed verification is a failed verification
            self._record(state, "verification", 1, "error", {}, {"verified": False, "error": repr(exc)})
            self._repo.set_stage_status(incident_id, _now(), verification_status="failed")
            return {"verification_ok": False}

        self._record(
            state,
            "verification",
            1,
            "ok",
            {"endpoint": str(system.verification.endpoint), "required_passes": system.verification.required_passes},  # type: ignore[union-attr]
            {"verified": run.verified, "summary": run.summary, "checks": run.checks},
        )
        self._repo.set_stage_status(incident_id, _now(), verification_status="passed" if run.verified else "failed")
        log.info("%s: verification %s (%s)", incident_id, "passed" if run.verified else "FAILED", run.summary)
        if run.verified:
            return {"verification_ok": True, "outcome": "recovered"}
        return {"verification_ok": False}

    async def _retry_gate_node(self, state: AnalysisState) -> AnalysisState:
        """"Is a new attempt safe?" Yes: start a new diagnosis round. No: stop and report."""
        incident_id = state["incident_id"]
        _, system = self._system(incident_id)
        used = self._repo.count_decisions(incident_id, "recovery")
        verdict = SafetyAgent(system, self._executor).may_retry(used)  # type: ignore[arg-type]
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
            return {"retry_allowed": False, "outcome": "verification_failed"}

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
        }

    # --- running -------------------------------------------------------------------------

    async def analyze(self, incident_id: str) -> AnalysisOutcome:
        incident, system = self._system(incident_id)
        if incident is None or system is None:
            raise ValueError(f"cannot analyze unknown incident/system for {incident_id}")
        final = await self._graph.ainvoke({"incident_id": incident_id, "round": 1}, {"recursion_limit": 100})

        if not final.get("diagnosis_ok"):
            outcome = AnalysisOutcome(incident_id, "failed", "diagnosis")
        elif not final.get("planning_ok"):
            outcome = AnalysisOutcome(incident_id, "failed", "planning")
        else:
            outcome = AnalysisOutcome(incident_id, final.get("outcome") or "completed")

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
            },
            _now(),
            round=final.get("round", 1),
        )
        log.info("%s: analysis %s", incident_id, outcome.status)
        return outcome

    def schedule(self, incident_id: str) -> None:
        """Start the analysis in the background (called when Monitoring opens an incident)."""
        if incident_id in self._active:
            return
        self._active.add(incident_id)
        task = asyncio.create_task(self._run_background(incident_id), name=f"analysis-{incident_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_background(self, incident_id: str) -> None:
        try:
            await self.analyze(incident_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("%s: analysis crashed", incident_id)
        finally:
            self._active.discard(incident_id)

    def resume_pending(self) -> None:
        """After a restart: analyze open incidents that were never analyzed."""
        for incident in self._repo.open_incidents_without_decisions():
            self.schedule(incident.incident_id)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
