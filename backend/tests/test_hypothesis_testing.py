"""Hypothesis testing: rival hypotheses, read-only tests, re-ranking, inconclusive results (fake HTTP, no LLM, no Docker)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.base import AgentRunError
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.orchestrator import Orchestrator
from app.database.incidents import IncidentRepository
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from tests.test_analysis_agents import SYSTEM as BASE
from tests.test_analysis_agents import ScriptedLLM, World
from tests.test_recovery_pipeline import RESTART_DB, failed_rules, incident_with, make_system, review

pytestmark = pytest.mark.anyio

_DATA = BASE.model_dump(mode="json")
TESTED = SystemConfig.model_validate({**_DATA, "analysis": {**_DATA["analysis"], "hypothesis_testing": True}})


class ProbeWorld(World):
    """Adds /health: the api answers 503, the worker 200 (its own endpoint is fine; its dependency is the problem)."""

    def __init__(self) -> None:
        super().__init__()
        self.health = {"api.test": 503, "worker.test": 200}
        self.requested: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(f"{request.method} {request.url.host}{request.url.path}")
        if request.url.path == "/health":
            return httpx.Response(self.health.get(request.url.host, 200))
        return super().handler(request)


def answer(*candidates: tuple[str, list[str], float]) -> str:
    return json.dumps(
        {"candidates": [{"service": s, "reason": "scripted", "evidence_ids": ids, "confidence": c} for s, ids, c in candidates]}
    )


def record() -> IncidentRecord:
    return IncidentRecord(
        incident_id="INC-001",
        system_id="fake",
        affected_services=["api", "worker"],
        symptoms=["api: 5xx error rate 90%", "worker: dependency 'db' unreachable"],
        detected_at="t",
        updated_at="t",
    )


async def diagnose(handler, llm: ScriptedLLM) -> Any:  # type: ignore[no-untyped-def]
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return await DiagnosisAgent(TESTED, http, llm).run(record())


WRONG_FIRST = answer(("api", ["api-LOG-4"], 0.9), ("worker", ["worker-LOG-7"], 0.5))


async def test_first_guess_is_changed_when_the_evidence_points_elsewhere() -> None:
    """The model blames the api (a victim). Rivals are weighed and tested; the db, which every caller names, wins."""
    run = await diagnose(ProbeWorld().handler, ScriptedLLM(diagnosis=[WRONG_FIRST]))
    report = run.hypothesis
    assert report is not None and report.ranking_changed
    assert report.hypotheses[0].service == "db"
    assert {"api", "worker", "db"} <= {h.service for h in report.hypotheses}  # at least two rivals weighed
    db = report.hypotheses[0]
    assert db.rank_before is None and db.rank_after == 1 and db.supporting
    assert any("no health endpoint" in m for m in db.missing_evidence)
    api = next(h for h in report.hypotheses if h.service == "api")
    assert api.rank_before == 1 and api.rank_after > 1 and api.contradicting
    assert run.result.candidates[0].service == "db"  # the stored diagnosis follows the re-ranking
    collected = {e.id for e in run.evidence}
    assert all(i in collected for c in run.result.candidates for i in c.evidence_ids)  # evidence ids stay verified
    assert "not statistical probabilities" in report.score_note
    assert "demoted" in report.verdict


async def test_read_only_tests_run_and_become_evidence() -> None:
    world = ProbeWorld()
    run = await diagnose(world.handler, ScriptedLLM(diagnosis=[WRONG_FIRST]))
    tests = run.hypothesis.tests
    assert tests and all(t.test in ("health_probe", "error_logs_probe") for t in tests)
    assert {e.id for e in run.evidence if e.kind == "probe"} == {t.evidence_id for t in tests if t.evidence_id}
    assert all(r.startswith("GET") for r in world.requested)  # nothing but reads
    assert not any("db.test" in r for r in world.requested)  # the datastore has no endpoints: it is not probed
    assert len([r for r in world.requested if r.endswith("/health")]) <= 4  # bounded


async def test_a_confirmed_first_guess_stays_first() -> None:
    llm = ScriptedLLM(diagnosis=[answer(("db", ["metric:worker:dependency_up:db"], 0.9), ("worker", ["worker-LOG-7"], 0.4))])
    run = await diagnose(ProbeWorld().handler, llm)
    assert not run.hypothesis.ranking_changed and run.result.candidates[0].service == "db"
    assert not run.hypothesis.inconclusive


async def test_unreachable_health_endpoint_is_a_finding_not_a_crash() -> None:
    world = ProbeWorld()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            raise httpx.ConnectError("refused")
        return world.handler(request)

    run = await diagnose(handler, ScriptedLLM())
    health = [t for t in run.hypothesis.tests if t.test == "health_probe"]
    assert health and all("unreachable" in t.finding for t in health)


async def test_a_test_that_cannot_run_counts_as_no_evidence() -> None:
    world = ProbeWorld()
    calls = {"logs": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/logs":
            calls["logs"] += 1
            if calls["logs"] > 2:  # the evidence collection works, the later error-log test does not
                return httpx.Response(500)
        return world.handler(request)

    run = await diagnose(handler, ScriptedLLM())
    failed = [t for t in run.hypothesis.tests if not t.ok]
    assert failed and all(t.evidence_id is None for t in failed)
    assert not any(e.id.endswith(":error_logs") and e.service in {t.service for t in failed} for e in run.evidence)
    assert any("could not run" in m for h in run.hypothesis.hypotheses for m in h.missing_evidence)


async def test_hypothesis_without_support_is_inconclusive() -> None:
    """The model names a service with weak evidence and the tests find nothing better: no automatic conclusion."""
    world = ProbeWorld()
    world.logs_down = True
    world.prom.requests, world.prom.errors, world.prom.deps_down = {}, {}, []
    world.health = {"api.test": 200, "worker.test": 200}
    # with no logs and no metrics nothing can be cited: the model's answer is rejected by the existing evidence-id check
    llm = ScriptedLLM(diagnosis=[answer(("api", ["metric:api:error_rate"], 0.9))])
    with pytest.raises(AgentRunError, match="not collected"):
        await diagnose(world.handler, llm)


async def test_weak_evidence_yields_inconclusive_and_the_orchestrator_flags_it(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ProbeWorld()
    world.prom.requests, world.prom.errors, world.prom.deps_down = {"api": 100.0}, {"api": 3.0}, []
    world.health = {"api.test": 200, "worker.test": 200}
    only_api_log = {"api": [{"id": "api-LOG-4", "level": "WARNING", "event": "slow"}], "worker": []}
    import tests.test_analysis_agents as module

    original = module.LOGS
    module.LOGS = only_api_log
    try:
        http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
        repo = IncidentRepository(tmp_path / "t.db")
        incident = repo.create("fake", ["api", "worker"], ["x"], "2026-01-01T00:00:00.000+00:00")
        llm = ScriptedLLM(diagnosis=[answer(("api", ["api-LOG-4"], 0.3))])
        await Orchestrator(SystemRegistry({"fake": TESTED}), http, repo, llm).analyze(incident.incident_id)
    finally:
        module.LOGS = original
    stored = repo.get(incident.incident_id)
    decision = next(d for d in repo.list_decisions(incident.incident_id) if d.agent == "diagnosis")
    assert decision.output["hypothesis_testing"]["inconclusive"] is True
    assert stored.diagnosis_inconclusive is True


async def test_orchestrator_records_the_hypothesis_report(tmp_path) -> None:  # type: ignore[no-untyped-def]
    http = httpx.AsyncClient(transport=httpx.MockTransport(ProbeWorld().handler))
    repo = IncidentRepository(tmp_path / "t.db")
    incident = repo.create("fake", ["api", "worker"], ["x"], "2026-01-01T00:00:00.000+00:00")
    await Orchestrator(SystemRegistry({"fake": TESTED}), http, repo, ScriptedLLM(diagnosis=[WRONG_FIRST])).analyze(incident.incident_id)
    decision = next(d for d in repo.list_decisions(incident.incident_id) if d.agent == "diagnosis")
    assert decision.output["hypothesis_testing"]["hypotheses"] and decision.output["hypothesis_testing"]["ranking_changed"]
    stored = repo.get(incident.incident_id)
    assert stored.diagnosis_inconclusive is False and stored.root_cause_candidates[0].service == "db"


def test_testing_is_off_unless_the_system_enables_it() -> None:
    assert BASE.analysis.hypothesis_testing is False and TESTED.analysis.hypothesis_testing is True
    assert make_system().analysis.hypothesis_testing is False


async def test_safety_refuses_automatic_action_on_an_inconclusive_diagnosis() -> None:
    system = make_system()
    system.analysis.hypothesis_testing = True
    conclusive = incident_with(RESTART_DB)
    assert (await review(conclusive, system)).approved
    inconclusive = conclusive.model_copy(update={"diagnosis_inconclusive": True})
    verdict = await review(inconclusive, system)
    assert not verdict.approved and "diagnosis_conclusive" in failed_rules(verdict)
    # a system that does not use hypothesis tests is unaffected
    assert "diagnosis_conclusive" not in {c.rule for c in (await review(inconclusive, make_system())).checks}


def test_old_databases_get_the_new_column_without_losing_rows(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """CREATE TABLE incidents (seq INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL UNIQUE, system_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', affected_services TEXT NOT NULL DEFAULT '[]', symptoms TEXT NOT NULL DEFAULT '[]',
        root_cause_candidates TEXT NOT NULL DEFAULT '[]', proposed_action TEXT, safety_decision TEXT NOT NULL DEFAULT 'pending',
        recovery_status TEXT NOT NULL DEFAULT 'not_started', verification_status TEXT NOT NULL DEFAULT 'not_started',
        detected_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT);
        INSERT INTO incidents (incident_id, system_id, detected_at, updated_at) VALUES ('INC-001', 'fake', 't', 't');"""
    )
    conn.commit()
    conn.close()
    stored = IncidentRepository(db).get("INC-001")
    assert stored is not None and stored.diagnosis_inconclusive is False


async def test_a_victim_whose_health_check_fails_does_not_outrank_the_failing_dependency() -> None:
    """The worker's /health is 503 only because the db is down. That must not make the worker look like the origin."""
    world = ProbeWorld()
    world.health = {"api.test": 503, "worker.test": 503}
    llm = ScriptedLLM(diagnosis=[answer(("worker", ["worker-LOG-7"], 0.9), ("db", ["metric:worker:dependency_up:db"], 0.4))])
    run = await diagnose(world.handler, llm)
    ranked = [h.service for h in run.hypothesis.hypotheses]
    assert ranked[0] == "db" and ranked.index("worker") > 0
    worker = next(h for h in run.hypothesis.hypotheses if h.service == "worker")
    assert any("victim" in c for c in worker.contradicting)
    assert worker.ranking_value is not None and worker.ranking_value < run.hypothesis.hypotheses[0].ranking_value
