"""Multi-fault intelligence: separating independent causes, planning, per-step safety, partial recovery, honest verification.

Fake HTTP, fake Docker, mock LLM: nothing here touches Docker, the network or a real model.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.fault_analysis import analyze_faults
from app.agents.multi_fault_nodes import aggregate_recovery, attempt_limit
from app.agents.orchestrator import Orchestrator
from app.agents.recovery_plan import build_plan
from app.database.approvals import ApprovalStore
from app.database.incidents import IncidentRepository
from app.schemas.analysis import Evidence
from app.schemas.incident import FaultState, IncidentRecord, ProposedAction
from app.schemas.system import SystemConfig
from executor.app import create_app as create_executor_app
from executor.audit import AuditLog
from executor.policy import AllowedContainer, Policy
from tests.test_analysis_agents import SYSTEM as BASE
from tests.test_analysis_agents import ScriptedLLM, World
from tests.test_recovery_executor import FakeDocker
from tests.test_recovery_pipeline import forced_plan, make_system
from app.tools.executor_client import ExecutorClient
from tests.grant_helpers import signer, verifier

pytestmark = pytest.mark.anyio
OPENED = "2026-01-01T00:00:00.000+00:00"


def multi(system: SystemConfig | None = None, safety: dict[str, Any] | None = None) -> SystemConfig:
    data = (system or make_system()).model_dump(mode="json")
    data["analysis"].update({"multi_fault": True, "hypothesis_testing": True})
    data["safety"].update(safety or {})
    return SystemConfig.model_validate(data)


# --- evidence helpers (what Diagnosis would have collected) ------------------------------------


def log(service: str, n: int, event: str, dependency: str | None = None, ts: str | None = None) -> Evidence:
    return Evidence(
        id=f"{service}-LOG-{n}", kind="log", service=service, summary=f"ERROR {event} " + (f"dependency={dependency}" if dependency else "path=/x"),
        refers_to=[service] + ([dependency] if dependency else []), observed_at=ts,
    )


def dep_down(caller: str, dep: str) -> Evidence:
    return Evidence(id=f"metric:{caller}:dependency_up:{dep}", kind="metric", service=caller, summary=f"dependency_up{{{caller},{dep}}} = 0", refers_to=[caller, dep])


def incident(affected: list[str], faults: list[FaultState] | None = None) -> IncidentRecord:
    return IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=affected, detected_at=OPENED, updated_at=OPENED, faults=faults or [])


CASCADE = [log("api", 1, "upstream_error", "worker"), log("worker", 2, "db_error", "db"), dep_down("worker", "db")]
OWN_API = log("api", 3, "injected_fault")


# --- fault analysis: pure ----------------------------------------------------------------------


def test_a_cascade_is_one_fault_with_its_victims() -> None:
    found = analyze_faults(multi(), incident(["api", "worker"]), CASCADE, {"db"})
    assert not found.multi and [f.root_cause for f in found.faults] == ["db"]
    assert found.faults[0].affected_services == ["db", "worker", "api"]  # deepest first; one cause, not three


def test_two_independent_causes_are_separated_each_with_its_own_evidence() -> None:
    found = analyze_faults(multi(), incident(["api", "worker"]), CASCADE + [OWN_API], {"db"})
    assert found.multi
    db, api = found.faults
    assert (db.fault_id, db.root_cause, api.fault_id, api.root_cause) == ("F1", "db", "F2", "api")
    assert "worker" in db.affected_services and api.affected_services == ["api"]  # the worker is db's victim, not api's
    assert api.masked_by == ["db"] and api.depends_on == ["F1"]
    assert "api-LOG-3" in api.evidence_ids and "api-LOG-3" not in db.evidence_ids
    assert {"worker-LOG-2", "metric:worker:dependency_up:db"} <= set(db.evidence_ids)
    assert db.model_named and not api.model_named and any("model did not name" in n for n in api.notes)


def test_independent_services_with_a_shared_victim_are_not_merged() -> None:
    data = {
        "system_id": "x", "name": "x", "verification": {"endpoint": "http://x.test/c"},
        "services": [
            {"id": "gw", "dependencies": ["a", "b"], "container": "c-gw"},
            {"id": "a", "kind": "datastore", "container": "c-a"},
            {"id": "b", "kind": "datastore", "container": "c-b"},
        ],
    }
    system = SystemConfig.model_validate(data)
    inc = IncidentRecord(incident_id="INC-001", system_id="x", affected_services=["gw"], detected_at=OPENED, updated_at=OPENED)
    found = analyze_faults(system, inc, [dep_down("gw", "a"), dep_down("gw", "b"), log("gw", 1, "upstream_error", "a")], set())
    assert found.multi and sorted(f.root_cause for f in found.faults) == ["a", "b"]
    assert all("gw" in f.affected_services for f in found.faults)  # the shared victim is attached to both causes


def test_an_old_log_does_not_create_a_fault_that_is_not_there() -> None:
    stale = log("api", 3, "injected_fault", ts="2025-12-31T23:00:00+00:00")  # from an experiment long before this incident
    found = analyze_faults(multi(), incident(["api", "worker"]), CASCADE + [stale], {"db"})
    assert not found.multi and [f.root_cause for f in found.faults] == ["db"]


def test_plain_request_logs_are_reactions_not_causes() -> None:
    reaction = log("api", 4, "request_completed")  # every failing request is logged; that says nothing about a cause of its own
    assert not analyze_faults(multi(), incident(["api", "worker"]), CASCADE + [reaction], {"db"}).multi


def test_a_service_that_does_not_answer_at_all_has_a_cause_of_its_own() -> None:
    probe = Evidence(id="probe:api:health", kind="probe", service="api", summary="health probe of 'api': health endpoint unreachable (ConnectError)", refers_to=["api"])
    assert analyze_faults(multi(), incident(["api", "worker"]), CASCADE + [probe], {"db"}).multi


def test_current_state_beats_the_ever_growing_affected_list() -> None:
    """The db is repaired; the incident still lists worker. Only what fails NOW counts."""
    found = analyze_faults(multi(), incident(["api", "worker"]), [OWN_API], {"api"}, current={"api"})
    assert [f.root_cause for f in found.faults] == ["api"]


def test_fault_identity_survives_rounds_and_a_repaired_fault_can_reopen() -> None:
    first = analyze_faults(multi(), incident(["api", "worker"]), CASCADE + [OWN_API], {"db"}).faults
    first[0].status = "recovered"
    again = analyze_faults(multi(), incident(["api", "worker"], first), CASCADE + [OWN_API], {"db"}, first).faults
    assert [f.fault_id for f in again] == ["F1", "F2"] and again[0].status == "detected" and "failing again" in again[0].notes
    later = analyze_faults(multi(), incident(["api"], first), [OWN_API], {"api"}, first, current={"api"}).faults
    assert {f.fault_id: f.root_cause for f in later} == {"F1": "db", "F2": "api"}  # the repaired fault is kept, not forgotten


def test_the_same_logic_works_for_the_notification_system() -> None:
    from pathlib import Path as P

    system = SystemRegistry.from_directory(P(__file__).resolve().parents[2] / "systems").get("notification-demo")
    inc = IncidentRecord(incident_id="INC-001", system_id="notification-demo", affected_services=["api", "worker"], detected_at=OPENED, updated_at=OPENED)
    evidence = [dep_down("worker", "queue"), dep_down("api", "queue"), log("api", 1, "unhandled_exception")]
    found = analyze_faults(system, inc, evidence, {"queue"})
    assert found.multi and [f.root_cause for f in found.faults] == ["queue", "api"] and found.faults[1].masked_by == ["queue"]


# --- aggregation and plan ----------------------------------------------------------------------


def fault(fid: str, status: str, root: str = "db") -> FaultState:
    return FaultState(fault_id=fid, root_cause=root, status=status)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("statuses", "e2e", "expected"),
    [
        (["recovered", "recovered"], True, "FULLY_RECOVERED"),
        (["recovered", "recovered"], False, "PARTIALLY_RECOVERED"),  # every cause repaired, yet the real transaction still fails
        (["recovered", "failed"], True, "PARTIALLY_RECOVERED"),
        (["recovered", "needs_attention"], False, "PARTIALLY_RECOVERED"),
        (["failed", "failed"], False, "FAILED"),
        (["needs_attention", "needs_attention"], None, "NEEDS_ATTENTION"),
        (["inconclusive"], None, "INCONCLUSIVE"),
    ],
)
def test_overall_state_is_never_more_optimistic_than_the_faults(statuses: list[str], e2e: bool | None, expected: str) -> None:
    assert aggregate_recovery([fault(f"F{i + 1}", s) for i, s in enumerate(statuses)], e2e) == expected


def test_attempt_limit_grows_by_one_per_extra_fault_and_no_more() -> None:
    assert [attempt_limit(2, n) for n in (1, 2, 3)] == [2, 3, 4]


class Answer:
    def __init__(self, type_: str, target: str | None, why: str = "because") -> None:
        self.proposed_action = ProposedAction(type=type_, target=target)  # type: ignore[arg-type]
        self.options = [{"type": type_, "target": target, "rationale": why, "allowed_by_system": True}]


def test_plan_orders_dependencies_first_merges_duplicates_and_leaves_nothing_to_chance() -> None:
    f1 = FaultState(fault_id="F1", root_cause="db", affected_services=["db", "worker"], evidence_ids=["e1"])
    f2 = FaultState(fault_id="F2", root_cause="api", affected_services=["api"], evidence_ids=["e2"], depends_on=["F1"])
    f3 = FaultState(fault_id="F3", root_cause="worker", affected_services=["worker"], evidence_ids=["e3"])
    plan = build_plan(multi(), [f2, f1, f3], {"F1": Answer("restart", "fake-db"), "F2": Answer("restart", "fake-api"), "F3": Answer("restart", "fake-db")})
    assert [(s.step_id, s.fault_ids, s.action.target) for s in plan.steps] == [("S1", ["F1", "F3"], "fake-db"), ("S2", ["F2"], "fake-api")] or \
        [s.action.target for s in plan.steps][0] == "fake-db"
    first = next(s for s in plan.steps if s.action.target == "fake-db")
    assert set(first.fault_ids) == {"F1", "F3"} and any("runs once" in n for n in plan.notes)  # one restart covers two faults
    assert plan.steps[-1].action.target == "fake-api" and plan.steps[-1].depends_on == [first.step_id]
    assert "fake-db" not in [s.action.target for s in plan.steps[1:]]
    assert first.expected_impact and "worker" in first.expected_impact


def test_a_fault_without_a_safe_plan_gets_no_step() -> None:
    f1, f2 = fault("F1", "detected", "db"), fault("F2", "detected", "api")
    plan = build_plan(multi(), [f1, f2], {"F1": Answer("no_action", None), "F2": "the model is unavailable"})
    assert plan.steps == [] and set(plan.unplanned) == {"F1", "F2"}
    assert "a person should look" in plan.unplanned["F1"] and "unavailable" in plan.unplanned["F2"]


def test_an_action_that_touches_another_fault_is_flagged() -> None:
    f1 = FaultState(fault_id="F1", root_cause="db", affected_services=["db"], evidence_ids=["e"])
    f2 = FaultState(fault_id="F2", root_cause="api", affected_services=["api"], evidence_ids=["e"])
    step = build_plan(multi(), [f1, f2], {"F1": Answer("restart", "fake-db")}).steps[0]
    assert step.also_affects == ["F2"] and "NOT fixed by it" in step.expected_impact  # restarting the db disturbs api, which has its own fault


# --- the pipeline ------------------------------------------------------------------------------


class TwoFaultWorld(World):
    """db down + an api fault of its own; each is repaired only by restarting ITS container."""

    def __init__(self, db: bool = True, api: bool = True) -> None:
        super().__init__()
        self.db_down, self.api_fault = db, api

    def _sync(self) -> None:
        bad_api = self.api_fault or self.db_down
        self.prom.requests = {"api": 100.0, "worker": 100.0}
        self.prom.errors = {"api": 100.0 if bad_api else 0.0, "worker": 100.0 if self.db_down else 0.0}
        self.prom.deps_down = [("worker", "db")] if self.db_down else []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self._sync()
        host, path = request.url.host, request.url.path
        if host == "prom.test":
            return self.prom._prometheus(request.url.params["query"])
        if path == "/logs":
            service = host.split(".")[0]
            records: list[dict[str, Any]] = []
            if service == "api" and self.api_fault:
                records.append({"id": "api-LOG-1", "level": "ERROR", "event": "injected_fault", "path": "/x"})
            if service == "api" and self.db_down:
                records.append({"id": "api-LOG-2", "level": "ERROR", "event": "upstream_error", "dependency": "worker", "upstream_status": 503})
            if service == "worker" and self.db_down:
                records.append({"id": "worker-LOG-1", "level": "ERROR", "event": "db_error", "dependency": "db", "error": "connection refused"})
            return httpx.Response(200, json={"service": service, "records": [{"service": service, "ts": "t", **r} for r in records]})
        if path == "/health":
            if host == "api.test":
                return httpx.Response(503 if (self.api_fault or self.db_down) else 200)
            return httpx.Response(503 if (host == "worker.test" and self.db_down) else 200)
        if path == "/check":
            return httpx.Response(502 if (self.api_fault or self.db_down) else 200)
        return httpx.Response(200)


class TwoFaultDocker(FakeDocker):
    def __init__(self, world: TwoFaultWorld, heals: set[str]) -> None:
        super().__init__()
        self.containers["fake-worker"] = {"faultproof.managed": "true"}
        self.world, self.heals = world, heals

    def restart(self, container: str, timeout_s: int = 10) -> str:
        state = super().restart(container, timeout_s)
        if container in self.heals:
            if container == "fake-db":
                self.world.db_down = False
            if container == "fake-api":
                self.world.api_fault = False
        return state


POLICY = Policy({c: AllowedContainer("fake", c.split("-")[1], frozenset({"restart"}), None) for c in ("fake-api", "fake-worker", "fake-db")})


class MultiRig:
    def __init__(self, tmp_path: Path, system: SystemConfig | None = None, llm: Any = None, heals: set[str] | None = None, world: TwoFaultWorld | None = None) -> None:
        self.world = world or TwoFaultWorld()
        self.docker = TwoFaultDocker(self.world, {"fake-db", "fake-api"} if heals is None else heals)
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.world.handler))
        self.repo = IncidentRepository(tmp_path / "m.db")
        self.approvals = ApprovalStore(tmp_path / "m.db")
        audit = AuditLog(tmp_path / "audit.db")
        self.executor = ExecutorClient(httpx.AsyncClient(transport=httpx.ASGITransport(app=create_executor_app(policy=POLICY, docker=self.docker, audit=audit, grants=verifier()))), "http://executor.test")
        self.system = system or multi(safety={"max_recovery_attempts": 2})
        self.llm = llm or ScriptedLLM(planning=[forced_plan("restart", "fake-db"), forced_plan("restart", "fake-api")])
        self.incident_id = self.repo.create("fake", ["api", "worker"], ["api: 5xx", "worker: dependency 'db' unreachable"], OPENED).incident_id
        self.audit = audit

    def orchestrator(self) -> Orchestrator:
        return Orchestrator(SystemRegistry({"fake": self.system}), self.http, self.repo, self.llm, self.executor, approvals=self.approvals, approval_poll_s=0.01, grant_signer=signer())

    async def run(self):  # type: ignore[no-untyped-def]
        return await self.orchestrator().analyze(self.incident_id)

    def stored(self) -> IncidentRecord:
        return self.repo.get(self.incident_id)  # type: ignore[return-value]

    def decisions(self, agent: str):  # type: ignore[no-untyped-def]
        return [d for d in self.repo.list_decisions(self.incident_id) if d.agent == agent]


def fast(system: SystemConfig) -> SystemConfig:
    data = system.model_dump(mode="json")
    data["verification"].update({"settle_s": 0, "timeout_s": 0.4, "interval_s": 0.05, "required_passes": 2})
    return SystemConfig.model_validate(data)


async def test_two_independent_faults_are_both_repaired_in_dependency_order_and_verified_separately(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})))
    outcome = await rig.run()
    stored = rig.stored()
    assert outcome.status == "recovered" and stored.recovery_state == "FULLY_RECOVERED" and stored.verification_status == "passed"
    assert [(f.fault_id, f.root_cause, f.status, f.verification_status) for f in stored.faults] == [("F1", "db", "recovered", "passed"), ("F2", "api", "recovered", "passed")]
    assert rig.docker.restarted == ["fake-db", "fake-api"]  # what others depend on first, each exactly once
    assert [f.action.target for f in stored.faults] == ["fake-db", "fake-api"] and stored.faults[0].risk_level
    safety = rig.decisions("safety")
    assert len(safety) == 2 and [d.input_summary["fault_ids"] for d in safety] == [["F1"], ["F2"]] and all(d.output["risk"] for d in safety)
    verifications = rig.decisions("verification")
    assert [d.input_summary.get("scope") for d in verifications] == ["fault", "fault", "end_to_end"]  # per fault, then the real transaction
    plan = rig.decisions("planning")[0]
    assert plan.output["multi_fault"] and [s["action"]["target"] for s in plan.output["steps"]] == ["fake-db", "fake-api"]
    assert plan.output["steps"][1]["depends_on"] == ["S1"] and plan.output["steps"][0]["rationale"]
    final = rig.decisions("orchestrator")[-1]
    assert final.output["recovery_state"] == "FULLY_RECOVERED" and [f["status"] for f in final.output["faults"]] == ["recovered", "recovered"]


async def test_repairing_one_fault_must_not_mark_the_incident_recovered(tmp_path: Path) -> None:
    """The bug this feature exists to prevent: the db is restarted, the system turns partly green, the api fault is still there."""
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})), heals={"fake-db"})  # restarting the api does not help
    outcome = await rig.run()
    stored = rig.stored()
    assert outcome.status == "partially_recovered" and outcome.status != "recovered"
    assert stored.recovery_state == "PARTIALLY_RECOVERED" and stored.verification_status == "failed"
    by_root = {f.root_cause: f for f in stored.faults}
    assert by_root["db"].status == "recovered" and by_root["api"].status == "needs_attention" and by_root["api"].verification_status == "failed"
    assert by_root["api"].notes  # why a person is asked instead of another automatic try
    assert rig.world.api_fault and not rig.world.db_down
    assert rig.docker.restarted.count("fake-db") == 1  # a repaired fault is not touched again
    assert len(rig.decisions("recovery")) <= attempt_limit(2, 2)  # bounded: no endless retrying
    assert 1 <= by_root["api"].attempts <= 2



async def test_a_round_that_carries_nothing_out_does_not_turn_an_earlier_repair_into_failed(tmp_path: Path) -> None:
    """Found on a freshly started stack: the incident was recovered and verified in round 1; Monitoring still saw failures (the stack
    was warming up), a re-analysis round planned nothing, and the incident's recovery status became "failed"."""
    rig = MultiRig(tmp_path)
    repaired = FaultState(fault_id="F1", root_cause="db", status="recovered", recovery_status="executed", safety_decision="approved", verification_status="passed")
    rig.repo.set_faults(rig.incident_id, [repaired], OPENED)
    rig.repo.set_stage_status(rig.incident_id, OPENED, safety_decision="approved", recovery_status="executed", verification_status="passed")
    await rig.orchestrator()._multi_execute_node({"incident_id": rig.incident_id, "steps": [], "round": 2})
    assert rig.stored().recovery_status == "executed" and rig.docker.restarted == []
    failed = repaired.model_copy(update={"fault_id": "F2", "root_cause": "api", "status": "failed", "recovery_status": "failed"})
    rig.repo.set_faults(rig.incident_id, [repaired, failed], OPENED)
    await rig.orchestrator()._multi_execute_node({"incident_id": rig.incident_id, "steps": [], "round": 3})
    assert rig.stored().recovery_status == "failed"  # a failed repair is never hidden behind an earlier success

async def test_nothing_repairs_anything_ends_failed_and_bounded(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 1})), heals=set())
    outcome = await rig.run()
    assert outcome.status in ("recovery_failed", "needs_attention") and rig.stored().recovery_state in ("FAILED", "NEEDS_ATTENTION")
    assert all(f.status != "recovered" for f in rig.stored().faults)
    assert len(rig.docker.restarted) <= attempt_limit(1, 2)


async def test_the_second_action_can_be_rejected_by_safety_without_stopping_the_first(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2, "protected_services": ["api"]})))
    outcome = await rig.run()
    stored = rig.stored()
    by_root = {f.root_cause: f for f in stored.faults}
    assert by_root["db"].status == "recovered" and by_root["api"].status == "needs_attention" and by_root["api"].safety_decision == "rejected"
    assert any("service_not_protected" in n for n in by_root["api"].notes)
    assert rig.docker.restarted == ["fake-db"]  # the protected service was never touched
    assert outcome.status == "partially_recovered" and stored.recovery_state == "PARTIALLY_RECOVERED"


async def test_a_prerequisite_that_was_never_carried_out_blocks_the_dependent_step(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2, "protected_services": ["db"]})))
    await rig.run()
    by_root = {f.root_cause: f for f in rig.stored().faults}
    assert by_root["db"].status == "needs_attention" and by_root["api"].status == "needs_attention"
    assert any("carried out first" in n for n in by_root["api"].notes)
    assert rig.docker.restarted == [] and rig.stored().recovery_state == "NEEDS_ATTENTION"


async def test_risky_steps_each_wait_for_their_own_human_decision(tmp_path: Path) -> None:
    system = fast(multi(safety={"max_recovery_attempts": 2, "risk": {"auto_approve_up_to": "low", "approval_timeout_s": 5}}))
    rig = MultiRig(tmp_path, system)
    task = asyncio.create_task(rig.run())

    async def next_request(known: set[str]):  # type: ignore[no-untyped-def]
        for _ in range(300):
            fresh = [a for a in rig.approvals.list("pending") if a.approval_id not in known]
            if fresh:
                return fresh[0]
            await asyncio.sleep(0.02)
        raise AssertionError("no approval requested")

    first = await next_request(set())
    assert first.action["target"] == "fake-db" and rig.docker.restarted == []  # nothing runs while waiting
    assert rig.stored().faults[0].status == "awaiting_approval"
    assert rig.approvals.decide(first.approval_id, True, "betul")
    second = await next_request({first.approval_id})
    assert second.action["target"] == "fake-api" and second.risk["level"]
    assert rig.approvals.decide(second.approval_id, False, "betul", "not now")
    outcome = await asyncio.wait_for(task, 20)
    by_root = {f.root_cause: f for f in rig.stored().faults}
    assert by_root["db"].status == "recovered" and by_root["api"].status == "needs_attention"
    assert rig.docker.restarted == ["fake-db"] and outcome.status == "partially_recovered"


async def test_two_analyses_at_once_never_execute_the_same_action_twice(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})))
    orch_a, orch_b = rig.orchestrator(), rig.orchestrator()
    await asyncio.gather(orch_a.analyze(rig.incident_id), orch_b.analyze(rig.incident_id))
    assert rig.docker.restarted.count("fake-db") == 1 and rig.docker.restarted.count("fake-api") <= 1  # never twice, whichever analysis got there first


async def test_a_target_another_recovery_is_working_on_is_not_touched(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})))
    orch = rig.orchestrator()
    orch._busy_targets.add("fake-db")
    await orch.analyze(rig.incident_id)
    by_root = {f.root_cause: f for f in rig.stored().faults}
    assert by_root["db"].status == "failed" and any("already being worked on" in n for n in by_root["db"].notes)
    assert "fake-db" not in rig.docker.restarted


async def test_a_fault_the_model_will_not_act_on_stays_with_a_person(tmp_path: Path) -> None:
    llm = ScriptedLLM(planning=[forced_plan("restart", "fake-db"), json.dumps({"options": [{"type": "no_action", "target": None, "rationale": "needs a human"}]})])
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})), llm)
    outcome = await rig.run()
    by_root = {f.root_cause: f for f in rig.stored().faults}
    assert by_root["api"].status == "needs_attention" and by_root["db"].status == "recovered" and outcome.status == "partially_recovered"


async def test_with_the_model_down_no_plan_is_invented_and_nothing_runs(tmp_path: Path) -> None:
    from tests.test_ai_resilience import Down
    from app.llm.base import LLMUnavailable

    system = multi(safety={"max_recovery_attempts": 2})
    data = system.model_dump(mode="json")
    data["analysis"]["deterministic_fallback"] = True
    rig = MultiRig(tmp_path, fast(SystemConfig.model_validate(data)), Down(LLMUnavailable("503")))
    outcome = await rig.run()
    assert outcome.status == "failed" and outcome.failed_stage == "planning"
    assert rig.docker.restarted == [] and rig.executor_log() == [] if hasattr(rig, "executor_log") else rig.docker.restarted == []
    assert rig.stored().diagnosis_source == "fallback" and len(rig.stored().faults) == 2  # the rule-based analysis still separated them


async def test_a_single_fault_incident_behaves_exactly_as_before(tmp_path: Path) -> None:
    world = TwoFaultWorld(db=True, api=False)
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]), world=world)
    outcome = await rig.run()
    stored = rig.stored()
    assert outcome.status == "recovered" and stored.faults == [] and stored.recovery_state is None  # no multi-fault bookkeeping
    assert [d.agent for d in rig.repo.list_decisions(rig.incident_id)] == ["diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"]
    assert stored.proposed_action and stored.proposed_action.target == "fake-db" and stored.verification_status == "passed"


async def test_multi_fault_can_be_switched_off_per_system(tmp_path: Path) -> None:
    system = fast(multi(safety={"max_recovery_attempts": 2}))
    data = system.model_dump(mode="json")
    data["analysis"]["multi_fault"] = False
    rig = MultiRig(tmp_path, SystemConfig.model_validate(data))
    await rig.run()
    assert rig.stored().faults == []  # the old single-cause pipeline ran


# --- state, storage, monitoring --------------------------------------------------------------------


def test_faults_survive_a_round_trip_through_sqlite(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "s.db")
    inc = repo.create("fake", ["api"], ["x"], OPENED)
    f = FaultState(fault_id="F1", root_cause="db", affected_services=["db", "api"], evidence_ids=["e"], action=ProposedAction(type="restart", target="fake-db"), status="planned")
    repo.set_faults(inc.incident_id, [f], OPENED, "PARTIALLY_RECOVERED")
    back = repo.get(inc.incident_id)
    assert back.faults == [f] and back.recovery_state == "PARTIALLY_RECOVERED"
    assert IncidentRecord.model_validate(back.model_dump()) == back
    repo.set_faults(inc.incident_id, [], OPENED)  # recovery_state is kept when not given
    assert repo.get(inc.incident_id).recovery_state == "PARTIALLY_RECOVERED"


def test_an_old_database_without_the_multi_fault_columns_is_migrated_without_losing_rows(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """CREATE TABLE incidents (seq INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL UNIQUE, system_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', affected_services TEXT NOT NULL DEFAULT '[]', symptoms TEXT NOT NULL DEFAULT '[]',
        root_cause_candidates TEXT NOT NULL DEFAULT '[]', proposed_action TEXT, safety_decision TEXT NOT NULL DEFAULT 'pending',
        recovery_status TEXT NOT NULL DEFAULT 'not_started', verification_status TEXT NOT NULL DEFAULT 'not_started',
        detected_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT);
        INSERT INTO incidents (incident_id, system_id, affected_services, proposed_action, detected_at, updated_at)
        VALUES ('INC-001', 'fake', '["api"]', '{"type": "restart", "target": "fake-api"}', 't', 't');"""
    )
    conn.commit()
    conn.close()
    repo = IncidentRepository(db)
    old = repo.get("INC-001")
    assert old.affected_services == ["api"] and old.proposed_action.target == "fake-api"  # legacy single-action fields intact
    assert old.faults == [] and old.recovery_state is None and old.service_first_seen == {} and old.diagnosis_source == "llm"
    repo.set_faults("INC-001", [FaultState(fault_id="F1", root_cause="api")], "now")
    assert repo.get("INC-001").faults[0].fault_id == "F1"


def test_monitoring_keeps_when_each_service_first_failed(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "f.db")
    inc = repo.create("fake", ["db"], ["db down"], "2026-01-01T00:00:00.000+00:00")
    repo.update_findings(inc.incident_id, ["db", "api"], ["db down", "api errors"], "2026-01-01T00:01:00.000+00:00")
    repo.update_findings(inc.incident_id, ["db", "api"], ["x"], "2026-01-01T00:02:00.000+00:00")
    seen = repo.get(inc.incident_id).service_first_seen
    assert seen == {"db": "2026-01-01T00:00:00.000+00:00", "api": "2026-01-01T00:01:00.000+00:00"}  # never overwritten


async def test_a_later_failure_reports_the_new_services_and_one_incident_stays_one_incident(tmp_path: Path) -> None:
    from app.agents.monitoring_agent import MonitoringAgent
    from tests.test_monitoring_agent import FakeWorld

    world = FakeWorld()
    repo = IncidentRepository(tmp_path / "mon.db")
    system = BASE
    agent = MonitoringAgent(system, httpx.AsyncClient(transport=httpx.MockTransport(world.handler)), repo)
    world.requests = {"api": 100.0, "worker": 100.0}
    world.errors = {"api": 0.0, "worker": 100.0}
    world.health = {"api": 200, "worker": 200}
    opened = None
    for _ in range(3):
        result = await agent.check_once()
        opened = opened or result.incident_id
    assert opened and len(repo.list()) == 1
    world.errors = {"api": 100.0, "worker": 100.0}  # the api starts failing too, later
    again = await agent.check_once()
    assert again.action == "updated" and again.new_services == ["api"] and len(repo.list()) == 1  # same fault, not a second incident
    same = await agent.check_once()
    assert same.new_services == []  # a repeated alarm for services already known adds nothing


async def test_new_services_after_the_analysis_trigger_one_bounded_new_analysis(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})), world=TwoFaultWorld(db=False, api=False))
    await rig.run()  # nothing is broken now: analysed once
    orch = rig.orchestrator()
    assert not orch.reanalyze_if_new(rig.incident_id)  # nothing new
    rig.repo.update_findings(rig.incident_id, ["api", "worker", "db"], ["db down"], OPENED)
    scheduled: list[str] = []
    orch.schedule = lambda iid: scheduled.append(iid)  # type: ignore[method-assign]
    assert orch.reanalyze_if_new(rig.incident_id) and scheduled == [rig.incident_id]
    for _ in range(3):  # the bound: the analysis count may not grow without limit
        rig.repo.add_decision(rig.incident_id, "orchestrator", 1, "ok", {}, {}, OPENED)
    rig.repo.update_findings(rig.incident_id, ["api", "worker", "db"], ["x"], OPENED)
    assert not orch.reanalyze_if_new(rig.incident_id)


async def test_a_victim_shared_with_another_unrepaired_fault_does_not_fail_a_correct_repair(tmp_path: Path) -> None:
    """Real-Docker finding: the gateway fails because of BOTH faults. Repairing Redis first must not be judged by the gateway."""
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})))
    outcome = await rig.run()
    verifications = [d for d in rig.decisions("verification") if d.input_summary.get("scope") == "fault"]
    first = verifications[0].input_summary["services"]
    assert "api" not in first  # api is F2's own root: not part of F1's verdict
    assert outcome.status == "recovered" and len(rig.decisions("recovery")) == 2  # no needless second restart


async def test_a_crashed_service_without_logs_is_found_as_its_own_fault_by_a_read_only_test() -> None:
    """Real-Docker finding: a stopped container has no logs to show its own cause; the unanswered health check does."""
    from app.agents.diagnosis_agent import DiagnosisAgent

    class CrashedApi(TwoFaultWorld):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.test":
                raise httpx.ConnectError("connection refused")
            return super().handler(request)

    world = CrashedApi(db=True, api=False)
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    inc = IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=["api", "worker"], symptoms=["x"], detected_at="t", updated_at="t")
    run = await DiagnosisAgent(multi(), http, ScriptedLLM()).run(inc)
    assert run.multi and [f.root_cause for f in run.faults] == ["db", "api"]
    assert any(e.id == "probe:api:health" and "unreachable" in e.summary for e in run.evidence)
    assert "api" in {c.service for c in run.result.candidates}  # the candidate list now names both causes, each with evidence
    assert all(c.evidence_ids for c in run.result.candidates)


async def test_failures_that_return_after_a_recovered_verdict_start_a_new_analysis_and_keep_the_first_cause_as_f1(tmp_path: Path) -> None:
    """Real-Docker finding: a second cause hidden behind the first one (its service was already failing as a victim)."""
    from datetime import datetime, timedelta, timezone

    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]), world=TwoFaultWorld(db=True, api=False))
    await rig.run()  # the db is repaired and verified: "recovered"
    orch = rig.orchestrator()
    scheduled: list[str] = []
    orch.schedule = lambda iid: scheduled.append(iid)  # type: ignore[method-assign]
    assert not orch.reanalyze_if_new(rig.incident_id)  # the verdict is fresh: the metric window may still show old errors
    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="milliseconds")
    with __import__("contextlib").closing(__import__("sqlite3").connect(rig.repo.db_path)) as conn, conn:
        conn.execute("UPDATE agent_decisions SET created_at = ? WHERE agent = 'orchestrator'", (old,))
    assert orch.reanalyze_if_new(rig.incident_id) and scheduled == [rig.incident_id]
    seeded = rig.stored().faults
    assert [(f.fault_id, f.root_cause, f.status) for f in seeded] == [("F1", "db", "recovered")] and "seeded" in seeded[0].notes[0]
    # a verdict that was NOT "recovered" has been investigated already: nothing new to look at
    rig.repo.add_decision(rig.incident_id, "orchestrator", 1, "ok", {}, {"result": "partially_recovered"}, old, round=3)
    assert not orch.reanalyze_if_new(rig.incident_id)


async def test_after_a_failed_repair_a_remaining_failing_service_the_model_did_not_name_becomes_a_fault() -> None:
    """Real-Docker finding (inventory latency + order errors): the order errors hid the slow inventory, the first repair fixed inventory,
    and the second round still blamed inventory (stale log) although only order was failing. Without a prior action nothing changes."""
    from app.agents.diagnosis_agent import DiagnosisAgent

    http = httpx.AsyncClient(transport=httpx.MockTransport(TwoFaultWorld(db=False, api=True).handler))
    fresh = IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=["api"], symptoms=["x"], detected_at="t", updated_at="t")
    stale = json.dumps({"candidates": [{"service": "db", "reason": "stale log of the cause that was already repaired", "evidence_ids": ["api-LOG-1"], "confidence": 0.8}], "uncertainties": []})
    system = multi()
    system.analysis.hypothesis_testing = False  # the model's ranking stands as it is (the hypothesis tests would add the failing service by themselves)
    before = await DiagnosisAgent(system, http, ScriptedLLM(diagnosis=[stale])).run(fresh)
    assert not before.multi  # first round, one failing service: the single-cause path, as always
    after_repair = fresh.model_copy(update={"recovery_status": "not_started", "proposed_action": ProposedAction(type="restart", target="fake-db")})
    run = await DiagnosisAgent(system, http, ScriptedLLM(diagnosis=[stale])).run(after_repair)
    assert run.multi and "api" in {c.service for c in run.result.candidates}
    assert [f.root_cause for f in run.faults] == ["api"]
