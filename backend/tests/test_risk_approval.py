"""Risk classification, human approval, expiry and exactly-once execution (fake Docker and HTTP, no real Docker)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.agents.risk import assess_risk
from app.database.approvals import ApprovalStore
from app.main import create_app
from app.schemas.incident import ProposedAction
from app.schemas.system import SystemConfig
from tests.test_analysis_agents import ScriptedLLM
from tests.test_recovery_pipeline import RESTART_DB, Rig, forced_plan, incident_with, make_system

pytestmark = pytest.mark.anyio


def system_with(auto: str = "high", timeout_s: float = 5.0, **service_overrides: dict) -> SystemConfig:
    data = make_system().model_dump(mode="json")
    data["safety"]["risk"] = {"auto_approve_up_to": auto, "approval_timeout_s": timeout_s}
    for service in data["services"]:
        service.update(service_overrides.get(service["id"], {}))
    return SystemConfig.model_validate(data)


def orchestrator(rig: Rig, store: ApprovalStore | None) -> Orchestrator:
    return Orchestrator(
        SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=store, approval_poll_s=0.01
    )


async def pending(store: ApprovalStore, timeout: float = 5.0):  # type: ignore[no-untyped-def]
    for _ in range(int(timeout / 0.02)):
        found = store.list("pending")
        if found:
            return found[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval was requested")


# --- risk levels ----------------------------------------------------------------------------


def test_risk_levels_follow_the_system_definition_not_the_model() -> None:
    system = system_with(api={"criticality": "low"})
    db = assess_risk(system, incident_with(RESTART_DB))
    assert db.level == "high" and {f.name for f in db.factors} >= {"action_type", "service_criticality", "blast_radius", "stateful_component"}
    api = assess_risk(system, incident_with(ProposedAction(type="restart", target="fake-api"), candidates=["api"]))
    assert api.level == "low" and api.decision == "auto"
    assert api.expected_impact


def test_extra_risk_points_for_uncertainty_and_retries() -> None:
    system = system_with(api={"criticality": "low"})
    base = incident_with(ProposedAction(type="restart", target="fake-api"), candidates=["api"])
    plain = assess_risk(system, base)
    assert assess_risk(system, base.model_copy(update={"diagnosis_inconclusive": True})).points == plain.points + 2
    assert assess_risk(system, base, recovery_attempts_used=1).points == plain.points + 1
    other_top = incident_with(ProposedAction(type="restart", target="fake-api"), candidates=["db", "api"])
    assert "not_top_candidate" in {f.name for f in assess_risk(system, other_top).factors}


def test_policy_violations_are_unacceptable_whatever_the_model_says() -> None:
    system = system_with()
    wrong_action = incident_with(ProposedAction(type="rollback_config", target="fake-db"))  # fake-db only allows restart
    risk = assess_risk(system, wrong_action)
    assert risk.level == "unacceptable" and risk.decision == "rejected"
    protected = make_system(safety={"protected_services": ["db"]})
    assert assess_risk(protected, incident_with(RESTART_DB)).level == "unacceptable"
    assert assess_risk(system, incident_with(ProposedAction(type="no_action"))) is None


def test_approval_thresholds_are_configurable() -> None:
    incident = incident_with(RESTART_DB)  # high
    assert assess_risk(system_with("high"), incident).decision == "auto"
    assert assess_risk(system_with("medium"), incident).decision == "approval_required"
    assert assess_risk(system_with("low"), incident).decision == "approval_required"


# --- the pipeline ---------------------------------------------------------------------------


async def test_low_risk_allowed_action_runs_automatically_with_a_report(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, system_with("high"))
    outcome = await orchestrator(rig, store).analyze(rig.incident.incident_id)
    assert outcome.status == "recovered" and rig.docker.restarted == ["fake-db"]
    assert "approval" not in rig.agents() and store.list() == []
    final = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "orchestrator")
    report = final.output["recovery_report"]
    assert report["risk_before"]["level"] == "high" and report["approval"] is None
    assert report["action_executed"] and report["verified_healthy"] is True and report["risk_after"].startswith("resolved")


async def test_risky_action_waits_for_a_human_and_runs_exactly_once(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, system_with("medium"))  # db restart is high -> approval needed
    task = asyncio.create_task(orchestrator(rig, store).analyze(rig.incident.incident_id))
    request = await pending(store)
    assert request.risk["level"] == "high" and request.action == {"type": "restart", "target": "fake-db"}
    assert rig.repo.get(rig.incident.incident_id).safety_decision == "awaiting_approval"
    assert rig.docker.restarted == []  # nothing runs while waiting
    assert store.decide(request.approval_id, True, "betul", "looks right")
    assert not store.decide(request.approval_id, False, "mallory")  # a second decision cannot flip it
    outcome = await asyncio.wait_for(task, 10)
    assert outcome.status == "recovered" and rig.docker.restarted == ["fake-db"]
    assert rig.agents() == ["diagnosis", "planning", "safety", "approval", "recovery", "verification", "orchestrator"]
    approval = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "approval")
    assert approval.output["decision"] == "approved" and approval.output["decided_by"] == "betul"
    stored = store.get(request.approval_id)
    assert stored.status == "approved" and stored.consumed and stored.note == "looks right"
    assert not store.consume(request.approval_id)  # the approval is spent
    assert not store.claim_execution(rig.incident.incident_id, 1, "restart:fake-db")  # and so is the action


async def test_human_rejection_stops_everything(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, system_with("low"))
    task = asyncio.create_task(orchestrator(rig, store).analyze(rig.incident.incident_id))
    request = await pending(store)
    assert store.decide(request.approval_id, False, "betul", "not now")
    outcome = await asyncio.wait_for(task, 10)
    assert outcome.status == "approval_denied"
    assert rig.docker.restarted == [] and rig.executor_log() == []
    assert rig.stored().safety_decision == "rejected" and rig.stored().recovery_status == "not_started"
    assert "recovery" not in rig.agents()
    report = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "orchestrator").output["recovery_report"]
    assert report["action_executed"] is False and report["risk_after"] == "no action was taken"


async def test_unanswered_request_expires_and_nothing_runs(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, system_with("low", timeout_s=0.2))
    outcome = await asyncio.wait_for(orchestrator(rig, store).analyze(rig.incident.incident_id), 10)
    assert outcome.status == "approval_expired"
    assert rig.docker.restarted == []
    request = store.list()[0]
    assert request.status == "expired"
    assert not store.decide(request.approval_id, True, "late")  # approving after the deadline is refused
    assert store.get(request.approval_id).status == "expired"


async def test_required_approval_without_an_approval_store_fails_closed(tmp_path: Path) -> None:
    rig = Rig(tmp_path, system_with("low"))
    outcome = await orchestrator(rig, None).analyze(rig.incident.incident_id)
    assert outcome.status == "approval_denied" and rig.docker.restarted == []


async def test_unacceptable_risk_is_rejected_by_safety(tmp_path: Path) -> None:
    llm = ScriptedLLM(planning=[forced_plan("rollback_config", "fake-db")])
    rig = Rig(tmp_path, system_with("high"), llm)
    outcome = await orchestrator(rig, ApprovalStore(tmp_path / "rig.db")).analyze(rig.incident.incident_id)
    assert outcome.status == "stopped_by_safety" and rig.docker.restarted == []
    safety = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "safety")
    assert any("risk_acceptable" in r for r in safety.output["reasons"]) and safety.output["risk"]["level"] == "unacceptable"


async def test_cancelling_the_analysis_cancels_the_request(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, system_with("low"))
    task = asyncio.create_task(orchestrator(rig, store).analyze(rig.incident.incident_id))
    request = await pending(store)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.get(request.approval_id).status == "cancelled" and rig.docker.restarted == []


def test_restart_cancels_old_pending_requests(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "x.db")
    a = store.request("INC-001", 1, {"type": "restart"}, {"level": "high"}, 60)
    assert store.cancel_pending("restart") == 1 and store.get(a.approval_id).status == "cancelled"
    assert not store.decide(a.approval_id, True, "x")


# --- API ------------------------------------------------------------------------------------


def test_api_lists_decides_and_refuses_a_second_decision(tmp_path: Path) -> None:
    from app.database.incidents import IncidentRepository

    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    repo = IncidentRepository(tmp_path / "api.db")
    store = ApprovalStore(repo.db_path)
    first = store.request("INC-001", 1, {"type": "restart", "target": "demo-redis"}, {"level": "high"}, 60)
    second = store.request("INC-002", 1, {"type": "restart", "target": "demo-redis"}, {"level": "high"}, 60)
    app = create_app(registry=SystemRegistry({}), http=http, incidents=repo)

    with TestClient(app, client=("127.0.0.1", 9)) as client:
        # the lifespan cancels requests nobody is waiting for any more (a restart); new ones are made afterwards
        assert client.get("/api/approvals?status=pending").json() == []
        assert client.get(f"/api/approvals/{first.approval_id}").json()["status"] == "cancelled"
        live = store.request("INC-003", 1, {"type": "restart", "target": "demo-redis"}, {"level": "high"}, 60)
        assert [a["approval_id"] for a in client.get("/api/approvals?status=pending").json()] == [live.approval_id]
        ok = client.post(f"/api/approvals/{live.approval_id}/approve", json={"decided_by": "betul", "note": "ok"})
        assert ok.status_code == 200 and ok.json()["status"] == "approved" and ok.json()["decided_by"] == "betul"
        assert client.post(f"/api/approvals/{live.approval_id}/reject").status_code == 409  # already decided
        assert client.post("/api/approvals/APR-none/approve").status_code == 404
        assert client.get("/api/approvals?status=bogus").status_code == 422
        bad = client.post(f"/api/approvals/{live.approval_id}/approve", json={"decided_by": "<script>"})
        assert bad.status_code == 422
    assert second.approval_id  # (created but cancelled with the others at startup)


def test_api_refuses_remote_deciders_and_wrong_tokens(tmp_path: Path) -> None:
    from app.database.incidents import IncidentRepository

    def run(local: bool, token: str | None, header: dict[str, str]) -> int:
        repo = IncidentRepository(tmp_path / f"{local}{token}{len(header)}.db")
        app = create_app(registry=SystemRegistry({}), http=httpx.AsyncClient(), incidents=repo, approver_token=token)
        with TestClient(app, client=("127.0.0.1", 1) if local else ("203.0.113.5", 1)) as client:
            live = ApprovalStore(repo.db_path).request("INC-001", 1, {"type": "restart"}, {"level": "high"}, 60)
            return client.post(f"/api/approvals/{live.approval_id}/approve", headers=header).status_code

    assert run(local=False, token=None, header={}) == 403  # remote, no token configured
    assert run(local=True, token="s3cret", header={}) == 403  # a token is configured: it is always required
    assert run(local=True, token="s3cret", header={"X-Approver-Token": "wrong"}) == 403
    assert run(local=False, token="s3cret", header={"X-Approver-Token": "s3cret"}) == 200
    assert run(local=True, token=None, header={}) == 200


def test_api_refuses_approvals_sent_by_a_foreign_web_page(tmp_path: Path) -> None:
    from app.database.incidents import IncidentRepository

    repo = IncidentRepository(tmp_path / "origin.db")
    app = create_app(registry=SystemRegistry({}), http=httpx.AsyncClient(), incidents=repo)
    with TestClient(app, client=("127.0.0.1", 1)) as client:
        live = ApprovalStore(repo.db_path).request("INC-001", 1, {"type": "restart"}, {"level": "high"}, 60)
        evil = client.post(f"/api/approvals/{live.approval_id}/approve", headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403
        assert ApprovalStore(repo.db_path).get(live.approval_id).status == "pending"  # nothing was decided
        mine = client.post(f"/api/approvals/{live.approval_id}/reject", headers={"Origin": "http://127.0.0.1:5173"})
        assert mine.status_code == 200
