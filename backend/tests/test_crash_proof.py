"""Crash-proof orchestration: checkpoints, resume after a restart, reconciliation, idempotency, locks (fake Docker and HTTP, no Docker).

A "crash" is a ``BaseException`` raised inside a node: it passes every ``except Exception`` of the agents and leaves the run exactly as a
killed process would (unfinished, lease not released). A new Orchestrator on the same database is "the backend after the restart".
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.database.approvals import ApprovalStore
from app.database.incidents import IncidentRepository
from app.durability import DurabilityStore, display_state
from app.main import create_app
from app.schemas.system import SystemConfig
from app.tools.executor_client import ExecutorClient, ExecutorResult, ExecutorUnavailable
from tests.test_multi_fault import MultiRig, fast, multi
from tests.test_recovery_pipeline import Rig, make_system

pytestmark = pytest.mark.anyio

LEASE_S = 0.12


class SimulatedCrash(BaseException):
    """The process died here."""


def durable(system: SystemConfig, **overrides: Any) -> SystemConfig:
    data = system.model_dump(mode="json")
    data["durability"].update({"lease_s": LEASE_S, "lock_ttl_s": 5, **overrides})
    return SystemConfig.model_validate(data)


class Crashing(Orchestrator):
    """An Orchestrator that dies when a chosen node starts (``when='before'``) or right after it did its work (``when='after'``)."""

    def __init__(self, *args: Any, crash_at: str | None = None, when: str = "before", **kwargs: Any) -> None:
        self._crash_at, self._when, self.crashed = crash_at, when, False
        super().__init__(*args, **kwargs)

    def _durable_node(self, name, fn):  # type: ignore[no-untyped-def]
        async def wrapped(state):  # type: ignore[no-untyped-def]
            if name == self._crash_at and self._when == "before" and not self.crashed:
                self.crashed = True
                raise SimulatedCrash(name)
            result = await fn(state)
            if name == self._crash_at and self._when == "after" and not self.crashed:
                self.crashed = True
                raise SimulatedCrash(name)
            return result

        return super()._durable_node(name, wrapped)


def build(rig: Rig, cls: type[Orchestrator] = Orchestrator, executor: Any = None, approvals: ApprovalStore | None = None, **kwargs: Any) -> Orchestrator:
    return cls(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, executor or rig.executor, approvals=approvals, approval_poll_s=0.01, **kwargs)


async def crash_and_restart(rig: Rig, stage: str, when: str = "before", executor: Any = None, approvals: ApprovalStore | None = None):  # type: ignore[no-untyped-def]
    first = build(rig, Crashing, executor, approvals, crash_at=stage, when=when)
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident.incident_id)
    await asyncio.sleep(LEASE_S * 2)  # nobody refreshes the lease any more
    second = build(rig, Orchestrator, None, approvals)
    return first, second


def run_of(rig: Rig):  # type: ignore[no-untyped-def]
    return DurabilityStore(rig.repo.db_path).latest_run(rig.incident.incident_id)


# --- checkpoints ----------------------------------------------------------------------------


def test_a_checkpoint_is_saved_and_loaded_back_intact(tmp_path: Path) -> None:
    store = DurabilityStore(tmp_path / "d.db")
    run = store.start_run("INC-001", "w1", 5)
    store.save_checkpoint(run.run_id, "INC-001", "diagnosis", "enter", {"incident_id": "INC-001", "round": 2, "evidence": [{"id": "x"}]})
    cp, skipped = store.latest_checkpoint(run.run_id)
    assert skipped == 0 and cp is not None and cp.stage == "diagnosis" and cp.state["round"] == 2 and cp.state["evidence"] == [{"id": "x"}]


def test_a_damaged_checkpoint_is_skipped_never_trusted(tmp_path: Path) -> None:
    store = DurabilityStore(tmp_path / "d.db")
    run = store.start_run("INC-001", "w1", 5)
    store.save_checkpoint(run.run_id, "INC-001", "diagnosis", "exit", {"incident_id": "INC-001", "round": 1})
    store.save_checkpoint(run.run_id, "INC-001", "planning", "enter", {"incident_id": "INC-001", "round": 1})
    with sqlite3.connect(store.db_path) as conn:  # bit rot in the newest row, and a hand-edited state in the one before it
        conn.execute("UPDATE orchestration_checkpoints SET state = '{\"incident_id\": \"INC-001\", \"round\": 99}' WHERE stage = 'planning'")
    cp, skipped = store.latest_checkpoint(run.run_id)
    assert skipped == 1 and cp is not None and cp.stage == "diagnosis" and cp.state["round"] == 1
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE orchestration_checkpoints SET state = 'not json at all'")
    assert store.latest_checkpoint(run.run_id) == (None, 2)


def test_an_old_database_without_the_new_tables_keeps_working(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:  # the schema of the first phases: no durability tables at all
        conn.executescript("CREATE TABLE incidents (seq INTEGER PRIMARY KEY AUTOINCREMENT, incident_id TEXT NOT NULL UNIQUE, system_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',"
                           " affected_services TEXT NOT NULL DEFAULT '[]', symptoms TEXT NOT NULL DEFAULT '[]', root_cause_candidates TEXT NOT NULL DEFAULT '[]', proposed_action TEXT,"
                           " safety_decision TEXT NOT NULL DEFAULT 'pending', recovery_status TEXT NOT NULL DEFAULT 'not_started', verification_status TEXT NOT NULL DEFAULT 'not_started',"
                           " detected_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT);"
                           "INSERT INTO incidents (incident_id, system_id, detected_at, updated_at) VALUES ('INC-001', 'fake', 't', 't');")
    repo = IncidentRepository(db)
    assert repo.get("INC-001") is not None  # the old row is read after the existing migrations
    store = DurabilityStore(db)
    assert store.latest_run("INC-001") is None and store.list_runs() == []
    assert store.start_run("INC-001", "w1", 5) is not None
    assert repo.get("INC-001") is not None  # nothing of the old data was touched


# --- resume after a restart, stage by stage -------------------------------------------------


async def test_a_clean_run_leaves_a_finished_run_with_checkpoints(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system()))
    outcome = await build(rig).analyze(rig.incident.incident_id)
    run = run_of(rig)
    store = DurabilityStore(rig.repo.db_path)
    assert outcome.status == "recovered" and run.status == "recovered" and run.finished_at and run.resume_count == 0
    stages = [c["stage"] for c in reversed(store.checkpoints(run.run_id))]
    assert stages[0] == "diagnosis" and "recovery" in stages and stages[-1] == "verification"
    [action] = store.list_actions(rig.incident.incident_id)
    assert action.status == "executed" and action.action_id.startswith("ACT-") and store.locks() == []  # the service lock was given back


@pytest.mark.parametrize("stage", ["diagnosis", "planning", "safety", "verification"])
async def test_a_restart_during_a_read_only_stage_continues_and_still_repairs_once(tmp_path: Path, stage: str) -> None:
    rig = Rig(tmp_path, durable(make_system()))
    first, second = await crash_and_restart(rig, stage)
    assert run_of(rig).status == "running" and display_state(run_of(rig), lease_live=False) == "interrupted"  # what the dashboard shows meanwhile
    assert second.resume_interrupted() == 1
    await asyncio.gather(*second._tasks)
    run = run_of(rig)
    assert run.status == "recovered" and run.resume_count == 1
    assert rig.docker.restarted == ["fake-db"]  # the repair happened exactly once, whatever stage died
    final = [d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "orchestrator"][-1]
    assert final.output["result"] == "recovered" and final.output["resumed"] is True


async def test_a_run_that_finished_a_stage_before_the_crash_does_not_repeat_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system()))
    first, second = await crash_and_restart(rig, "planning", when="after")  # planning did its work; the crash came before the checkpoint after it
    diagnoses = len([d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "diagnosis"])
    await second.analyze(rig.incident.incident_id)
    agents = [d.agent for d in rig.repo.list_decisions(rig.incident.incident_id)]
    assert agents.count("diagnosis") == diagnoses == 1  # not diagnosed again
    assert run_of(rig).status == "recovered"


async def test_a_run_whose_last_stage_was_finished_is_only_closed(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system()))
    first, second = await crash_and_restart(rig, "verification", when="after")  # verified, then died before the final bookkeeping
    # the exit checkpoint of "verification" was not written (the crash came first): verification runs again (read-only) and the run is closed
    await second.analyze(rig.incident.incident_id)
    assert run_of(rig).status == "recovered" and rig.docker.restarted == ["fake-db"]


async def test_a_restart_while_a_person_was_asked_asks_again_and_never_reuses_the_old_approval(tmp_path: Path) -> None:
    system = durable(make_system())
    data = system.model_dump(mode="json")
    data["safety"]["risk"] = {"auto_approve_up_to": "medium", "approval_timeout_s": 5}  # restarting the db is high risk: a person must say yes
    system = SystemConfig.model_validate(data)
    rig = Rig(tmp_path, system)
    store = KillableStore(rig.repo.db_path)
    first = build(rig, Orchestrator, None, store)
    task = asyncio.create_task(first.analyze(rig.incident.incident_id))
    for _ in range(200):
        if store.list("pending"):
            break
        await asyncio.sleep(0.02)
    old = store.list("pending")[0]
    assert run_of(rig).status == "awaiting_approval" and rig.docker.restarted == []
    store.kill = True  # the process dies while it waits: no cancellation handler runs, the request just stays "pending" in the database
    assert isinstance((await asyncio.gather(task, return_exceptions=True))[0], SimulatedCrash)
    assert store.get(old.approval_id).status == "pending"
    store2 = ApprovalStore(rig.repo.db_path)
    await asyncio.sleep(LEASE_S * 2)
    second = build(rig, Orchestrator, None, store2)
    resumed = asyncio.create_task(second.analyze(rig.incident.incident_id))
    for _ in range(200):
        pending = [a for a in store2.list("pending") if a.approval_id != old.approval_id]
        if pending:
            break
        await asyncio.sleep(0.02)
    assert store2.get(old.approval_id).status == "cancelled"  # the old request cannot be approved any more
    assert not store2.decide(old.approval_id, True, "late-clicker")
    assert rig.docker.restarted == []  # still nothing ran
    new = pending[0]
    assert new.approval_id != old.approval_id and store2.decide(new.approval_id, True, "betul")
    outcome = await resumed
    assert outcome.status == "recovered" and rig.docker.restarted == ["fake-db"]


class KillableStore(ApprovalStore):
    kill = False

    def expire_due(self, now: str | None = None) -> int:
        if self.kill:
            raise SimulatedCrash("the process died while waiting for a person")
        return super().expire_due(now)


# --- recovery in flight ---------------------------------------------------------------------


class CrashingExecutor:
    """Wraps the real (fake-Docker) executor client. ``mode``: 'after_apply' = the action happens, then the process dies before the answer
    is recorded; 'before_apply' = the process dies before the request leaves."""

    def __init__(self, inner: ExecutorClient, mode: str) -> None:
        self.inner, self.mode = inner, mode
        self.sent: list[str | None] = []

    async def container_info(self, name: str):  # type: ignore[no-untyped-def]
        return await self.inner.container_info(name)

    async def action_status(self, action_id: str):  # type: ignore[no-untyped-def]
        return await self.inner.action_status(action_id)

    async def execute(self, action: str, target: str | None, incident_id: str, action_id: str | None = None, grant: str | None = None) -> ExecutorResult:
        if self.mode == "before_apply":
            raise SimulatedCrash("before the request left")
        self.sent.append(action_id)
        result = await self.inner.execute(action, target, incident_id, action_id, grant=grant)
        raise SimulatedCrash("after the executor acted")


async def test_a_crash_after_the_action_was_applied_is_found_in_the_executor_audit_and_never_repeated(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system()))
    crashing = CrashingExecutor(rig.executor, "after_apply")
    first = build(rig, Orchestrator, crashing)
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident.incident_id)
    assert rig.docker.restarted == ["fake-db"]  # it really happened
    store = DurabilityStore(rig.repo.db_path)
    assert [a.status for a in store.list_actions(rig.incident.incident_id)] == ["executing"]  # ...and the backend never learned of it
    await asyncio.sleep(LEASE_S * 2)
    outcome = await build(rig).analyze(rig.incident.incident_id)
    assert rig.docker.restarted == ["fake-db"]  # NOT restarted a second time
    assert outcome.status == "recovered" and run_of(rig).status == "recovered"
    assert [a.status for a in store.list_actions(rig.incident.incident_id)] == ["executed"]
    assert len([r for r in rig.executor_log() if r.action == "restart"]) == 1


async def test_a_crash_before_the_request_left_is_proven_by_the_executor_and_the_action_is_then_run(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system()))
    first = build(rig, Orchestrator, CrashingExecutor(rig.executor, "before_apply"))
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident.incident_id)
    assert rig.docker.restarted == []
    await asyncio.sleep(LEASE_S * 2)
    outcome = await build(rig).analyze(rig.incident.incident_id)
    store = DurabilityStore(rig.repo.db_path)
    assert outcome.status == "recovered" and rig.docker.restarted == ["fake-db"]
    statuses = sorted(a.status for a in store.list_actions(rig.incident.incident_id))
    assert statuses == ["executed", "not_applied"]  # the executor had never heard of the first id: only then was a second one started


class MuteExecutor(CrashingExecutor):
    """The executor applied the action and then cannot be asked any more (down, or its audit log is gone)."""

    async def action_status(self, action_id: str):  # type: ignore[no-untyped-def]
        raise ExecutorUnavailable("executor is down")


async def test_when_the_outcome_cannot_be_found_out_nothing_is_repeated_and_a_person_is_asked(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system(), reconcile_unknown="verify"))
    first = build(rig, Orchestrator, MuteExecutor(rig.executor, "after_apply"))
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident.incident_id)
    rig.world.broken = True  # whatever the action did, the system is still broken now
    await asyncio.sleep(LEASE_S * 2)
    outcome = await build(rig, Orchestrator, MuteExecutor(rig.executor, "after_apply")).analyze(rig.incident.incident_id)
    run = run_of(rig)
    assert outcome.status == "reconciliation_required" and run.status == "reconciliation_required" and run.finished_at is None
    assert rig.docker.restarted == ["fake-db"]  # not executed again
    store = DurabilityStore(rig.repo.db_path)
    assert [a.status for a in store.list_actions(rig.incident.incident_id)] == ["unknown"]  # asked, and nobody could say
    # nobody resumes it automatically (no restart loop on an unknown outcome)...
    await asyncio.sleep(LEASE_S * 2)
    assert build(rig).resume_interrupted() == 0
    # ...and nothing else may touch that service until a person has said what happened
    rec, blocking = store.begin_action("INC-099", 1, "restart", "fake-db", "w9")
    assert rec is None and blocking is not None and blocking.status == "unknown"


async def test_an_unknown_outcome_followed_by_a_healthy_system_is_closed_but_flagged(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system(), reconcile_unknown="verify"))
    first = build(rig, Orchestrator, MuteExecutor(rig.executor, "after_apply"))
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident.incident_id)
    rig.world.broken = False  # the restart did work (or something else fixed it): verification will see a healthy system
    await asyncio.sleep(LEASE_S * 2)
    outcome = await build(rig, Orchestrator, MuteExecutor(rig.executor, "after_apply")).analyze(rig.incident.incident_id)
    store = DurabilityStore(rig.repo.db_path)
    assert outcome.status == "recovered" and rig.docker.restarted == ["fake-db"]
    assert [a.status for a in store.list_actions(rig.incident.incident_id)] == ["reconciled"]  # honest: "outcome unconfirmed"
    assert "closed by reconciliation" in run_of(rig).note



class LostAnswerExecutor(CrashingExecutor):
    """The request is sent and the answer is lost (the executor died mid-call); afterwards nobody can say what happened. ``applied``:
    whether the executor really carried the action out before it died."""

    def __init__(self, inner: ExecutorClient, applied: bool) -> None:
        super().__init__(inner, "lost_answer")
        self.applied = applied

    async def execute(self, action: str, target: str | None, incident_id: str, action_id: str | None = None, grant: str | None = None) -> ExecutorResult:
        self.sent.append(action_id)
        if self.applied:
            await self.inner.execute(action, target, incident_id, action_id, grant=grant)
        raise ExecutorUnavailable("ReadError: the executor closed the connection")

    async def action_status(self, action_id: str):  # type: ignore[no-untyped-def]
        raise ExecutorUnavailable("executor is down")


def person_reconciles(rig: Rig, resolution: str) -> str:
    """What POST /api/orchestration/runs/{run}/reconcile does: the unknown action gets the person's answer, the hold is released."""
    store = DurabilityStore(rig.repo.db_path)
    run = run_of(rig)
    assert run.status == "reconciliation_required"
    (action,) = store.unresolved_actions(rig.incident.incident_id)
    store.finish_action(action.action_id, "executed" if resolution == "action_applied" else "not_applied", f"reconciled by a person: {resolution}")
    assert store.release_hold(run.run_id)
    return action.action_id


async def test_after_a_person_says_the_unknown_action_did_not_happen_the_resumed_run_repairs_the_system(tmp_path: Path) -> None:
    """Found on the live system (executor_killed_mid_action): the answer was lost in the SAME process, the run stopped at the exit of
    'recovery' with "reconciliation required". After a person's reconciliation the resumed run read that stale checkpoint, ended at
    once and asked the person again: the repair could never go on."""
    rig = Rig(tmp_path, durable(make_system()))
    lost = LostAnswerExecutor(rig.executor, applied=False)
    outcome = await build(rig, Orchestrator, lost).analyze(rig.incident.incident_id)
    assert outcome.status == "reconciliation_required" and rig.docker.restarted == []
    first_id = person_reconciles(rig, "action_not_applied")
    await asyncio.sleep(LEASE_S * 2)
    outcome = await build(rig).analyze(rig.incident.incident_id)
    store = DurabilityStore(rig.repo.db_path)
    assert outcome.status == "recovered" and run_of(rig).status == "recovered"
    assert rig.docker.restarted == ["fake-db"]  # the repair is carried out now, once
    statuses = {a.action_id: a.status for a in store.list_actions(rig.incident.incident_id)}
    assert statuses[first_id] == "not_applied" and sorted(statuses.values()) == ["executed", "not_applied"]  # a NEW action id did it


async def test_after_a_person_says_the_unknown_action_did_happen_it_is_verified_and_never_repeated(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system(), reconcile_unknown="hold"))
    lost = LostAnswerExecutor(rig.executor, applied=True)
    outcome = await build(rig, Orchestrator, lost).analyze(rig.incident.incident_id)
    assert outcome.status == "reconciliation_required" and rig.docker.restarted == ["fake-db"]  # it did happen; the backend cannot know
    person_reconciles(rig, "action_applied")
    await asyncio.sleep(LEASE_S * 2)
    outcome = await build(rig).analyze(rig.incident.incident_id)
    assert outcome.status == "recovered" and run_of(rig).status == "recovered"
    assert rig.docker.restarted == ["fake-db"]  # straight to verification: NOT restarted a second time
    assert [a.status for a in DurabilityStore(rig.repo.db_path).list_actions(rig.incident.incident_id)] == ["executed"]


# --- idempotency and concurrency ------------------------------------------------------------


def test_the_executor_refuses_a_repeated_action_id(tmp_path: Path) -> None:
    from executor.app import create_app as create_executor_app
    from tests.test_recovery_pipeline import EXECUTOR_POLICY
    from tests.test_recovery_executor import FakeDocker
    from executor.audit import AuditLog

    docker = FakeDocker()
    docker.containers = {"fake-db": {"faultproof.managed": "true"}}
    from tests.grant_helpers import GrantingClient, verifier
    client = GrantingClient(create_executor_app(policy=EXECUTOR_POLICY, docker=docker, audit=AuditLog(tmp_path / "a.db"), grants=verifier()))
    body = {"action": "restart", "target": "fake-db", "incident_id": "INC-001", "action_id": "ACT-abcdef123456"}
    assert client.post("/actions", json=body).json()["status"] == "executed"
    again = client.post("/actions", json=body).json()
    assert again["status"] == "noop" and "duplicate action_id" in again["detail"] and docker.restarted == ["fake-db"]
    assert client.get("/actions/ACT-abcdef123456").json() == {**client.get("/actions/ACT-abcdef123456").json(), "found": True, "status": "executed"}
    assert client.get("/actions/ACT-neverseen00").json()["found"] is False
    assert client.get("/actions/..%2f..").status_code in (404, 422)
    assert client.post("/actions", json={**body, "action_id": "x; rm -rf /"}).status_code == 422  # the id is validated like everything else


def test_the_same_action_cannot_be_started_twice_but_a_failed_one_may_be_retried(tmp_path: Path) -> None:
    store = DurabilityStore(tmp_path / "d.db")
    first, _ = store.begin_action("INC-001", 1, "restart", "fake-db", "w1")
    assert first is not None
    second, blocking = store.begin_action("INC-001", 1, "restart", "fake-db", "w2")
    assert second is None and blocking.action_id == first.action_id
    store.finish_action(first.action_id, "failed", "executor said no")
    retry, _ = store.begin_action("INC-001", 1, "restart", "fake-db", "w1")
    assert retry is not None and retry.action_id != first.action_id


def test_two_incidents_cannot_work_on_the_same_service_at_once(tmp_path: Path) -> None:
    store = DurabilityStore(tmp_path / "d.db")
    assert store.acquire_lock("fake-db", "INC-001", "w1", 60) == (True, "acquired")
    assert store.acquire_lock("fake-db", "INC-001", "w1", 60)[0]  # the owner may come back
    ok, why = store.acquire_lock("fake-db", "INC-002", "w2", 60)
    assert not ok and "INC-001" in why
    assert store.acquire_lock("fake-api", "INC-002", "w2", 60)[0]  # other services are not affected
    store.release_lock("fake-db", "INC-001", "w1")
    assert store.acquire_lock("fake-db", "INC-002", "w2", 60)[0]


def test_an_expired_lock_is_taken_over_only_when_its_holder_left_nothing_unresolved(tmp_path: Path) -> None:
    store = DurabilityStore(tmp_path / "d.db")
    assert store.acquire_lock("fake-db", "INC-001", "w1", 0.01)[0]
    action, _ = store.begin_action("INC-001", 1, "restart", "fake-db", "w1")  # the holder was in the middle of an action
    import time

    time.sleep(0.05)
    ok, why = store.acquire_lock("fake-db", "INC-002", "w2", 60)
    assert not ok and "unresolved" in why
    store.finish_action(action.action_id, "executed", "")
    assert store.acquire_lock("fake-db", "INC-002", "w2", 60)[0]  # settled: the stale lock is reconciled


async def test_a_live_second_incident_is_kept_out_of_a_service_that_is_locked(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system(), lock_ttl_s=60))
    DurabilityStore(rig.repo.db_path).acquire_lock("fake-db", "INC-077", "another-worker", 60)  # another incident is repairing the db right now
    outcome = await build(rig).analyze(rig.incident.incident_id)
    assert outcome.status == "recovery_failed" and rig.docker.restarted == []
    recovery = [d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "recovery"][-1]
    assert "another recovery holds the service" in recovery.output["error"]


async def test_two_workers_never_run_the_same_incident_and_one_resumes_it(tmp_path: Path) -> None:
    # a longer lease than the other tests: with 0.12 s a busy machine (the whole suite running) let the lease of the crashed worker
    # expire before worker B even asked, so B legitimately took over and the "still busy" step could not be observed
    lease_s = 1.5
    rig = Rig(tmp_path, durable(make_system(), lease_s=lease_s))
    first = build(rig, Crashing, crash_at="planning", worker_id="worker-A")
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident.incident_id)
    b, c = build(rig, worker_id="worker-B"), build(rig, worker_id="worker-C")
    outcome = await b.analyze(rig.incident.incident_id)  # the lease of worker A is still alive: B must not start a second run
    assert outcome.status == "busy" and rig.docker.restarted == []
    await asyncio.sleep(lease_s * 2)
    results = await asyncio.gather(b.analyze(rig.incident.incident_id), c.analyze(rig.incident.incident_id))
    # Exactly one worker takes the run over. The other one either finds it busy or, on a slow machine, arrives after it finished and
    # only reports the stored result ("recovered") - it does not run anything again: one restart and one resume prove that.
    statuses = sorted(r.status for r in results)
    assert statuses in (["busy", "recovered"], ["recovered", "recovered"]), statuses
    assert rig.docker.restarted == ["fake-db"]
    assert run_of(rig).resume_count == 1


async def test_a_run_that_keeps_being_interrupted_is_not_resumed_forever(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system(), max_resumes=1))
    outcomes = []
    for attempt in range(3):
        orch = build(rig, Crashing, crash_at="planning", when="before")
        try:
            outcomes.append((await orch.analyze(rig.incident.incident_id)).status)
        except SimulatedCrash:
            outcomes.append("crashed")
        await asyncio.sleep(LEASE_S * 2)
    assert outcomes == ["crashed", "crashed", "resume_exhausted"]
    run = run_of(rig)
    assert run.status == "failed" and run.outcome == "resume_limit" and "not resumed again" in run.note and rig.docker.restarted == []


async def test_an_incident_found_by_monitoring_but_never_analysed_is_picked_up_after_a_restart(tmp_path: Path) -> None:
    rig = Rig(tmp_path, durable(make_system()))  # Monitoring opened the incident, the backend died before any agent ran
    orch = build(rig)
    orch.resume_pending()
    await asyncio.gather(*orch._tasks)
    assert run_of(rig).status == "recovered" and rig.docker.restarted == ["fake-db"]


# --- multi-fault ----------------------------------------------------------------------------


async def test_a_multi_fault_recovery_cut_off_between_two_steps_continues_with_the_second_only(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, durable(fast(multi(safety={"max_recovery_attempts": 2}))))

    def make(cls: type[Orchestrator] = Orchestrator, **kw: Any) -> Orchestrator:
        return cls(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01, **kw)

    first = make(Crashing, crash_at="multi_verify")  # both steps ran; the process died before the end-to-end check
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident_id)
    assert rig.docker.restarted == ["fake-db", "fake-api"]
    await asyncio.sleep(LEASE_S * 2)
    outcome = await make().analyze(rig.incident_id)
    assert outcome.status == "recovered" and rig.stored().recovery_state == "FULLY_RECOVERED"
    assert rig.docker.restarted == ["fake-db", "fake-api"]  # neither repair was repeated
    assert DurabilityStore(rig.repo.db_path).latest_run(rig.incident_id).resume_count == 1


async def test_multi_fault_resume_inside_the_execution_step_does_not_repeat_what_was_done(tmp_path: Path) -> None:
    rig = MultiRig(tmp_path, durable(fast(multi(safety={"max_recovery_attempts": 2}))))
    real_execute = rig.executor.execute
    calls = {"n": 0}

    async def die_on_second(action: str, target: str | None, incident_id: str, action_id: str | None = None, grant: str | None = None) -> ExecutorResult:
        calls["n"] += 1
        if calls["n"] == 2:
            raise SimulatedCrash("the second step's request never left")
        return await real_execute(action, target, incident_id, action_id, grant=grant)

    rig.executor.execute = die_on_second  # type: ignore[method-assign]
    first = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01)
    with pytest.raises(SimulatedCrash):
        await first.analyze(rig.incident_id)
    assert rig.docker.restarted == ["fake-db"]
    rig.executor.execute = real_execute  # type: ignore[method-assign]
    await asyncio.sleep(LEASE_S * 2)
    second = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01)
    outcome = await second.analyze(rig.incident_id)
    assert rig.docker.restarted.count("fake-db") == 1 and rig.docker.restarted.count("fake-api") == 1  # db once (not repeated), api once (finished)
    assert outcome.status == "recovered" and rig.stored().recovery_state == "FULLY_RECOVERED"


# --- API and regression -------------------------------------------------------------------


def test_the_api_reports_runs_states_and_the_reconciliation_endpoint_is_protected(tmp_path: Path) -> None:
    from app.schemas.system import SystemConfig as SC

    db = tmp_path / "api.db"
    repo = IncidentRepository(db)
    store = DurabilityStore(db)
    repo.create("fake", ["api"], ["api: 5xx"], "2026-01-01T00:00:00.000+00:00")
    run = store.start_run("INC-001", "w1", 60)
    store.save_checkpoint(run.run_id, "INC-001", "diagnosis", "enter", {"incident_id": "INC-001", "round": 1})
    action, _ = store.begin_action("INC-001", 1, "restart", "fake-db", "w1")
    store.hold_run(run.run_id, "reconciliation_required", "an action has an unknown outcome")
    with TestClient(create_app(registry=SystemRegistry({}), incidents=repo, approver_token="secret")) as client:
        listing = client.get("/api/orchestration/runs").json()
        assert listing[0]["state"] == "reconciliation_required" and listing[0]["incident_id"] == "INC-001"
        summary = client.get("/api/orchestration/summary").json()
        assert summary["counts"]["reconciliation_required"] == 1 and summary["unresolved_actions"][0]["action_id"] == action.action_id
        detail = client.get("/api/orchestration/incidents/INC-001").json()
        assert detail["run"]["state"] == "reconciliation_required" and detail["checkpoints"][0]["stage"] == "diagnosis" and detail["actions"][0]["status"] == "executing"
        body = {"resolution": "action_not_applied", "decided_by": "betul"}
        assert client.post(f"/api/orchestration/runs/{run.run_id}/reconcile", json=body).status_code == 403  # needs the approver token
        done = client.post(f"/api/orchestration/runs/{run.run_id}/reconcile", json=body, headers={"x-approver-token": "secret"})
        assert done.status_code == 200 and done.json()["new_action_status"] == "not_applied"
        assert client.post(f"/api/orchestration/runs/{run.run_id}/reconcile", json=body, headers={"x-approver-token": "secret"}).status_code == 409  # only once
    assert store.get_action(action.action_id).status == "not_applied" and store.get_run(run.run_id).status == "interrupted"


async def test_the_old_recovery_flow_is_unchanged_without_any_crash(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system())  # default durability settings, no approvals store: the pre-existing pipeline
    outcome = await build(rig).analyze(rig.incident.incident_id)
    assert outcome.status == "recovered" and rig.agents() == ["diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"]
