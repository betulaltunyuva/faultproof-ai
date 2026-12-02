"""Chaos Lab: fake driver and fake agent pipeline only. Nothing here touches Docker or the network."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.api.chaos import LabAccess
from app.chaos.catalog import load_catalog
from app.chaos.lab import ChaosLab, LabBusy, LabError, stages_from_state
from app.chaos.models import LabFault, LabScenario
from app.chaos.store import ChaosStore
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.schemas.incident import ProposedAction, RootCauseCandidate

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = SystemRegistry.from_directory(ROOT / "systems")
SYSTEM = "commerce-demo"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class FakeDriver:
    """Records every call; the system is 'broken' from the first injection until the last clear."""

    def __init__(self, on_inject: Callable[["FakeDriver"], None] | None = None, fail_inject_at: int | None = None) -> None:
        self.injected: list[str] = []
        self.cleared: list[str] = []
        self.active = 0
        self.on_inject = on_inject
        self.fail_inject_at = fail_inject_at
        self.start_unhealthy = False

    def inject(self, fault: LabFault) -> None:
        if self.fail_inject_at is not None and len(self.injected) + 1 == self.fail_inject_at:
            self.injected.append(fault.label())
            self.active += 1
            raise RuntimeError("injection failed")
        self.injected.append(fault.label())
        self.active += 1
        if self.on_inject and len(self.injected) == 1:
            self.on_inject(self)

    def clear(self, fault: LabFault) -> None:
        self.cleared.append(fault.label())
        self.active = max(0, self.active - 1)

    def system_healthy(self, system_id: str) -> bool:
        return self.active == 0 and not self.start_unhealthy


def make_lab(tmp_path: Path, driver: FakeDriver, **kwargs) -> tuple[ChaosLab, IncidentRepository, ChaosStore]:
    repo = IncidentRepository(tmp_path / "t.db")
    store = ChaosStore(tmp_path / "t.db")
    catalog = load_catalog(ROOT / "experiments" / "scenarios", ROOT / "experiments" / "lab_scenarios")
    options = dict(poll_s=0.01, detect_timeout_s=0.3, analysis_timeout_s=1.0, grace_s=0.2, resolve_wait_s=0.05, toxiproxy_available=True)
    options.update(kwargs)
    return ChaosLab(REGISTRY, repo, store, driver, catalog, **options), repo, store


def pipeline(repo: IncidentRepository, *, candidates: list[str], safety: str, recovery: str, verification: str, result: str) -> Callable[[FakeDriver], None]:
    """What the real agents would write to the incident history, in order."""

    def run(_: FakeDriver) -> None:
        incident = repo.create(SYSTEM, ["gateway", "order", "inventory"], ["5xx errors"], now())
        iid = incident.incident_id
        repo.add_decision(iid, "diagnosis", 1, "ok", {}, {"candidates": candidates}, now())
        repo.set_root_causes(iid, [RootCauseCandidate(service=c, reason="r", evidence_ids=["e"]) for c in candidates], now())
        repo.add_decision(iid, "planning", 1, "ok", {}, {}, now())
        repo.set_proposed_action(iid, ProposedAction(type="restart", target="demo-" + candidates[0]), now())
        repo.add_decision(iid, "safety", 1, "ok", {}, {"decision": safety, "reasons": ["service_not_protected: protected"] if safety == "rejected" else []}, now())
        repo.set_stage_status(iid, now(), safety_decision=safety)
        if safety == "approved":
            repo.add_decision(iid, "recovery", 1, "ok", {}, {}, now())
            repo.set_stage_status(iid, now(), recovery_status=recovery)
            if recovery == "executed":
                repo.add_decision(iid, "verification", 1, "ok", {}, {"verified": verification == "passed"}, now())
                repo.set_stage_status(iid, now(), verification_status=verification)
        repo.add_decision(iid, "orchestrator", 1, "ok", {}, {"result": result}, now())

    return run


async def run_experiment(lab: ChaosLab, scenario_id: str):
    record = await lab.start(scenario_id)
    await lab.wait()
    return lab.detail(record.experiment_id)


pytestmark = pytest.mark.anyio


# --- outcomes -----------------------------------------------------------------------------


async def test_successful_recovery_is_reported_with_every_stage(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(pipeline(repo, candidates=["redis"], safety="approved", recovery="executed", verification="passed", result="recovered"))
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "redis_down")
    assert detail.status == "completed" and detail.report.outcome == "recovered"
    assert detail.report.rca_hits == ["redis"] and detail.report.detected and detail.report.mttd_s is not None
    assert [s.state for s in detail.stages] == ["ok"] * 6
    types = [e.type for e in detail.events]
    assert types[0] == "started" and "fault_injected" in types and "alarm" in types and types[-1] == "finished"
    assert [t for t in types if t.startswith("agent:")] == ["agent:diagnosis", "agent:planning", "agent:safety", "agent:recovery", "agent:verification", "agent:orchestrator"]
    assert driver.cleared == ["stop container demo-redis"] and detail.report.cleanup_ok and detail.report.system_healthy_at_end
    assert detail.experiment_id.startswith("EXP-") and detail.report.duration_s is not None


async def test_safety_rejection_is_shown_separately(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(pipeline(repo, candidates=["redis"], safety="rejected", recovery="", verification="", result="stopped_by_safety"))
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "redis_down")
    assert detail.report.outcome == "blocked_by_safety"
    states = {s.stage: s.state for s in detail.stages}
    assert states["safety"] == "rejected" and states["recovery"] == "skipped" and states["verification"] == "skipped"
    assert "service_not_protected" in next(s.detail for s in detail.stages if s.stage == "safety")
    assert driver.cleared  # the lab repairs the system itself


async def test_failed_recovery_is_not_a_success(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(pipeline(repo, candidates=["inventory"], safety="approved", recovery="executed", verification="failed", result="verification_failed"))
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "inventory_error_injection")
    assert detail.report.outcome == "recovery_failed"
    assert {s.stage: s.state for s in detail.stages}["verification"] == "failed"


async def test_no_alarm_is_reported_and_cleaned_up(tmp_path: Path) -> None:
    driver = FakeDriver()
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "redis_down")
    assert detail.report.outcome == "not_detected" and not detail.report.detected
    assert driver.cleared and detail.report.cleanup_ok


async def test_agents_that_never_finish_time_out(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(lambda _: repo.create(SYSTEM, ["gateway"], ["x"], now()))
    lab, _, _ = make_lab(tmp_path, driver, analysis_timeout_s=0.1)
    detail = await run_experiment(lab, "redis_down")
    assert detail.report.outcome == "timed_out" and detail.report.detected


async def test_stop_cleans_up(tmp_path: Path) -> None:
    driver = FakeDriver()
    lab, _, _ = make_lab(tmp_path, driver, detect_timeout_s=30)
    record = await lab.start("redis_down")
    await asyncio.sleep(0.05)
    assert lab.stop(record.experiment_id)
    await lab.wait()
    detail = lab.detail(record.experiment_id)
    assert detail.status == "stopped" and detail.report.outcome == "stopped" and driver.cleared and detail.report.cleanup_ok
    assert not lab.stop(record.experiment_id)  # already finished


async def test_double_fault_injects_and_clears_both(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(pipeline(repo, candidates=["redis", "inventory"], safety="approved", recovery="executed", verification="failed", result="verification_failed"))
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "double_fault_redis_and_order")
    assert len(driver.injected) == 2 and len(driver.cleared) == 2
    assert detail.report.root_causes == ["redis", "order"] and detail.report.rca_hits == ["redis"]


async def test_failed_injection_still_runs_cleanup(tmp_path: Path) -> None:
    driver = FakeDriver(fail_inject_at=2)
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "double_fault_redis_and_order")
    assert detail.status == "failed" and len(driver.cleared) == 2 and detail.report.cleanup_ok
    assert any("injection failed" in n for n in detail.report.notes)


# --- conflicts and validation --------------------------------------------------------------


async def test_second_experiment_is_refused_while_one_runs(tmp_path: Path) -> None:
    lab, _, _ = make_lab(tmp_path, FakeDriver(), detect_timeout_s=30)
    first = await lab.start("redis_down")
    with pytest.raises(LabBusy, match="another experiment"):
        await lab.start("inventory_error_injection")
    lab.stop(first.experiment_id)
    await lab.wait()
    await lab.start("redis_down")  # free again
    await lab.shutdown()


async def test_unhealthy_start_and_open_incident_are_refused(tmp_path: Path) -> None:
    driver = FakeDriver()
    lab, repo, _ = make_lab(tmp_path, driver)
    driver.start_unhealthy = True
    with pytest.raises(LabBusy, match="not healthy"):
        await lab.start("redis_down")
    driver.start_unhealthy = False
    repo.create(SYSTEM, ["order"], ["x"], now())
    with pytest.raises(LabBusy, match="open incident"):
        await lab.start("redis_down")
    assert driver.injected == []


async def test_only_catalogued_scenarios_and_system_resources_are_allowed(tmp_path: Path) -> None:
    lab, _, _ = make_lab(tmp_path, FakeDriver())
    with pytest.raises(LabError, match="unknown scenario"):
        await lab.start("rm_rf")
    outside = LabScenario(id="evil", title="t", category="service_crash", faults=[LabFault(type="stop_container", container="some-other-container")], root_causes=["redis"])
    lab._catalog["evil"] = outside
    with pytest.raises(LabError, match="not part of system"):
        await lab.start("evil")
    lab._catalog["evil2"] = LabScenario(id="evil2", title="t", category="http_error", faults=[LabFault(type="chaos", service_url="http://example.com", error_rate=1)], root_causes=["redis"])
    with pytest.raises(LabError, match="not a service URL"):
        await lab.start("evil2")


async def test_network_scenarios_need_toxiproxy(tmp_path: Path) -> None:
    lab, _, _ = make_lab(tmp_path, FakeDriver(), toxiproxy_available=False)
    listed = {s["id"]: s for s in lab.scenarios()}
    assert listed["network_latency_inventory"]["available"] is False and "Toxiproxy" in listed["network_latency_inventory"]["unavailable_reason"]
    assert listed["redis_down"]["available"] is True
    with pytest.raises(LabError, match="Toxiproxy"):
        await lab.start("network_latency_inventory")


async def test_crashed_experiment_is_closed_and_cleaned(tmp_path: Path) -> None:
    driver = FakeDriver()
    lab, _, store = make_lab(tmp_path, driver)
    store.create("EXP-old", "redis_down", "t", SYSTEM, now())
    await lab.recover_stale()
    record = store.get("EXP-old")
    assert record.status == "interrupted" and driver.cleared == ["stop container demo-redis"]


def test_catalog_contains_the_required_scenario_kinds() -> None:
    catalog = load_catalog(ROOT / "experiments" / "scenarios", ROOT / "experiments" / "lab_scenarios")
    categories = {s.category for s in catalog.values()}
    assert {"service_crash", "http_error", "latency", "network", "multi_fault"} <= categories
    assert "safety_rejection" not in catalog and "control_no_fault" not in catalog  # need forced plans / no fault
    assert all(s.source in ("phase5", "lab") for s in catalog.values())


def test_stage_derivation_before_and_during_analysis() -> None:
    assert [s.state for s in stages_from_state(None, [])] == ["running"] + ["pending"] * 5


# --- API -----------------------------------------------------------------------------------


def api_client(tmp_path: Path, access: LabAccess, driver: FakeDriver | None = None, local: bool = True) -> TestClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    app = create_app(registry=REGISTRY, http=http, incidents=IncidentRepository(tmp_path / "api.db"), fault_driver=driver or FakeDriver(), lab_access=access)
    return TestClient(app, client=("127.0.0.1", 5000) if local else ("203.0.113.9", 5000))


def test_api_refuses_start_when_the_lab_is_disabled(tmp_path: Path) -> None:
    with api_client(tmp_path, LabAccess(enabled=False)) as client:
        assert client.post("/api/chaos/experiments", json={"scenario_id": "redis_down"}).status_code == 403
        assert client.get("/api/chaos/status").json()["enabled"] is False
        assert client.get("/api/chaos/scenarios").status_code == 200  # reading stays open


def test_api_refuses_remote_clients_without_a_token(tmp_path: Path) -> None:
    with api_client(tmp_path, LabAccess(enabled=True), local=False) as client:
        assert client.post("/api/chaos/experiments", json={"scenario_id": "redis_down"}).status_code == 403
        assert client.post("/api/chaos/experiments/EXP-x/stop").status_code == 403


def test_api_token_is_required_when_configured(tmp_path: Path) -> None:
    with api_client(tmp_path, LabAccess(enabled=True, token="s3cret")) as client:
        body = {"scenario_id": "no_such"}
        assert client.post("/api/chaos/experiments", json=body).status_code == 403
        assert client.post("/api/chaos/experiments", json=body, headers={"X-Lab-Token": "wrong"}).status_code == 403
        assert client.post("/api/chaos/experiments", json=body, headers={"X-Lab-Token": "s3cret"}).status_code == 422
    with api_client(tmp_path, LabAccess(enabled=True, token="s3cret"), local=False) as client:  # remote + right token
        assert client.post("/api/chaos/experiments", json={"scenario_id": "no_such"}, headers={"X-Lab-Token": "s3cret"}).status_code == 422


def test_api_rejects_malformed_scenario_ids(tmp_path: Path) -> None:
    with api_client(tmp_path, LabAccess(enabled=True)) as client:
        assert client.post("/api/chaos/experiments", json={"scenario_id": "redis_down; rm -rf /"}).status_code == 422
        assert client.post("/api/chaos/experiments", json={}).status_code == 422


def test_api_start_follow_stop_and_export(tmp_path: Path) -> None:
    driver = FakeDriver()
    with api_client(tmp_path, LabAccess(enabled=True), driver) as client:
        started = client.post("/api/chaos/experiments", json={"scenario_id": "redis_down"})
        assert started.status_code == 202
        eid = started.json()["experiment_id"]
        assert client.post("/api/chaos/experiments", json={"scenario_id": "redis_down"}).status_code == 409
        assert client.get(f"/api/chaos/experiments/{eid}").json()["status"] == "running"
        assert client.post(f"/api/chaos/experiments/{eid}/stop").status_code == 202
        deadline = time.time() + 10
        while time.time() < deadline and client.get(f"/api/chaos/experiments/{eid}").json()["status"] == "running":
            time.sleep(0.1)
        detail = client.get(f"/api/chaos/experiments/{eid}").json()
        assert detail["status"] == "stopped" and detail["report"]["cleanup_ok"] is True
        assert client.post(f"/api/chaos/experiments/{eid}/stop").status_code == 409
        exported = client.get(f"/api/chaos/experiments/{eid}/export?format=json")
        assert exported.status_code == 200 and eid in exported.text
        csv_text = client.get(f"/api/chaos/experiments/{eid}/export?format=csv").text
        assert csv_text.splitlines()[0].startswith("experiment_id,scenario_id,seq") and "fault_cleared" in csv_text
        assert client.get(f"/api/chaos/experiments/{eid}/export?format=xml").status_code == 422
        assert client.get("/api/chaos/experiments/EXP-missing").status_code == 404
        assert [e["experiment_id"] for e in client.get("/api/chaos/experiments").json()] == [eid]
    assert driver.cleared == ["stop container demo-redis"]


def test_api_refuses_requests_that_a_foreign_web_page_made_the_browser_send(tmp_path: Path) -> None:
    with api_client(tmp_path, LabAccess(enabled=True)) as client:
        body = {"scenario_id": "no_such"}
        evil = client.post("/api/chaos/experiments", json=body, headers={"Origin": "https://evil.example"})
        assert evil.status_code == 403 and "origin" in evil.json()["detail"]
        assert client.post("/api/chaos/experiments/EXP-x/stop", headers={"Origin": "null"}).status_code == 403
        own = client.post("/api/chaos/experiments", json=body, headers={"Origin": "http://localhost:5173"})
        assert own.status_code == 422  # the dashboard's own origin gets as far as validation


async def test_cleanup_waits_for_monitoring_to_close_the_incident(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(pipeline(repo, candidates=["redis"], safety="approved", recovery="executed", verification="passed", result="recovered"))
    lab, _, store = make_lab(tmp_path, driver, resolve_wait_s=2.0)

    async def monitoring_closes_it() -> None:  # what the Monitoring Agent does after its clean checks
        for _ in range(200):
            incident = repo.get_open(SYSTEM)
            if incident is not None and lab.active_id and repo.list_decisions(incident.incident_id):
                await asyncio.sleep(0.2)
                repo.resolve(incident.incident_id, now())
                return
            await asyncio.sleep(0.01)

    closer = asyncio.create_task(monitoring_closes_it())
    detail = await run_experiment(lab, "redis_down")
    await closer
    assert "incident_resolved" in [e.type for e in detail.events]


async def test_an_incident_that_stays_open_is_reported_and_blocks_the_next_start(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "t.db")
    driver = FakeDriver(pipeline(repo, candidates=["redis"], safety="approved", recovery="executed", verification="passed", result="recovered"))
    lab, _, _ = make_lab(tmp_path, driver)
    detail = await run_experiment(lab, "redis_down")
    assert "incident_still_open" in [e.type for e in detail.events]
    assert any("still open" in n for n in detail.report.notes)
    with pytest.raises(LabBusy, match="open incident"):
        await lab.start("redis_down")
