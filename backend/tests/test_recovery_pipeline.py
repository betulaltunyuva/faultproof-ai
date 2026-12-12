"""Safety, Recovery, Verification and every branch of the Orchestrator (fake Docker and HTTP, no Docker)."""

from __future__ import annotations

import json
from typing import Any, Callable

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.agents.recovery_agent import RecoveryAgent, RecoveryNotAuthorized
from app.agents.safety_agent import SafetyAgent
from app.agents.verification_agent import VerificationAgent
from app.database.incidents import IncidentRepository
from app.llm import MockProvider
from app.schemas.incident import IncidentRecord, ProposedAction, RootCauseCandidate
from app.schemas.system import SystemConfig
from app.tools.executor_client import ContainerInfo, ExecutorClient, ExecutorUnavailable
from executor.app import create_app as create_executor_app
from executor.audit import AuditLog
from executor.policy import AllowedContainer, Policy
from tests.test_analysis_agents import SYSTEM as BASE_SYSTEM
from tests.test_analysis_agents import ScriptedLLM, World
from tests.test_recovery_executor import FakeDocker
from tests.grant_helpers import signer, verifier
from app.security.gate import ActionGate

pytestmark = pytest.mark.anyio


def make_system(safety: dict | None = None, verification: dict | None = None) -> SystemConfig:
    data = BASE_SYSTEM.model_dump(mode="json")
    data["verification"].update({"settle_s": 0, "timeout_s": 0.6, "interval_s": 0.1, "required_passes": 2})
    data["verification"].update(verification or {})
    data["safety"].update(safety or {})
    return SystemConfig.model_validate(data)


def forced_plan(action: str, target: str | None) -> str:
    return json.dumps({"options": [{"type": action, "target": target, "rationale": "scripted for the test"}]})


# --- fakes ----------------------------------------------------------------------------------


class RecoverableWorld(World):
    """The db-is-down scenario; ``broken`` flips health checks and the real transaction."""

    def __init__(self) -> None:
        super().__init__()
        self.broken = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host in ("api.test", "worker.test") and path == "/health":
            return httpx.Response(503 if self.broken else 200)
        if host == "api.test" and path == "/check":
            return httpx.Response(502 if self.broken else 200)
        return super().handler(request)


class RecoveringDocker(FakeDocker):
    def __init__(self, world: RecoverableWorld) -> None:
        super().__init__()
        self.containers = {name: {"faultproof.managed": "true"} for name in ("fake-api", "fake-worker", "fake-db")}
        self.world = world
        self.heals_on = {"fake-db"}  # restarting the real culprit fixes the system

    def restart(self, container: str, timeout_s: int = 10) -> str:
        state = super().restart(container, timeout_s)
        if container in self.heals_on:
            self.world.broken = False
        return state


EXECUTOR_POLICY = Policy(
    {
        "fake-api": AllowedContainer("fake", "api", frozenset({"restart"}), None),
        "fake-worker": AllowedContainer("fake", "worker", frozenset({"restart"}), None),
        "fake-db": AllowedContainer("fake", "db", frozenset({"restart"}), None),
    }
)


class Rig:
    """Everything an Orchestrator test needs, wired together."""

    def __init__(self, tmp_path, system: SystemConfig, llm=None, docker_setup=None) -> None:  # type: ignore[no-untyped-def]
        self.world = RecoverableWorld()
        self.docker = RecoveringDocker(self.world)
        if docker_setup:
            docker_setup(self.docker)
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.world.handler))
        self.repo = IncidentRepository(tmp_path / "rig.db")
        self.audit = AuditLog(tmp_path / "audit.db")
        executor_app = create_executor_app(policy=EXECUTOR_POLICY, docker=self.docker, audit=self.audit, grants=verifier())
        self.executor = ExecutorClient(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=executor_app)), "http://executor.test"
        )
        self.incident = self.repo.create(
            "fake", ["api", "worker"], ["api: 5xx error rate 90%", "worker: dependency 'db' unreachable"], "2026-01-01T00:00:00.000+00:00"
        )
        self.llm = llm or MockProvider()
        self.system = system

    def orchestrator(self, executor: ExecutorClient | None = None) -> Orchestrator:
        return Orchestrator(SystemRegistry({"fake": self.system}), self.http, self.repo, self.llm, executor or self.executor, grant_signer=signer())

    async def run(self):  # type: ignore[no-untyped-def]
        return await self.orchestrator().analyze(self.incident.incident_id)

    def agents(self) -> list[str]:
        return [d.agent for d in self.repo.list_decisions(self.incident.incident_id)]

    def stored(self) -> IncidentRecord:
        stored = self.repo.get(self.incident.incident_id)
        assert stored is not None
        return stored

    def executor_log(self):  # type: ignore[no-untyped-def]
        return self.audit.list()


class StubExecutor:
    """Stands in for ExecutorClient in Safety unit tests."""

    def __init__(self, info: ContainerInfo | Exception) -> None:
        self.info = info

    async def container_info(self, name: str) -> ContainerInfo:
        if isinstance(self.info, Exception):
            raise self.info
        return self.info


def incident_with(action: ProposedAction | None, candidates: list[str] | None = None, evidence: bool = True) -> IncidentRecord:
    return IncidentRecord(
        incident_id="INC-001",
        system_id="fake",
        affected_services=["api", "worker"],
        root_cause_candidates=[
            RootCauseCandidate(service=s, reason="r", evidence_ids=["x-LOG-1"] if evidence else [])
            for s in (candidates if candidates is not None else ["db", "worker"])
        ],
        proposed_action=action,
        detected_at="t",
        updated_at="t",
    )


MANAGED = ContainerInfo(name="x", exists=True, managed=True, in_allow_list=True)
RESTART_DB = ProposedAction(type="restart", target="fake-db")


async def review(incident, system=None, info=MANAGED, used=0):  # type: ignore[no-untyped-def]
    return await SafetyAgent(system or make_system(), StubExecutor(info)).review(incident, used)  # type: ignore[arg-type]


def failed_rules(verdict) -> set[str]:  # type: ignore[no-untyped-def]
    return {c.rule for c in verdict.checks if not c.passed}


# --- Safety Agent ---------------------------------------------------------------------------


async def test_safety_approves_a_good_proposal_and_records_every_check() -> None:
    verdict = await review(incident_with(RESTART_DB))
    assert verdict.approved and verdict.reasons == []
    assert {c.rule for c in verdict.checks} >= {
        "action_proposed", "action_type_permitted", "target_is_known_service", "service_not_protected",
        "action_allowed_for_service", "container_managed", "evidence_present",
        "target_in_root_cause_candidates", "recovery_attempt_limit",
    }
    assert verdict.as_output()["decision"] == "approved"


@pytest.mark.parametrize(
    ("incident", "rule"),
    [
        (incident_with(None), "action_proposed"),
        (incident_with(ProposedAction(type="no_action")), "automatic_action_requested"),
        (incident_with(ProposedAction(type="restart", target="fp-prometheus")), "target_is_known_service"),
        (incident_with(ProposedAction(type="rollback_config", target="fake-db")), "action_allowed_for_service"),
        (incident_with(RESTART_DB, evidence=False), "evidence_present"),
        (incident_with(RESTART_DB, candidates=["api"]), "target_in_root_cause_candidates"),
        (incident_with(RESTART_DB, candidates=[]), "evidence_present"),
    ],
)
async def test_safety_rejects_and_names_the_reason(incident, rule) -> None:  # type: ignore[no-untyped-def]
    verdict = await review(incident)
    assert not verdict.approved
    assert rule in failed_rules(verdict)
    assert any(rule in reason for reason in verdict.reasons)
    assert verdict.as_output()["decision"] == "rejected"


async def test_safety_rejects_unmanaged_missing_and_unverifiable_containers() -> None:
    unmanaged = ContainerInfo(name="x", exists=True, managed=False, in_allow_list=True)
    missing = ContainerInfo(name="x", exists=False, managed=False, in_allow_list=True)
    for info in (unmanaged, missing, ExecutorUnavailable("down")):
        verdict = await review(incident_with(RESTART_DB), info=info)
        assert not verdict.approved and "container_managed" in failed_rules(verdict)
    assert "failing closed" in (await review(incident_with(RESTART_DB), info=ExecutorUnavailable("down"))).reasons[0]


async def test_safety_enforces_yaml_policies() -> None:
    protected = make_system(safety={"protected_services": ["db"]})
    assert "service_not_protected" in failed_rules(await review(incident_with(RESTART_DB), protected))

    restart_only = make_system(safety={"allowed_action_types": ["restart"]})
    verdict = await review(incident_with(ProposedAction(type="rollback_config", target="fake-api")), restart_only)
    assert "action_type_permitted" in failed_rules(verdict)

    limited = make_system(safety={"max_recovery_attempts": 1})
    assert (await review(incident_with(RESTART_DB), limited, used=0)).approved
    assert "recovery_attempt_limit" in failed_rules(await review(incident_with(RESTART_DB), limited, used=1))


async def test_safety_policies_can_be_switched_off_in_yaml() -> None:
    relaxed = make_system(safety={"require_managed_container": False, "require_evidence": False, "require_target_in_candidates": False})
    verdict = await review(incident_with(RESTART_DB, candidates=["api"], evidence=False), relaxed, info=ExecutorUnavailable("x"))
    assert verdict.approved
    assert not {"container_managed", "evidence_present", "target_in_root_cause_candidates"} & {c.rule for c in verdict.checks}


def test_retry_gate_follows_the_attempt_limit() -> None:
    agent = SafetyAgent(make_system(safety={"max_recovery_attempts": 2}), StubExecutor(MANAGED))  # type: ignore[arg-type]
    assert agent.may_retry(1).approved
    assert not agent.may_retry(2).approved


# --- Recovery Agent -------------------------------------------------------------------------


async def test_recovery_forwards_only_the_approved_action(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    agent = RecoveryAgent(rig.executor)

    pending = rig.incident.model_copy(update={"proposed_action": RESTART_DB})  # safety_decision is still "pending"
    with pytest.raises(RecoveryNotAuthorized):
        await agent.run(pending)
    rejected = pending.model_copy(update={"safety_decision": "rejected"})
    with pytest.raises(RecoveryNotAuthorized):
        await agent.run(rejected)
    assert rig.docker.restarted == []

    approved = pending.model_copy(update={"safety_decision": "approved"})
    ungated = await agent.run(approved)  # an approved decision alone is not enough: without the gate there is no signed grant
    assert ungated.result.status == "rejected" and "no grant" in ungated.result.detail and rig.docker.restarted == []

    gate = ActionGate(None, signer=signer())
    gate.issue("INC-001", 1, RESTART_DB, needs_human=False)
    run = await RecoveryAgent(rig.executor, gate, rig.system).run(approved)
    assert run.succeeded and rig.docker.restarted == ["fake-db"]
    assert [(r.action, r.target, r.incident_id, r.status) for r in reversed(rig.executor_log())] == [
        ("restart", "fake-db", "INC-001", "rejected"), ("restart", "fake-db", "INC-001", "executed")]


async def test_recovery_reports_an_executor_refusal(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    approved = rig.incident.model_copy(
        update={"proposed_action": ProposedAction(type="rollback_config", target="fake-db"), "safety_decision": "approved"}
    )
    run = await RecoveryAgent(rig.executor).run(approved)  # the executor's own allow-list says no
    assert not run.succeeded and run.result.status == "rejected"
    assert rig.docker.restarted == []


# --- Verification Agent ---------------------------------------------------------------------


async def test_verification_passes_only_after_consecutive_healthy_checks(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    rig.world.broken = False
    run = await VerificationAgent(rig.system, rig.http).run()
    assert run.verified and len(run.checks) == 2 and all(c["healthy"] for c in run.checks)
    assert run.checks[0]["transaction"] == {"endpoint": "http://api.test/check", "status": 200, "expected": 200, "ok": True}


async def test_verification_fails_while_the_failure_persists(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())  # still broken
    run = await VerificationAgent(rig.system, rig.http).run()
    assert not run.verified
    assert "still failing" in run.summary and "verification endpoint returned 502" in run.summary
    assert all(not c["healthy"] for c in run.checks)


async def test_verification_notices_a_late_recovery(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system(verification={"timeout_s": 3}))
    calls = 0
    original = rig.world.handler

    def recovering(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/check":
            calls += 1
            rig.world.broken = calls <= 2
        return original(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(recovering))
    assert (await VerificationAgent(rig.system, http).run()).verified


# --- Orchestrator: every branch -------------------------------------------------------------


async def test_approved_recovery_that_works_is_recorded_as_success(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    outcome = await rig.run()

    assert outcome.status == "recovered"
    assert rig.agents() == ["diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"]
    stored = rig.stored()
    assert (stored.safety_decision, stored.recovery_status, stored.verification_status) == ("approved", "executed", "passed")
    assert rig.docker.restarted == ["fake-db"]
    assert [(r.target, r.status) for r in rig.executor_log()] == [("fake-db", "executed")]

    decisions = {d.agent: d for d in rig.repo.list_decisions(rig.incident.incident_id)}
    assert decisions["safety"].output["decision"] == "approved" and decisions["safety"].output["checks"]
    assert decisions["verification"].output["verified"] is True and decisions["verification"].output["checks"]  # evidence
    assert decisions["orchestrator"].status == "ok" and decisions["orchestrator"].output["result"] == "recovered"


async def test_unsafe_proposal_is_stopped_and_nothing_is_executed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=[forced_plan("rollback_config", "fake-db")])  # fake-db only allows "restart"
    rig = Rig(tmp_path, make_system(), llm)
    outcome = await rig.run()

    assert outcome.status == "stopped_by_safety"
    assert rig.agents() == ["diagnosis", "planning", "safety", "orchestrator"]  # never reaches Recovery
    stored = rig.stored()
    assert (stored.safety_decision, stored.recovery_status, stored.verification_status) == ("rejected", "not_started", "not_started")
    safety = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "safety")
    assert safety.output["decision"] == "rejected"
    assert any("action_allowed_for_service" in r for r in safety.output["reasons"])  # the reason is recorded
    assert rig.docker.restarted == [] and rig.executor_log() == []  # the executor was never even asked


async def test_failed_verification_with_no_safe_retry_stops_and_reports(tmp_path) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=[forced_plan("restart", "fake-worker")])  # a diagnosed candidate, but not the culprit
    rig = Rig(tmp_path, make_system(safety={"max_recovery_attempts": 1}), llm)
    outcome = await rig.run()

    assert outcome.status == "verification_failed"
    assert rig.docker.restarted == ["fake-worker"]
    stored = rig.stored()
    assert (stored.safety_decision, stored.recovery_status, stored.verification_status) == ("approved", "executed", "failed")
    assert rig.agents() == ["diagnosis", "planning", "safety", "recovery", "verification", "safety", "orchestrator"]
    gate = rig.repo.list_decisions(rig.incident.incident_id)[5]
    assert gate.output["gate"] == "retry" and gate.output["decision"] == "rejected"
    final = rig.repo.list_decisions(rig.incident.incident_id)[-1]
    assert final.status == "error" and final.output["rounds"] == 1 and final.output["recovery_attempts"] == 1


async def test_failed_verification_with_a_safe_retry_starts_a_new_diagnosis_round(tmp_path) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=[forced_plan("restart", "fake-worker"), None])  # round 1 wrong, round 2 as planned
    rig = Rig(tmp_path, make_system(safety={"max_recovery_attempts": 2}), llm)
    outcome = await rig.run()

    assert outcome.status == "recovered"
    assert rig.docker.restarted == ["fake-worker", "fake-db"]
    decisions = rig.repo.list_decisions(rig.incident.incident_id)
    assert [(d.agent, d.round) for d in decisions if d.agent in ("diagnosis", "planning")] == [
        ("diagnosis", 1), ("planning", 1), ("diagnosis", 2), ("planning", 2),
    ]
    stored = rig.stored()
    assert (stored.safety_decision, stored.recovery_status, stored.verification_status) == ("approved", "executed", "passed")
    assert stored.proposed_action == ProposedAction(type="restart", target="fake-db")  # the incident shows the latest round
    assert decisions[-1].output["rounds"] == 2 and decisions[-1].output["recovery_attempts"] == 2


async def test_retries_are_bounded_by_the_recovery_attempt_limit(tmp_path) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=[forced_plan("restart", "fake-worker")] * 10)  # never fixes anything
    system = make_system(safety={"max_recovery_attempts": 2})
    system = system.model_copy(update={"strategy": system.strategy.model_copy(update={"enabled": False})})  # the attempt limit itself; strategy selection (which refuses to repeat a failed action) has its own tests
    rig = Rig(tmp_path, system, llm)
    outcome = await rig.run()

    assert outcome.status == "verification_failed"
    assert rig.docker.restarted == ["fake-worker", "fake-worker"]  # exactly two attempts, no endless loop
    assert rig.repo.count_decisions(rig.incident.incident_id, "recovery") == 2
    assert rig.repo.list_decisions(rig.incident.incident_id)[-1].output["rounds"] == 2


async def test_unreachable_executor_makes_safety_fail_closed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    dead = ExecutorClient(httpx.AsyncClient(transport=httpx.MockTransport(refuse)), "http://executor.test")
    outcome = await rig.orchestrator(dead).analyze(rig.incident.incident_id)
    assert outcome.status == "stopped_by_safety"
    assert "recovery" not in rig.agents() and rig.docker.restarted == []
    assert rig.stored().safety_decision == "rejected"


async def test_executor_can_refuse_even_an_approved_action(tmp_path) -> None:  # type: ignore[no-untyped-def]
    def unlabel(docker: RecoveringDocker) -> None:
        docker.containers["fake-db"] = {}  # the executor will not touch an unmanaged container

    system = make_system(safety={"require_managed_container": False})  # Safety is told not to check the label
    rig = Rig(tmp_path, system, docker_setup=unlabel)
    outcome = await rig.run()

    assert outcome.status == "recovery_failed"
    assert rig.agents() == ["diagnosis", "planning", "safety", "recovery", "orchestrator"]  # no verification
    stored = rig.stored()
    assert (stored.safety_decision, stored.recovery_status, stored.verification_status) == ("approved", "failed", "not_started")
    recovery = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "recovery")
    assert recovery.output["status"] == "rejected" and "not managed" in recovery.output["detail"]
    assert rig.docker.restarted == []


async def test_failed_executor_action_is_not_verified(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system(), docker_setup=lambda d: setattr(d, "status_after_restart", "exited"))
    outcome = await rig.run()
    assert outcome.status == "recovery_failed" and "verification" not in rig.agents()
    assert rig.stored().recovery_status == "failed"


async def test_without_an_executor_the_pipeline_stops_after_planning(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    orchestrator = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm)  # analysis only
    outcome = await orchestrator.analyze(rig.incident.incident_id)
    assert outcome.status == "completed"
    assert rig.agents() == ["diagnosis", "planning", "orchestrator"]
    assert rig.stored().safety_decision == "pending" and rig.docker.restarted == []


async def test_phase4_fields_and_rounds_are_visible_through_the_api(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from app.main import create_app

    rig = Rig(tmp_path, make_system())
    await rig.run()
    app = create_app(registry=SystemRegistry({"fake": rig.system}), http=rig.http, incidents=rig.repo)
    with TestClient(app) as client:
        body = client.get(f"/api/incidents/{rig.incident.incident_id}").json()
        assert (body["safety_decision"], body["recovery_status"], body["verification_status"]) == ("approved", "executed", "passed")
        decisions = client.get(f"/api/incidents/{rig.incident.incident_id}/decisions").json()
        assert [d["agent"] for d in decisions] == ["diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"]
        assert all(d["round"] == 1 for d in decisions)
