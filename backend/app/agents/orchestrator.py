"""LangGraph Orchestrator: runs Diagnosis -> Planning for an incident and records every step.

    START -> diagnosis -> planning -> END
                 ^  |         ^  |
                 +--+ retry   +--+ retry   (at most ``analysis.max_analysis_attempts`` per agent)

Phase 4 plugs in after ``planning`` (see ``_after_planning``): safety -> recovery -> verification.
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
from app.database.incidents import IncidentRepository
from app.llm.base import LLMProvider
from app.schemas.analysis import Evidence
from app.schemas.incident import RootCauseCandidate

log = logging.getLogger("faultproof.orchestrator")


class AnalysisState(TypedDict, total=False):
    incident_id: str
    diagnosis_attempts: int
    diagnosis_ok: bool
    planning_attempts: int
    planning_ok: bool
    evidence: list[dict[str, Any]]


@dataclass
class AnalysisOutcome:
    incident_id: str
    status: str  # "completed" | "failed"
    failed_stage: str | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Orchestrator:
    def __init__(
        self, registry: SystemRegistry, http: httpx.AsyncClient, repo: IncidentRepository, llm: LLMProvider
    ) -> None:
        self._registry = registry
        self._http = http
        self._repo = repo
        self._llm = llm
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
        g.add_conditional_edges("planning", self._after_planning, ["planning", END])
        return g.compile()

    def _max_attempts(self, incident_id: str) -> int:
        incident = self._repo.get(incident_id)
        system = self._registry.get(incident.system_id) if incident else None
        return system.analysis.max_analysis_attempts if system else 1

    def _after_diagnosis(self, state: AnalysisState) -> str:
        if state.get("diagnosis_ok"):
            return "planning"
        if state.get("diagnosis_attempts", 0) < self._max_attempts(state["incident_id"]):
            return "diagnosis"
        return END

    def _after_planning(self, state: AnalysisState) -> str:
        if state.get("planning_ok"):
            # Phase 4: continue to the Safety Agent here (safety -> recovery -> verification).
            return END
        if state.get("planning_attempts", 0) < self._max_attempts(state["incident_id"]):
            return "planning"
        return END

    async def _diagnosis_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        attempt = state.get("diagnosis_attempts", 0) + 1
        incident = self._repo.get(incident_id)
        agent = DiagnosisAgent(self._registry.get(incident.system_id), self._http, self._llm)  # type: ignore[union-attr, arg-type]
        try:
            run = await agent.run(incident)  # type: ignore[arg-type]
        except AgentRunError as exc:
            self._repo.add_decision(
                incident_id, "diagnosis", attempt, exc.status, exc.input_summary, {"error": exc.message}, _now()
            )
            log.warning("%s: diagnosis attempt %d failed (%s): %s", incident_id, attempt, exc.status, exc.message)
            return {"diagnosis_attempts": attempt, "diagnosis_ok": False}
        except Exception as exc:  # noqa: BLE001 - never lose an attempt silently
            self._repo.add_decision(incident_id, "diagnosis", attempt, "error", {}, {"error": repr(exc)}, _now())
            log.exception("%s: diagnosis attempt %d crashed", incident_id, attempt)
            return {"diagnosis_attempts": attempt, "diagnosis_ok": False}

        now = _now()
        self._repo.add_decision(
            incident_id, "diagnosis", attempt, "ok", run.input_summary, run.result.model_dump(), now
        )
        self._repo.set_root_causes(
            incident_id,
            [RootCauseCandidate(service=c.service, reason=c.reason, evidence_ids=c.evidence_ids) for c in run.result.candidates],
            now,
        )
        return {
            "diagnosis_attempts": attempt,
            "diagnosis_ok": True,
            "evidence": [e.model_dump() for e in run.evidence],
        }

    async def _planning_node(self, state: AnalysisState) -> AnalysisState:
        incident_id = state["incident_id"]
        attempt = state.get("planning_attempts", 0) + 1
        incident = self._repo.get(incident_id)  # re-read: it now carries the diagnosis
        agent = PlanningAgent(self._registry.get(incident.system_id), self._llm)  # type: ignore[union-attr, arg-type]
        evidence = [Evidence.model_validate(e) for e in state.get("evidence", [])]
        try:
            run = await agent.run(incident, evidence)  # type: ignore[arg-type]
        except AgentRunError as exc:
            self._repo.add_decision(
                incident_id, "planning", attempt, exc.status, exc.input_summary, {"error": exc.message}, _now()
            )
            log.warning("%s: planning attempt %d failed (%s): %s", incident_id, attempt, exc.status, exc.message)
            return {"planning_attempts": attempt, "planning_ok": False}
        except Exception as exc:  # noqa: BLE001
            self._repo.add_decision(incident_id, "planning", attempt, "error", {}, {"error": repr(exc)}, _now())
            log.exception("%s: planning attempt %d crashed", incident_id, attempt)
            return {"planning_attempts": attempt, "planning_ok": False}

        now = _now()
        self._repo.add_decision(
            incident_id,
            "planning",
            attempt,
            "ok",
            run.input_summary,
            {"options": run.options, "proposed_action": run.proposed_action.model_dump()},
            now,
        )
        self._repo.set_proposed_action(incident_id, run.proposed_action, now)
        return {"planning_attempts": attempt, "planning_ok": True}

    # --- running -------------------------------------------------------------------------

    async def analyze(self, incident_id: str) -> AnalysisOutcome:
        incident = self._repo.get(incident_id)
        if incident is None or self._registry.get(incident.system_id) is None:
            raise ValueError(f"cannot analyze unknown incident/system for {incident_id}")
        final = await self._graph.ainvoke({"incident_id": incident_id})

        if final.get("planning_ok"):
            outcome = AnalysisOutcome(incident_id, "completed")
        else:
            outcome = AnalysisOutcome(incident_id, "failed", "planning" if final.get("diagnosis_ok") else "diagnosis")
        self._repo.add_decision(
            incident_id,
            "orchestrator",
            1,
            "ok" if outcome.status == "completed" else "error",
            {"max_analysis_attempts": self._max_attempts(incident_id)},
            {
                "result": outcome.status,
                "failed_stage": outcome.failed_stage,
                "diagnosis_attempts": final.get("diagnosis_attempts", 0),
                "planning_attempts": final.get("planning_attempts", 0),
            },
            _now(),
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
