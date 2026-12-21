"""Three realistic faults: a bad deploy (rollback_deployment), a connection pool that leaks and a memory leak that ends in OOMKilled.

Fake HTTP and Docker only (no Docker, no model): the mock LLM must choose the action from the evidence alone.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.hypothesis_validator import HypothesisValidator
from app.agents.orchestrator import Orchestrator
from app.agents.risk import assess_risk
from app.agents.runtime_evidence import release_evidence_for
from app.agents.safety_agent import SafetyAgent
from app.database.incidents import IncidentRepository
from app.llm import MockProvider
from app.schemas.incident import IncidentRecord, ProposedAction, RootCauseCandidate
from app.schemas.system import SystemConfig
from app.security.tools import ToolRejected, validate_tool_call
from app.tools.executor_client import ContainerInfo, ExecutorClient
from app.tools.release import parse_release
from executor.app import create_app as create_executor_app
from executor.audit import AuditLog
from executor.policy import AllowedContainer, Policy
from tests.test_analysis_agents import SYSTEM as BASE_SYSTEM
from tests.test_analysis_agents import ScriptedLLM, World
from tests.test_recovery_executor import FakeDocker
from tests.test_recovery_pipeline import MANAGED, StubExecutor, failed_rules, forced_plan
from tests.grant_helpers import GrantingClient, signer, verifier

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
DETECTED = NOW.isoformat(timespec="milliseconds")
ACTIONS = ["restart", "rollback_config", "rollback_deployment"]


def iso(offset_s: float) -> str:
    return (NOW + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")


def make_system(resources: bool = False, **safety: Any) -> SystemConfig:
    data = BASE_SYSTEM.model_dump(mode="json")
    data["verification"].update({"settle_s": 0, "timeout_s": 0.6, "interval_s": 0.1, "required_passes": 2})
    data["analysis"].update({"hypothesis_testing": True})  # like the real systems: rival hypotheses are weighed, the model's first guess is not trusted
    data["safety"].update({"allowed_action_types": ACTIONS, "max_recovery_attempts": 2, **safety})
    for svc in data["services"]:
        if svc["id"] in ("api", "worker"):
            svc["allowed_actions"] = ACTIONS
            svc["release_url"] = f"http://{svc['id']}.test/release"
            svc["base_url"] = f"http://{svc['id']}.test"
    if resources:
        data["analysis"]["resources"] = [{"id": "connection_pool", "label": "connection pool", "used": "pool_used", "limit": "pool_max", "saturation": 0.9}]
    return SystemConfig.model_validate(data)


# --- a fake world with a release endpoint, a request history and optional resource metrics ----------------------------------


class ReleaseWorld(World):
    """``api`` has releases. The bad one (1.5.0) makes the real transaction fail while /health stays 200, like a real bad deploy."""

    def __init__(self, bad: str = "1.5.0") -> None:
        super().__init__()
        self.bad = bad
        self.prom.deps_down = []
        self.prom.requests = {"api": 100.0, "worker": 100.0}
        self.prom.errors = {"api": 90.0, "worker": 0.0}
        self.api = {
            "current": bad, "previous": "1.4.0", "activated_at": iso(-30),
            "history": [
                {"version": "1.4.0", "activated_at": iso(-3600), "deactivated_at": iso(-30), "reason": "initial"},
                {"version": bad, "activated_at": iso(-30), "deactivated_at": None, "reason": "deploy"},
            ],
        }
        self.previous_requests, self.previous_errors = 500.0, 0.0  # what Prometheus says about the period 1.4.0 was active
        self.previous_windows: list[float] = []  # 5xx share of each monitoring window (with enough requests) while 1.4.0 was active
        self.rollbacks = 0
        self.pool = {"api": (0.0, 0.0), "worker": (0.0, 0.0)}  # (in use, max) exported by the services
        self.pool_exhausted = False
        self.release_reads = 0

    @property
    def broken(self) -> bool:
        return self.api["current"] == self.bad or self.pool_exhausted

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "api.test" and path == "/release":
            if request.method == "GET":
                self.release_reads += 1
                return httpx.Response(200, json={"service": "api", **self.api})
        if host == "api.test" and path == "/release/rollback":
            self.rollbacks += 1
            self.api = {**self.api, "current": self.api["previous"], "previous": self.api["current"]}
            return httpx.Response(200, json=self.api)
        if host in ("api.test", "worker.test") and path == "/chaos":
            return httpx.Response(200, json={"error_rate": 0.0, "latency_ms": 0, "leak_per_request": 0})
        if host in ("api.test", "worker.test") and path == "/health":
            return httpx.Response(503 if (self.pool_exhausted and host == "worker.test") or (host == "api.test" and self.pool_exhausted) else 200)
        if host == "api.test" and path == "/check":
            return httpx.Response(502 if self.broken else 200)
        if host == "prom.test" and path.endswith("/query_range"):
            values = [[i * 15, str(v)] for i, v in enumerate(self.previous_windows)]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": [{"metric": {}, "values": values}] if values else []}})
        if host == "prom.test":
            query = request.url.params["query"]
            if "offset" in query:  # the request history of the release we would go back to
                value = self.previous_errors if "status=~" in query else self.previous_requests
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [0, str(value)]}]}})
            if query.startswith(("pool_used", "pool_max")):  # (the client adds the system label to the metric names the definition lists)
                i = 0 if query.startswith("pool_used") else 1
                result = [{"metric": {"service": s}, "value": [0, str(v[i])]} for s, v in self.pool.items() if v[1]]
                return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})
        return super().handler(request)


def executor_policy() -> Policy:
    def allowed(service: str) -> AllowedContainer:
        return AllowedContainer("fake", service, frozenset(ACTIONS), f"http://{service}.test", f"http://{service}.test/release")

    return Policy({"fake-api": allowed("api"), "fake-worker": allowed("worker"),
                   "fake-db": AllowedContainer("fake", "db", frozenset({"restart"}), None)})


class Docker(FakeDocker):
    """Restart never changes the active release (it lives in a file inside the container); it can return leaked resources."""

    def __init__(self, world: ReleaseWorld) -> None:
        super().__init__()
        self.containers = {name: {"faultproof.managed": "true"} for name in ("fake-api", "fake-worker", "fake-db")}
        self.world = world
        self.exit_states: dict[str, tuple[bool | None, int | None]] = {}

    def restart(self, container: str, timeout_s: int = 10) -> str:
        state = super().restart(container, timeout_s)
        self.world.pool_exhausted = False  # a new process has a new, empty pool
        return state

    def exit_state(self, container: str):  # type: ignore[no-untyped-def]
        return self.exit_states.get(container)


class Rig:
    def __init__(self, tmp_path, system: SystemConfig, llm=None) -> None:  # type: ignore[no-untyped-def]
        self.world = ReleaseWorld()
        self.docker = Docker(self.world)
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.world.handler))
        self.repo = IncidentRepository(tmp_path / "rig.db")
        self.audit = AuditLog(tmp_path / "audit.db")
        app = create_executor_app(policy=executor_policy(), docker=self.docker, audit=self.audit, http=httpx.Client(transport=httpx.MockTransport(self.world.handler)), grants=verifier())
        self.executor = ExecutorClient(httpx.AsyncClient(transport=httpx.ASGITransport(app=app)), "http://executor.test")
        self.incident = self.repo.create("fake", ["api"], ["api: 5xx error rate 90%"], DETECTED)
        self.system, self.llm = system, llm or MockProvider()

    async def run(self):  # type: ignore[no-untyped-def]
        orchestrator = Orchestrator(SystemRegistry({"fake": self.system}), self.http, self.repo, self.llm, self.executor, grant_signer=signer())
        return await orchestrator.analyze(self.incident.incident_id)

    def decisions(self, agent: str):  # type: ignore[no-untyped-def]
        return [d for d in self.repo.list_decisions(self.incident.incident_id) if d.agent == agent]


# --- the release document and the evidence it gives ----------------------------------------------------------------------


def test_release_document_is_parsed_and_a_foreign_document_is_not() -> None:
    info = parse_release("api", ReleaseWorld().api)
    assert info is not None and (info.current, info.previous) == ("1.5.0", "1.4.0") and [p.version for p in info.history] == ["1.4.0", "1.5.0"]
    assert parse_release("api", {"hello": "world"}) is None and parse_release("api", "text") is None


def test_a_deploy_before_the_first_failure_is_evidence_and_one_after_it_is_not_a_cause() -> None:
    info = parse_release("api", ReleaseWorld().api)
    before = release_evidence_for("api", info, NOW, 900)  # type: ignore[arg-type]
    after = release_evidence_for("api", info, NOW - timedelta(seconds=120), 900)  # type: ignore[arg-type]
    assert before is not None and before.id == "change:api:deploy" and "30s before" in before.summary
    assert after is not None and after.id == "change:api:deploy_after_onset" and "AFTER" in after.summary
    assert release_evidence_for("api", info, NOW + timedelta(seconds=5000), 900) is None  # activated long before: no evidence of a link


def test_initial_boot_and_rollback_are_not_deploys() -> None:
    world = ReleaseWorld()
    world.api["history"][-1]["reason"] = "rollback"
    assert release_evidence_for("api", parse_release("api", world.api), NOW, 900) is None  # type: ignore[arg-type]
    world.api.update(previous=None, history=[{"version": "1.4.0", "activated_at": iso(-30), "deactivated_at": None, "reason": "initial"}], current="1.4.0")
    assert release_evidence_for("api", parse_release("api", world.api), NOW, 900) is None  # type: ignore[arg-type]


async def diagnose(world: ReleaseWorld, system: SystemConfig, executor=None, affected=("api",), llm=None):  # type: ignore[no-untyped-def]
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    incident = IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=list(affected), symptoms=["x"], detected_at=DETECTED, updated_at=DETECTED)
    agent = DiagnosisAgent(system, http, llm or MockProvider(), executor=executor)
    return await agent.run(incident)


async def test_diagnosis_names_the_deployed_service_and_cites_the_release() -> None:
    run = await diagnose(ReleaseWorld(), make_system())
    top = run.result.candidates[0]
    assert top.service == "api" and "change:api:deploy" in top.evidence_ids
    change = next(e for e in run.evidence if e.id == "change:api:deploy")
    assert change.kind == "change" and change.trust == "measured"


async def test_a_deploy_that_came_after_the_first_error_weakens_that_explanation() -> None:
    world = ReleaseWorld()
    world.api["history"][-1]["activated_at"] = world.api["activated_at"] = iso(+120)  # the release came 2 min AFTER the incident began
    system = make_system()
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    incident = IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=["api"], symptoms=["x"], detected_at=DETECTED, updated_at=DETECTED)
    agent = DiagnosisAgent(system, http, MockProvider())
    evidence, _ = await agent.collect_evidence(incident)
    assert any(e.id == "change:api:deploy_after_onset" for e in evidence) and not any(e.id == "change:api:deploy" for e in evidence)
    validation = await HypothesisValidator(system, http).validate(incident, evidence, _result("api"), {"origin_candidates": ["api"], "affected_services": ["api"], "dependents": {}})
    api = next(h for h in validation.report.hypotheses if h.service == "api")
    assert any("last deploy" in c for c in api.contradicting)  # dismissed, with the reason
    assert not any(i == "change:api:deploy" for i in api.supporting)


def _result(service: str):  # type: ignore[no-untyped-def]
    from app.schemas.analysis import DiagnosisCandidate, DiagnosisResult

    return DiagnosisResult(candidates=[DiagnosisCandidate(service=service, reason="r", evidence_ids=[f"change:{service}:deploy_after_onset"], confidence=0.8)])


async def test_the_mock_planner_chooses_rollback_deployment_from_the_evidence_only() -> None:
    run = await diagnose(ReleaseWorld(), make_system())
    plan = await MockProvider().complete("planning", "", {
        "root_cause_candidates": [c.model_dump() for c in run.result.candidates], "evidence": [e.model_dump() for e in run.evidence],
        "services": [{"id": s.id, "container": s.container, "allowed_actions": s.allowed_actions} for s in make_system().services],
    })
    options = json.loads(plan)["options"]
    assert [o["type"] for o in options][:2] == ["rollback_deployment", "restart"] and options[0]["target"] == "fake-api"


async def test_without_deploy_evidence_the_planner_does_not_roll_back() -> None:
    world = ReleaseWorld()
    world.api["history"][-1]["reason"] = "rollback"  # the release is not a deploy
    run = await diagnose(world, make_system())
    plan = json.loads(await MockProvider().complete("planning", "", {
        "root_cause_candidates": [c.model_dump() for c in run.result.candidates], "evidence": [e.model_dump() for e in run.evidence],
        "services": [{"id": s.id, "container": s.container, "allowed_actions": s.allowed_actions} for s in make_system().services],
    }))
    assert "rollback_deployment" not in [o["type"] for o in plan["options"]]


# --- Safety: only back to a release that was verified healthy ------------------------------------------------------------


def incident_for(action: ProposedAction) -> IncidentRecord:
    return IncidentRecord(
        incident_id="INC-001", system_id="fake", affected_services=["api"], symptoms=["x"], detected_at=DETECTED, updated_at=DETECTED,
        root_cause_candidates=[RootCauseCandidate(service="api", reason="r", evidence_ids=["change:api:deploy"])], proposed_action=action,
    )


ROLLBACK = ProposedAction(type="rollback_deployment", target="fake-api")


async def review(world: ReleaseWorld, system: SystemConfig | None = None, http: Any = "default"):  # type: ignore[no-untyped-def]
    client = httpx.AsyncClient(transport=httpx.MockTransport(world.handler)) if http == "default" else http
    return await SafetyAgent(system or make_system(), StubExecutor(MANAGED), client).review(incident_for(ROLLBACK), 0)  # type: ignore[arg-type]


async def test_safety_approves_a_rollback_to_a_release_that_was_healthy() -> None:
    verdict = await review(ReleaseWorld())
    assert verdict.approved, verdict.reasons
    assert {"release_known", "previous_release_exists", "previous_release_healthy"} <= {c.rule for c in verdict.checks}


async def test_safety_rejects_a_rollback_when_there_is_no_previous_release() -> None:
    world = ReleaseWorld()
    world.api["previous"] = None
    verdict = await review(world)
    assert not verdict.approved and "previous_release_exists" in failed_rules(verdict)


async def test_safety_rejects_a_rollback_to_a_release_that_was_also_failing() -> None:
    world = ReleaseWorld()
    world.previous_errors = 300.0  # 60% of the requests of the previous release failed
    verdict = await review(world)
    assert not verdict.approved and failed_rules(verdict) == {"previous_release_healthy"}
    assert "failed 60%" in verdict.reasons[0]


async def test_an_outage_of_another_component_does_not_make_the_previous_release_unhealthy() -> None:
    """Found by the acceptance suite: Redis was down for a minute while 1.4.0 was active, so 1.4.0's whole period had 60% failures,
    although 1.4.0 itself was fine. It passed the monitoring health test in other windows, so the rollback to it is safe."""
    world = ReleaseWorld()
    world.previous_errors = 300.0
    world.previous_windows = [0.95, 0.9, 0.0, 0.01]
    verdict = await review(world)
    assert verdict.approved, verdict.reasons
    check = next(c for c in verdict.checks if c.rule == "previous_release_healthy")
    assert "passed the monitoring health test" in check.detail


async def test_a_release_that_never_passed_the_health_test_stays_unhealthy() -> None:
    world = ReleaseWorld()
    world.previous_errors = 300.0
    world.previous_windows = [0.95, 0.6, 0.4]  # every window failed: the release itself was bad
    verdict = await review(world)
    assert not verdict.approved and failed_rules(verdict) == {"previous_release_healthy"}


async def test_safety_rejects_a_rollback_to_a_release_with_no_verified_healthy_period() -> None:
    world = ReleaseWorld()
    world.previous_requests = 1.0  # almost no traffic while it was active: no proof it ever worked
    verdict = await review(world)
    assert not verdict.approved and "previous_release_healthy" in failed_rules(verdict) and "no verified healthy period" in verdict.reasons[0]


async def test_safety_fails_closed_when_the_release_cannot_be_read() -> None:
    assert "release_known" in failed_rules(await review(ReleaseWorld(), http=None))
    system_data = make_system().model_dump(mode="json")
    for s in system_data["services"]:
        s["release_url"] = None
    assert "release_known" in failed_rules(await review(ReleaseWorld(), SystemConfig.model_validate(system_data)))


async def test_the_action_must_be_allowed_by_the_system_definition() -> None:
    data = make_system().model_dump(mode="json")
    data["safety"]["allowed_action_types"] = ["restart", "rollback_config"]  # the system does not permit rollbacks of releases
    verdict = await review(ReleaseWorld(), SystemConfig.model_validate(data))
    assert not verdict.approved and "action_type_permitted" in failed_rules(verdict)
    with pytest.raises(ToolRejected):
        validate_tool_call(SystemConfig.model_validate(data), "rollback_deployment", {"target": "fake-api"})
    assert validate_tool_call(make_system(), "rollback_deployment", {"target": "fake-api"}).target == "fake-api"


def test_risk_scores_a_rollback_of_a_release() -> None:
    risk = assess_risk(make_system(), incident_for(ROLLBACK))
    assert risk is not None and risk.level in ("low", "medium") and next(f for f in risk.factors if f.name == "action_type").points == 1


# --- the executor: only <release_url>/rollback, then it checks ------------------------------------------------------------


def executor_client(world: ReleaseWorld, docker: Docker, tmp_path, policy: Policy | None = None) -> TestClient:  # type: ignore[no-untyped-def]
    app = create_executor_app(policy=policy or executor_policy(), docker=docker, audit=AuditLog(tmp_path / "a.db"), http=httpx.Client(transport=httpx.MockTransport(world.handler)), grants=verifier())
    return GrantingClient(app)


def act(client: TestClient, action: str = "rollback_deployment", target: str = "fake-api") -> dict[str, Any]:
    return client.post("/actions", json={"action": action, "target": target, "incident_id": "INC-001"}).json()


def test_executor_rolls_back_and_verifies_the_previous_release(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ReleaseWorld()
    result = act(executor_client(world, Docker(world), tmp_path))
    assert result["status"] == "executed" and "from release 1.5.0 to 1.4.0" in result["detail"]
    assert world.api["current"] == "1.4.0" and world.rollbacks == 1


def test_executor_reports_failed_when_the_previous_release_is_not_active_afterwards(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ReleaseWorld()
    world.handler_original = world.handler  # type: ignore[attr-defined]

    def stuck(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/release/rollback":
            world.rollbacks += 1
            return httpx.Response(200, json={})  # the service says OK but nothing changed
        return world.handler_original(request)  # type: ignore[attr-defined]

    app = create_executor_app(policy=executor_policy(), docker=Docker(world), audit=AuditLog(tmp_path / "a.db"), http=httpx.Client(transport=httpx.MockTransport(stuck)), grants=verifier())
    result = act(GrantingClient(app))
    assert result["status"] == "failed" and "expected 1.4.0" in result["detail"] and world.api["current"] == "1.5.0"


def test_executor_does_nothing_without_a_previous_release(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ReleaseWorld()
    world.api["previous"] = None
    result = act(executor_client(world, Docker(world), tmp_path))
    assert result["status"] == "failed" and "no previous release" in result["detail"] and world.rollbacks == 0


def test_executor_keeps_its_rules_for_the_new_action(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ReleaseWorld()
    docker = Docker(world)
    client = executor_client(world, docker, tmp_path)
    assert act(client, target="fake-db")["status"] == "rejected"  # not in allowed_actions of the service (and no release_url)
    docker.containers["fake-api"] = {}  # no faultproof.managed label
    assert act(client)["status"] == "rejected" and world.rollbacks == 0
    docker.containers["fake-api"] = {"faultproof.managed": "true"}
    assert client.post("/actions", json={"action": "rollback_deployment", "target": "fake-api", "version": "1.0.0"}).json()["status"] == "rejected"  # no extra fields
    assert client.post("/actions", content=b'{"action": "rollback_deployment", "target": "fake-api"}', headers={"content-type": "text/plain"}).status_code == 415
    narrow = Policy({"fake-api": AllowedContainer("fake", "api", frozenset({"restart"}), "http://api.test", "http://api.test/release")})
    assert act(executor_client(world, docker, tmp_path, narrow))["status"] == "rejected"
    no_url = Policy({"fake-api": AllowedContainer("fake", "api", frozenset(ACTIONS), "http://api.test")})
    assert "release_url" in act(executor_client(world, docker, tmp_path, no_url))["detail"] and world.rollbacks == 0


def test_executor_action_ids_are_still_idempotent(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ReleaseWorld()
    client = executor_client(world, Docker(world), tmp_path)
    body = {"action": "rollback_deployment", "target": "fake-api", "incident_id": "INC-001", "action_id": "ACT-abcdef12"}
    assert client.post("/actions", json=body).json()["status"] == "executed"
    assert client.post("/actions", json=body).json()["status"] == "noop" and world.rollbacks == 1  # a repeated id never rolls back twice (that would go forward again)


def test_executor_container_query_reports_oom_kills_read_only(tmp_path) -> None:  # type: ignore[no-untyped-def]
    world = ReleaseWorld()
    docker = Docker(world)
    docker.exit_states["fake-worker"] = (True, 137)
    client = executor_client(world, docker, tmp_path)
    assert client.get("/containers/fake-worker").json() == {"name": "fake-worker", "exists": True, "managed": True, "in_allow_list": True, "oom_killed": True, "exit_code": 137}
    docker.exit_states.pop("fake-worker")
    assert "oom_killed" not in client.get("/containers/fake-worker").json()  # a Docker layer that cannot tell leaves the fields out


# --- end to end through the orchestrator ---------------------------------------------------------------------------------


async def test_a_restart_does_not_repair_a_bad_deploy_and_the_rollback_does(tmp_path) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=[forced_plan("restart", "fake-api"), None])  # round 1: the tempting, wrong fix; round 2: whatever the evidence says
    rig = Rig(tmp_path, make_system(), llm)
    outcome = await rig.run()
    assert outcome.status == "recovered"
    assert rig.docker.restarted == ["fake-api"] and rig.world.rollbacks == 1  # the restart ran first and changed nothing: the release was still 1.5.0
    assert rig.world.api["current"] == "1.4.0"
    verifications = [d.output.get("verified") for d in rig.decisions("verification")]
    assert verifications == [False, True]
    stored = rig.repo.get(rig.incident.incident_id)
    assert stored is not None and stored.proposed_action == ProposedAction(type="rollback_deployment", target="fake-api")


async def test_the_first_plan_of_the_mock_for_a_bad_deploy_is_the_rollback(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    outcome = await rig.run()
    assert outcome.status == "recovered" and rig.docker.restarted == [] and rig.world.rollbacks == 1
    planning = rig.decisions("planning")[0]
    assert planning.output["options"][0]["type"] == "rollback_deployment"
    safety = rig.decisions("safety")[0]
    assert {c["rule"] for c in safety.output["checks"]} >= {"previous_release_exists", "previous_release_healthy"}


async def test_no_previous_healthy_release_means_no_automatic_rollback(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, make_system())
    rig.world.previous_errors = 400.0  # the release before was failing too
    outcome = await rig.run()
    assert outcome.status != "recovered" and rig.world.rollbacks == 0 and rig.world.api["current"] == "1.5.0"
    assert rig.decisions("safety")[0].output["decision"] == "rejected"


# --- resource exhaustion: the connection pool and memory -----------------------------------------------------------------


async def test_a_saturated_pool_blames_the_service_that_holds_it_not_redis() -> None:
    world = ReleaseWorld()
    world.api["current"], world.api["history"] = "1.4.0", [{"version": "1.4.0", "activated_at": iso(-3600), "deactivated_at": None, "reason": "initial"}]
    world.api["previous"] = None
    world.pool = {"api": (0.0, 0.0), "worker": (10.0, 10.0)}  # worker: 10 of 10 connections in use; the db below answers (no dependency_up = 0)
    world.pool_exhausted = True
    world.prom.errors = {"api": 90.0, "worker": 100.0}
    run = await diagnose(world, make_system(resources=True), affected=("api", "worker"))
    top = run.result.candidates[0]
    assert top.service == "worker" and any(i.startswith("metric:worker:resource:connection_pool") for i in top.evidence_ids)
    resource = next(e for e in run.evidence if e.id == "metric:worker:resource:connection_pool")
    assert "10/10" in resource.summary and resource.trust == "measured"
    hypotheses = {h.service: h for h in run.hypothesis.hypotheses}  # type: ignore[union-attr]
    assert hypotheses["worker"].score > hypotheses["db"].score  # the datastore is not suspected: nothing says it is down
    assert any("Recurrence risk" in u for u in run.result.uncertainties)  # honest: a restart does not remove what leaked
    plan = json.loads(await MockProvider().complete("planning", "", {
        "root_cause_candidates": [c.model_dump() for c in run.result.candidates], "evidence": [e.model_dump() for e in run.evidence],
        "services": [{"id": s.id, "container": s.container, "allowed_actions": s.allowed_actions} for s in make_system().services],
    }))
    assert plan["options"][0] == {**plan["options"][0], "type": "restart", "target": "fake-worker"}


async def test_an_oom_killed_container_is_evidence_and_the_fix_is_a_restart() -> None:
    class OomExecutor:
        async def container_info(self, name: str) -> ContainerInfo:
            return ContainerInfo(name=name, exists=True, managed=True, in_allow_list=True, running=name != "fake-worker", oom_killed=name == "fake-worker", exit_code=137 if name == "fake-worker" else 0)

    world = ReleaseWorld()
    world.api["previous"] = None  # no deploy in this story
    world.api["current"], world.api["history"] = "1.4.0", [{"version": "1.4.0", "activated_at": iso(-3600), "deactivated_at": None, "reason": "initial"}]
    run = await diagnose(world, make_system(), executor=OomExecutor(), affected=("api", "worker"))  # type: ignore[arg-type]
    oom = next(e for e in run.evidence if e.id == "container:worker:oom_killed")
    assert oom.kind == "container" and "OOMKilled" in oom.summary and "137" in oom.summary
    assert run.result.candidates[0].service == "worker" and oom.id in run.result.candidates[0].evidence_ids
    assert any("will leak again" in u for u in run.result.uncertainties)
    assert not any(e.id.startswith("container:api") for e in run.evidence)  # a running container gives no container evidence


async def test_a_rollback_of_the_configuration_does_not_return_leaked_connections_so_the_retry_restarts(tmp_path) -> None:  # type: ignore[no-untyped-def]
    llm = ScriptedLLM(planning=[forced_plan("rollback_config", "fake-worker"), None])
    rig = Rig(tmp_path, make_system(resources=True), llm)
    world = rig.world
    world.api.update(current="1.4.0", previous=None, history=[{"version": "1.4.0", "activated_at": iso(-3600), "deactivated_at": None, "reason": "initial"}])
    world.pool = {"api": (0.0, 0.0), "worker": (10.0, 10.0)}
    world.pool_exhausted = True
    world.prom.errors = {"api": 90.0, "worker": 100.0}
    # the incident names both services, as Monitoring would
    rig.incident = rig.repo.create("fake", ["api", "worker"], ["api: 5xx error rate 90%", "worker: 5xx error rate 100%"], DETECTED)
    outcome = await rig.run()
    assert outcome.status == "recovered"
    actions = [(r.action, r.status) for r in reversed(rig.audit.list()) if r.action]  # (the audit log lists the newest first)
    assert actions[0] == ("rollback_config", "executed")  # the configuration reset was carried out ...
    assert [v.output.get("verified") for v in rig.decisions("verification")] == [False, True]  # ... and verification did NOT pass: the connections were still held
    assert actions[-1] == ("restart", "executed") and rig.docker.restarted == ["fake-worker"]  # the retry switched to the restart, which returned them


def test_a_stopped_container_is_not_called_a_resource_leak_but_an_oom_kill_is() -> None:
    """Seen in the demo: Redis stopped, and the incident story warned that redis 'ran out of a resource it holds itself'."""
    from types import SimpleNamespace

    from app.agents.diagnosis_agent import DiagnosisAgent

    def notes(evidence_id: str) -> list[str]:
        run = SimpleNamespace(result=SimpleNamespace(candidates=[SimpleNamespace(service="redis", evidence_ids=[evidence_id])]),
                              evidence=[SimpleNamespace(id=evidence_id, kind="container", service="redis")])
        return DiagnosisAgent._recurrence_notes(SimpleNamespace(last_matches=[]), run)  # type: ignore[arg-type]

    assert notes("container:redis:not_running") == [] and notes("container:redis:missing") == []
    assert any("Recurrence risk" in n for n in notes("container:redis:oom_killed"))
