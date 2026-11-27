"""LLM layer, Diagnosis, Planning and Orchestrator with a mock LLM and mocked HTTP (no Docker)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.base import AgentRunError
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.monitoring_agent import MonitoringAgent
from app.agents.orchestrator import Orchestrator
from app.agents.planning_agent import PlanningAgent
from app.database.incidents import IncidentRepository
from app.llm import LLMError, LLMInvalidOutput, MockProvider, create_provider, parse_structured
from app.main import create_app
from app.schemas.analysis import DiagnosisResult, Evidence
from app.schemas.system import SystemConfig
from tests.test_monitoring_agent import FakeWorld
from tests.test_monitoring_agent import SYSTEM as MONITORED_SYSTEM

SYSTEM = SystemConfig.model_validate(
    {
        "system_id": "fake",
        "name": "Fake",
        "prometheus_url": "http://prom.test",
        "monitoring": {"window": "30s"},
        "analysis": {"max_analysis_attempts": 2, "log_limit_per_service": 10},
        "services": [
            {"id": "api", "container": "fake-api", "health_url": "http://api.test/health",
             "logs_url": "http://api.test/logs", "dependencies": ["worker"], "allowed_actions": ["restart"]},
            {"id": "worker", "container": "fake-worker", "health_url": "http://worker.test/health",
             "logs_url": "http://worker.test/logs", "dependencies": ["db"], "allowed_actions": ["restart"]},
            {"id": "db", "kind": "datastore", "container": "fake-db", "allowed_actions": ["restart"]},
        ],
        "verification": {"endpoint": "http://api.test/check"},
    }
)

LOGS = {
    "api": [
        {"id": "api-LOG-4", "level": "ERROR", "event": "upstream_error", "dependency": "worker", "upstream_status": 503},
    ],
    "worker": [
        {"id": "worker-LOG-7", "level": "ERROR", "event": "db_error", "dependency": "db", "error": "connection refused"},
        {"id": "worker-LOG-9", "level": "ERROR", "event": "health_check_failed", "dependency": "db"},
    ],
}


class World:
    """Fake Prometheus + logs endpoints for the db-is-down scenario."""

    def __init__(self) -> None:
        self.prom = FakeWorld()
        self.prom.requests = {"api": 100.0, "worker": 100.0}
        self.prom.errors = {"api": 90.0, "worker": 100.0}
        self.prom.deps_down = [("worker", "db")]
        self.logs_down = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "prom.test":
            return self.prom._prometheus(request.url.params["query"])
        if request.url.path == "/logs":
            if self.logs_down:
                return httpx.Response(500)
            service = request.url.host.split(".")[0]
            records = [{"service": service, "ts": "t", **r} for r in LOGS[service]]
            return httpx.Response(200, json={"service": service, "records": records})
        return httpx.Response(200)


class ScriptedLLM(MockProvider):
    """Mock LLM whose first answers per task can be replaced (None = behave like the mock)."""

    def __init__(self, **scripts: list[str | None]) -> None:
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.calls: dict[str, int] = {}

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        self.calls[task] = self.calls.get(task, 0) + 1
        script = self.scripts.get(task, [])
        if script:
            forced = script.pop(0)
            if forced is not None:
                return forced
        return await super().complete(task, instructions, payload)


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def http(world: World) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(world.handler))


@pytest.fixture
def repo(tmp_path) -> IncidentRepository:  # type: ignore[no-untyped-def]
    return IncidentRepository(tmp_path / "t.db")


@pytest.fixture
def incident(repo):  # type: ignore[no-untyped-def]
    return repo.create(
        "fake", ["api", "worker"], ["api: 5xx error rate 90%", "worker: dependency 'db' unreachable"], "2026-01-01T00:00:00.000+00:00"
    )


def make_orchestrator(http, repo, llm) -> Orchestrator:  # type: ignore[no-untyped-def]
    return Orchestrator(SystemRegistry({"fake": SYSTEM}), http, repo, llm)


# --- LLM layer ------------------------------------------------------------------------------


def test_parse_structured_accepts_json_and_fenced_json() -> None:
    raw = {"candidates": [{"service": "db", "reason": "r", "evidence_ids": ["x"], "confidence": 0.5}]}
    assert parse_structured(json.dumps(raw), DiagnosisResult).candidates[0].service == "db"
    assert parse_structured("```json\n" + json.dumps(raw) + "\n```", DiagnosisResult).uncertainties == []


@pytest.mark.parametrize(
    "raw",
    [
        "not json at all",
        "[]",
        json.dumps({"candidates": []}),  # no candidate
        json.dumps({"candidates": [{"service": "db", "reason": "r", "evidence_ids": [], "confidence": 0.5}]}),
        json.dumps({"candidates": [{"service": "db", "reason": "r", "evidence_ids": ["x"], "confidence": 7}]}),
    ],
)
def test_parse_structured_rejects_invalid_or_incomplete_output(raw: str) -> None:
    with pytest.raises(LLMInvalidOutput):
        parse_structured(raw, DiagnosisResult)


def test_create_provider() -> None:
    assert isinstance(create_provider("mock"), MockProvider)
    with pytest.raises(LLMError):
        create_provider("something-else", api_key="secret-key")


@pytest.mark.anyio
async def test_mock_provider_is_deterministic() -> None:
    payload = {
        "dependency_analysis": {
            "affected_services": ["a"], "origin_candidates": ["a"], "dependents": {"a": []},
        },
        "evidence": [{"id": "a-LOG-1", "kind": "log", "refers_to": ["a"], "summary": "x"}],
    }
    mock = MockProvider()
    assert await mock.complete("diagnosis", "", payload) == await mock.complete("diagnosis", "", payload)


# --- Diagnosis ------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_diagnosis_ranks_multiple_candidates_with_collected_evidence(http, incident) -> None:  # type: ignore[no-untyped-def]
    run = await DiagnosisAgent(SYSTEM, http, MockProvider()).run(incident)
    collected = {e["id"] for e in run.input_summary["evidence"]}

    assert [c.service for c in run.result.candidates] == ["db", "worker"]
    for cand in run.result.candidates:
        assert cand.evidence_ids, "every candidate needs evidence"
        assert set(cand.evidence_ids) <= collected
    assert "worker-LOG-7" in run.result.candidates[0].evidence_ids
    assert "metric:worker:dependency_up:db" in run.result.candidates[0].evidence_ids  # logs and metrics both cited
    assert "metric:worker:dependency_up:db" in collected
    assert run.result.candidates[0].confidence > run.result.candidates[1].confidence
    assert any("No logs available for 'db'" in u for u in run.result.uncertainties)


@pytest.mark.anyio
async def test_diagnosis_rejects_invented_evidence(http, incident) -> None:  # type: ignore[no-untyped-def]
    fake = json.dumps(
        {"candidates": [{"service": "db", "reason": "r", "evidence_ids": ["db-LOG-999"], "confidence": 0.9}]}
    )
    with pytest.raises(AgentRunError) as err:
        await DiagnosisAgent(SYSTEM, http, ScriptedLLM(diagnosis=[fake])).run(incident)
    assert err.value.status == "invalid_output"
    assert "db-LOG-999" in err.value.message
    assert err.value.input_summary["evidence"]  # the attempt can still be recorded with its input


@pytest.mark.anyio
async def test_diagnosis_rejects_unparseable_output(http, incident) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(AgentRunError) as err:
        await DiagnosisAgent(SYSTEM, http, ScriptedLLM(diagnosis=["I think it is the database."])).run(incident)
    assert err.value.status == "invalid_output"


@pytest.mark.anyio
async def test_diagnosis_survives_unreadable_logs(http, world, incident) -> None:  # type: ignore[no-untyped-def]
    world.logs_down = True
    run = await DiagnosisAgent(SYSTEM, http, MockProvider()).run(incident)
    assert all(e["kind"] == "metric" for e in run.input_summary["evidence"])
    assert any("logs of 'api' could not be read" in n for n in run.input_summary["collection_notes"])
    assert run.result.candidates[0].service == "db"  # still found through the metric evidence


# --- Planning -------------------------------------------------------------------------------


async def diagnosed(http, repo, incident) -> tuple[Any, list[Evidence]]:  # type: ignore[no-untyped-def]
    from app.schemas.incident import RootCauseCandidate

    run = await DiagnosisAgent(SYSTEM, http, MockProvider()).run(incident)
    repo.set_root_causes(
        incident.incident_id,
        [RootCauseCandidate(service=c.service, reason=c.reason, evidence_ids=c.evidence_ids) for c in run.result.candidates],
        "now",
    )
    return repo.get(incident.incident_id), run.evidence


@pytest.mark.anyio
async def test_planning_proposes_restart_and_records_allowed_flag(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    updated, evidence = await diagnosed(http, repo, incident)
    run = await PlanningAgent(SYSTEM, MockProvider()).run(updated, evidence)

    assert run.proposed_action.model_dump() == {"type": "restart", "target": "fake-db"}
    assert [(o["type"], o["allowed_by_system"]) for o in run.options] == [("restart", True), ("no_action", None)]


@pytest.mark.anyio
async def test_planning_records_but_does_not_judge_disallowed_action(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    updated, evidence = await diagnosed(http, repo, incident)
    llm = ScriptedLLM(planning=[json.dumps({"options": [{"type": "rollback_config", "target": "fake-db", "rationale": "undo"}]})])
    run = await PlanningAgent(SYSTEM, llm).run(updated, evidence)
    assert run.options[0]["allowed_by_system"] is False  # recorded, not decided
    assert run.proposed_action.type == "rollback_config"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "option",
    [
        {"type": "restart", "target": "no-such-container", "rationale": "x"},
        {"type": "no_action", "target": "fake-db", "rationale": "x"},
        {"type": "delete_everything", "target": "fake-db", "rationale": "x"},
    ],
)
async def test_planning_rejects_invalid_options(http, repo, incident, option) -> None:  # type: ignore[no-untyped-def]
    updated, evidence = await diagnosed(http, repo, incident)
    with pytest.raises(AgentRunError) as err:
        await PlanningAgent(SYSTEM, ScriptedLLM(planning=[json.dumps({"options": [option]})])).run(updated, evidence)
    assert err.value.status == "invalid_output"


# --- Orchestrator ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_orchestrator_runs_diagnosis_then_planning_and_records_everything(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    outcome = await make_orchestrator(http, repo, MockProvider()).analyze(incident.incident_id)
    assert outcome.status == "completed"

    stored = repo.get(incident.incident_id)
    assert stored is not None
    assert [c.service for c in stored.root_cause_candidates] == ["db", "worker"]
    assert stored.proposed_action is not None and stored.proposed_action.model_dump() == {"type": "restart", "target": "fake-db"}
    assert stored.safety_decision == "pending" and stored.recovery_status == "not_started"

    decisions = repo.list_decisions(incident.incident_id)
    assert [(d.agent, d.status) for d in decisions] == [("diagnosis", "ok"), ("planning", "ok"), ("orchestrator", "ok")]
    assert all(d.created_at and d.input_summary for d in decisions)
    assert decisions[1].output["proposed_action"] == {"type": "restart", "target": "fake-db"}


@pytest.mark.anyio
async def test_orchestrator_retries_after_invalid_output(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(diagnosis=["garbage"])
    outcome = await make_orchestrator(http, repo, llm).analyze(incident.incident_id)
    assert outcome.status == "completed"
    assert [(d.agent, d.attempt, d.status) for d in repo.list_decisions(incident.incident_id)] == [
        ("diagnosis", 1, "invalid_output"),
        ("diagnosis", 2, "ok"),
        ("planning", 1, "ok"),
        ("orchestrator", 1, "ok"),
    ]


@pytest.mark.anyio
async def test_orchestrator_stops_after_max_attempts_and_passes_nothing_on(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(diagnosis=["garbage"] * 10)
    outcome = await make_orchestrator(http, repo, llm).analyze(incident.incident_id)

    assert (outcome.status, outcome.failed_stage) == ("failed", "diagnosis")
    assert llm.calls["diagnosis"] == SYSTEM.analysis.max_analysis_attempts  # no endless loop
    assert "planning" not in llm.calls  # invalid output never reaches the next agent
    stored = repo.get(incident.incident_id)
    assert stored is not None and stored.root_cause_candidates == [] and stored.proposed_action is None
    assert [d.agent for d in repo.list_decisions(incident.incident_id)] == ["diagnosis", "diagnosis", "orchestrator"]


@pytest.mark.anyio
async def test_orchestrator_planning_failure_keeps_diagnosis(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=["garbage"] * 10)
    outcome = await make_orchestrator(http, repo, llm).analyze(incident.incident_id)
    assert (outcome.status, outcome.failed_stage) == ("failed", "planning")
    assert llm.calls["planning"] == SYSTEM.analysis.max_analysis_attempts
    stored = repo.get(incident.incident_id)
    assert stored is not None and len(stored.root_cause_candidates) == 2 and stored.proposed_action is None


@pytest.mark.anyio
async def test_monitoring_loop_reports_opened_incident_exactly_once(world, repo) -> None:  # type: ignore[no-untyped-def]
    opened: list[str] = []
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.prom.handler))
    agent = MonitoringAgent(MONITORED_SYSTEM, http, repo, on_incident_opened=opened.append)
    world.prom.break_worker()
    task = asyncio.create_task(agent.run_forever())  # interval_s is 1 in this system
    try:
        for _ in range(60):
            if opened:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.5)  # keep running: further cycles only update the incident
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert opened == ["INC-001"]


# --- API ------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_api_exposes_analysis_and_decisions(http, repo, incident) -> None:  # type: ignore[no-untyped-def]
    await make_orchestrator(http, repo, MockProvider()).analyze(incident.incident_id)
    app = create_app(registry=SystemRegistry({"fake": SYSTEM}), http=http, incidents=repo)
    with TestClient(app) as client:
        body = client.get(f"/api/incidents/{incident.incident_id}").json()
        assert body["root_cause_candidates"][0]["service"] == "db"
        assert body["root_cause_candidates"][0]["evidence_ids"]
        assert body["proposed_action"] == {"type": "restart", "target": "fake-db"}

        decisions = client.get(f"/api/incidents/{incident.incident_id}/decisions").json()
        assert [d["agent"] for d in decisions] == ["diagnosis", "planning", "orchestrator"]
        assert client.get("/api/incidents/INC-999/decisions").status_code == 404
