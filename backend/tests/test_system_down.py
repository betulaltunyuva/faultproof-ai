"""A whole system (or most of it) is down: found by the acceptance suite, when a demo system's containers were stopped.

Before: Diagnosis only looked at the deepest common dependency; when that had no evidence (only "worker is not running" was
measurable), the mock returned no candidate, the output was invalid, and the analysis was retried and re-analysed six times.
"""

from __future__ import annotations

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.agents.runtime_evidence import container_evidence, with_dependencies
from app.database.incidents import IncidentRepository
from app.llm import MockProvider
from app.schemas.system import SystemConfig
from app.tools.executor_client import ContainerInfo
from tests.test_analysis_agents import SYSTEM, ScriptedLLM

MULTI = SystemConfig.model_validate({**SYSTEM.model_dump(mode="json"), "analysis": {**SYSTEM.analysis.model_dump(mode="json"), "multi_fault": True, "max_reanalysis": 2}})


class Containers:
    """Read-only container answers, as the recovery executor gives them."""

    def __init__(self, **state: str) -> None:
        self.state = state  # container -> "running" | "stopped" | "missing"
        self.asked: list[str] = []

    async def container_info(self, name: str) -> ContainerInfo:
        self.asked.append(name)
        s = self.state.get(name, "running")
        return ContainerInfo(name=name, exists=s != "missing", managed=True, in_allow_list=True,
                             running=None if s == "missing" else s == "running", exit_code=None if s != "stopped" else 255)


class Incident:
    def __init__(self, *affected: str) -> None:
        self.incident_id, self.affected_services = "INC-001", list(affected)


def test_dependencies_are_followed_transitively_in_a_stable_order() -> None:
    assert with_dependencies(SYSTEM, ["api"]) == ["api", "worker", "db"]
    assert with_dependencies(SYSTEM, ["worker", "api"]) == ["worker", "api", "db"]


@pytest.mark.anyio
async def test_stopped_and_missing_containers_are_evidence_and_running_ones_are_not() -> None:
    executor = Containers(**{"fake-worker": "stopped", "fake-db": "missing"})
    notes: list[str] = []
    out = await container_evidence(SYSTEM, executor, Incident("api"), notes)  # type: ignore[arg-type]
    assert executor.asked == ["fake-api", "fake-worker", "fake-db"]  # the dependencies of the failing service are checked too
    by_id = {e.id: e for e in out}
    assert set(by_id) == {"container:worker:not_running", "container:db:missing"}
    assert "255" in by_id["container:worker:not_running"].summary
    assert "cannot bring it back" in by_id["container:db:missing"].summary
    assert all(e.kind == "container" and e.refers_to == [e.service] for e in out) and not notes


def test_the_mock_ranks_the_services_the_evidence_is_about_when_the_deepest_dependency_has_none() -> None:
    payload = {
        "dependency_analysis": {"affected_services": ["api", "worker"], "origin_candidates": ["db"], "dependents": {"db": ["worker"], "worker": ["api"]}},
        "evidence": [
            {"id": "metric:worker:down", "kind": "metric", "service": "worker", "refers_to": ["worker"], "summary": "worker is not running"},
            {"id": "metric:api:down", "kind": "metric", "service": "api", "refers_to": ["api"], "summary": "api health fails"},
        ],
    }
    result = MockProvider._diagnosis(payload)
    assert [c["service"] for c in result["candidates"]] == ["worker", "api"]
    # with evidence about the deepest dependency, only that one is ranked (unchanged behaviour)
    payload["evidence"].append({"id": "container:db:not_running", "kind": "container", "service": "db", "refers_to": ["db"], "summary": "db stopped"})
    assert [c["service"] for c in MockProvider._diagnosis(payload)["candidates"]] == ["db"]


def unreachable(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503)


@pytest.mark.anyio
async def test_with_nothing_measurable_the_model_is_not_asked_and_there_is_no_retry_and_no_reanalysis_loop(tmp_path) -> None:  # type: ignore[no-untyped-def]
    repo = IncidentRepository(tmp_path / "t.db")
    incident = repo.create("fake", ["api", "worker"], ["api: health check fails", "worker: health check fails"], "2026-01-01T00:00:00.000+00:00")
    llm = ScriptedLLM()
    orch = Orchestrator(SystemRegistry({"fake": MULTI}), httpx.AsyncClient(transport=httpx.MockTransport(unreachable)), repo, llm)

    outcome = await orch.analyze(incident.incident_id)

    assert (outcome.status, outcome.failed_stage) == ("needs_attention", "diagnosis")
    assert "diagnosis" not in llm.calls  # nothing to rank: the model is never asked to invent a cause
    decisions = repo.list_decisions(incident.incident_id)
    assert [(d.agent, d.status) for d in decisions] == [("diagnosis", "error"), ("orchestrator", "ok")]  # one attempt, not max_analysis_attempts
    assert decisions[0].output["retryable"] is False and "no evidence could be collected" in decisions[0].output["error"]
    assert decisions[1].output["result"] == "needs_attention"
    assert orch.reanalyze_if_new(incident.incident_id) is False  # the same empty analysis is not repeated
