"""SLO-aware self-healing: evaluation, confirmation, Monitoring/Diagnosis/Planning/Verification integration (fake HTTP and Prometheus, no Docker)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.monitoring_agent import MonitoringAgent
from app.agents.orchestrator import Orchestrator
from app.agents.strategy import StrategySelector
from app.agents.verification_agent import VerificationAgent
from app.database.incidents import IncidentRepository
from app.llm import MockProvider
from app.main import create_app
from app.schemas.analysis import Evidence
from app.schemas.system import SystemConfig
from app.slo import SloStore, WindowStats, evaluate_slo
from app.slo.verify import percentile, verify_slo
from tests.test_analysis_agents import World
from tests.test_monitoring_agent import FakeWorld
from tests.test_recovery_pipeline import Rig, make_system

pytestmark = pytest.mark.anyio

SLO = {
    "enabled": True, "detect": True, "verify": True,
    "targets": {"availability": 0.99, "p95_latency_s": 0.5, "min_requests": 20},
    "services": {"worker": {"p95_latency_s": 2.0}},  # a batch worker may be slower than the API
    "evaluation_window": "30s", "budget_window": "10m", "breach_confirm": 2,
    "stabilization_s": 0.3, "verify_interval_s": 0.02, "verify_min_requests": 8,
}


def with_slo(system: SystemConfig, **changes: Any) -> SystemConfig:
    data = system.model_dump(mode="json")
    data["slo"] = {**SLO, **changes}
    data["verification"].update({"settle_s": 0, "timeout_s": 1.2, "interval_s": 0.02, "required_passes": 2})
    return SystemConfig.model_validate(data)


def stats(requests: float | None, errors: float = 0, p95: float | None = 0.05, p99: float | None = None) -> WindowStats:
    return WindowStats(requests=requests, errors=errors, p50=0.02, p95=p95, p99=p99)


def report_for(system: SystemConfig, **per_service: WindowStats):  # type: ignore[no-untyped-def]
    return evaluate_slo(system, per_service, window_name="30s")


SYSTEM = with_slo(make_system())  # api -> worker -> db


# --- evaluation (pure) ----------------------------------------------------------------------


def test_a_healthy_service_meets_its_objectives() -> None:
    report = report_for(SYSTEM, api=stats(200, 0, 0.1), worker=stats(200, 1, 0.3))
    assert report.overall == "ok" and report.breached == []
    api = report.get("api")
    assert api.state == "ok" and api.availability == 1.0 and api.budget_consumed == 0.0


def test_a_service_that_is_up_but_fails_a_fifth_of_its_requests_breaches() -> None:
    report = report_for(SYSTEM, api=stats(100, 20, 0.1), worker=stats(100, 0, 0.1))
    api = report.get("api")
    assert report.overall == "breach" and api.state == "breach" and api.error_rate == 0.2
    assert {b.kind for b in api.breaches} == {"error_rate"} and api.budget_consumed == pytest.approx(20.0) and api.burn_rate == pytest.approx(20.0)  # 20% against a 1% budget


def test_a_service_that_answers_but_far_too_slowly_breaches_on_latency_only() -> None:
    report = report_for(SYSTEM, api=stats(100, 0, 3.2), worker=stats(100, 0, 0.1))
    api = report.get("api")
    assert api.state == "breach" and [b.kind for b in api.breaches] == ["latency_p95"] and api.availability == 1.0
    assert report_for(SYSTEM, api=stats(100, 0, 0.1), worker=stats(100, 0, 1.5)).get("worker").state == "ok"  # the worker's own, looser target


def test_a_breach_that_comes_from_a_dependency_is_attributed_to_it() -> None:
    report = report_for(SYSTEM, api=stats(100, 40, 2.0), worker=stats(100, 90, 3.0))
    assert report.get("worker").cause == "own" and report.get("api").cause == "dependency" and report.get("api").inherited_from == ["worker"]
    assert "probably inherited from worker" in report.get("api").summary()


def test_no_traffic_and_too_little_traffic_are_never_a_verdict() -> None:
    report = report_for(SYSTEM, api=stats(0, 0, None), worker=stats(5, 5, 9.9))
    assert report.get("api").state == "no_traffic" and report.get("worker").state == "insufficient_data"
    assert report.overall == "no_data" and report.breached == []  # neither a success nor an alarm
    missing = report_for(SYSTEM, worker=stats(100, 0, 0.1))
    assert missing.get("api").state == "no_traffic" and missing.overall == "ok"  # judged only where there is data


def test_the_budget_is_counted_over_its_own_window() -> None:
    system = SYSTEM
    report = evaluate_slo(system, {"api": stats(100, 10, 0.1)}, {"api": stats(10000, 50, 0.1)}, "30s")
    assert report.get("api").budget_consumed == pytest.approx(0.5)  # 0.5% errors over the budget window against a 1% budget
    assert report.get("api").burn_rate == pytest.approx(10.0)  # but right now it burns 10x too fast


def test_targets_are_configurable_per_system_and_per_service_and_validated() -> None:
    assert SYSTEM.slo_targets("api").p95_latency_s == 0.5 and SYSTEM.slo_targets("worker").p95_latency_s == 2.0 and SYSTEM.slo_targets("worker").availability == 0.99
    assert make_system().slo_targets("api") is None  # a system without an slo section has none
    with pytest.raises(ValueError):
        with_slo(make_system(), services={"nope": {"availability": 0.9}})
    with pytest.raises(ValueError):
        with_slo(make_system(), targets={"availability": 1.5})


def test_percentiles_are_nearest_rank() -> None:
    assert percentile([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0], 0.95) == 1.0 and percentile([0.3], 0.5) == 0.3 and percentile([], 0.5) is None


# --- confirmation, transient and long breaches -----------------------------------------------


def test_a_short_blip_is_not_an_alarm_but_a_lasting_breach_is(tmp_path: Path) -> None:
    store = SloStore(tmp_path / "s.db")
    bad, good = report_for(SYSTEM, api=stats(100, 30, 0.1)), report_for(SYSTEM, api=stats(100, 0, 0.1))
    assert store.observe(bad, confirm=2) == set()  # one breaching evaluation: not confirmed
    assert store.observe(good, confirm=2) == set() and store.transient[("fake", "api")] == 1  # gone again: remembered as transient only
    assert store.open_breaches("fake") == [] and store.breaches("fake") == []
    for _ in range(3):
        confirmed = store.observe(bad, confirm=2)
    assert confirmed == {"api"}
    [open_breach] = store.open_breaches("fake")
    assert open_breach["service_id"] == "api" and open_breach["peak_error_rate"] == 0.3 and open_breach["duration_s"] >= 0
    assert store.observe(report_for(SYSTEM, api=stats(0, 0, None)), confirm=2) == {"api"}  # silence (no traffic) does not close a breach
    store.observe(good, confirm=2)
    assert store.open_breaches("fake") == [] and store.breaches("fake")[0]["ended_at"] is not None  # a verdict of "fine" does
    assert len(store.samples("fake", 5, "api")) == 7  # the timeline the dashboard draws


# --- Monitoring -----------------------------------------------------------------------------


def monitored(**slo: Any) -> SystemConfig:
    from tests.test_monitoring_agent import SYSTEM as BASE

    data = BASE.model_dump(mode="json")
    data["slo"] = {**SLO, "targets": {"availability": 0.99, "p95_latency_s": 0.5, "min_requests": 20}, **slo}
    return SystemConfig.model_validate(data)


async def run_checks(system: SystemConfig, world: FakeWorld, tmp_path: Path, n: int = 4):  # type: ignore[no-untyped-def]
    repo = IncidentRepository(tmp_path / "m.db")
    agent = MonitoringAgent(system, httpx.AsyncClient(transport=httpx.MockTransport(world.handler)), repo)
    results = [await agent.check_once() for _ in range(n)]
    return repo, agent, results


async def test_monitoring_opens_an_incident_for_a_service_that_is_up_but_failing_a_share_of_requests(tmp_path: Path) -> None:
    world = FakeWorld()
    world.errors = {"api": 6.0, "worker": 0.0}  # 6% 5xx: below the old 20% threshold, far above the 1% objective; every health check answers 200
    repo, agent, results = await run_checks(monitored(), world, tmp_path)
    assert [r.action for r in results][:2] == ["none", "pending"] or results[-1].action == "opened"
    opened = next(r for r in results if r.action == "opened")
    assert opened.affected_services == ["api"] and "SLO breach of 'api'" in opened.symptoms[0] and "error rate 6.0%" in opened.symptoms[0]
    assert agent.last_slo.get("api").state == "breach" and SloStore(repo.db_path).open_breaches("fake")[0]["service_id"] == "api"


async def test_monitoring_ignores_the_breach_when_detection_is_off_but_still_records_it(tmp_path: Path) -> None:
    world = FakeWorld()
    world.errors = {"api": 6.0, "worker": 0.0}
    repo, agent, results = await run_checks(monitored(detect=False), world, tmp_path)
    assert {r.action for r in results} <= {"none"} and repo.list() == []
    assert SloStore(repo.db_path).open_breaches("fake")  # the dashboard still shows the breach


async def test_monitoring_does_not_judge_without_enough_traffic(tmp_path: Path) -> None:
    world = FakeWorld()
    world.requests, world.errors = {"api": 5.0, "worker": 5.0}, {"api": 5.0, "worker": 0.0}  # 100% errors, but 5 requests: below min_requests (and below the old min of 5? equal: handled by old rule)
    system = monitored(targets={"availability": 0.99, "min_requests": 50})
    data = system.model_dump(mode="json")
    data["monitoring"]["min_requests"] = 50  # the old rule does not decide either
    repo, agent, results = await run_checks(SystemConfig.model_validate(data), world, tmp_path)
    assert {r.action for r in results} == {"none"} and agent.last_slo.get("api").state == "insufficient_data"


async def test_a_healthy_system_never_alarms(tmp_path: Path) -> None:
    repo, agent, results = await run_checks(monitored(), FakeWorld(), tmp_path)
    assert {r.action for r in results} == {"none"} and agent.last_slo.overall == "ok"


# --- Diagnosis and Planning ------------------------------------------------------------------


async def test_diagnosis_gets_the_service_quality_as_measured_evidence_and_planning_sees_it(tmp_path: Path) -> None:
    world = World()  # 90/100 errors on api, 100/100 on worker, worker->db down
    system = with_slo(make_system())
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    repo = IncidentRepository(tmp_path / "d.db")
    incident = repo.create("fake", ["api", "worker"], ["api: slow"], "2026-01-01T00:00:00.000+00:00")
    evidence, notes = await DiagnosisAgent(system, http, MockProvider()).collect_evidence(incident)
    slo = {e.id: e for e in evidence if e.id.endswith(":slo")}
    assert set(slo) == {"metric:api:slo", "metric:worker:slo"}
    assert slo["metric:api:slo"].trust == "measured" and "SLO breach of 'api'" in slo["metric:api:slo"].summary and "inherited from worker" in slo["metric:api:slo"].summary
    assert slo["metric:api:slo"].refers_to == ["api", "worker"]  # the dependency is part of what the evidence is about
    # and the planner is told
    from app.agents.planning_agent import PlanningAgent
    from app.schemas.incident import RootCauseCandidate

    seen: dict[str, Any] = {}

    class Spy(MockProvider):
        async def complete(self, task, instructions, payload):  # type: ignore[no-untyped-def]
            seen.update(payload)
            return await super().complete(task, instructions, payload)

    incident = incident.model_copy(update={"root_cause_candidates": [RootCauseCandidate(service="worker", reason="r", evidence_ids=["metric:worker:slo"])]})
    await PlanningAgent(system, Spy()).run(incident, evidence)
    assert {b["service"] for b in seen["slo_breaches"]} == {"api", "worker"}


def test_the_strategy_comparison_values_an_action_on_the_cause_of_an_slo_breach_and_only_then() -> None:
    from app.agents.strategy import Strategy

    selector = StrategySelector(SYSTEM)
    st = Strategy(plan_id="P1", incident_id="INC-001", steps=[], target_services=["worker"], label="x", source="s")
    assert selector._slo_relevance(st) is None  # no SLO evidence: the criterion does not exist
    selector._slo_breached = {"api": ["worker"], "worker": []}  # api inherits from worker; worker is the origin
    assert selector._slo_relevance(st) == 1.0
    api = Strategy(plan_id="P2", incident_id="INC-001", steps=[], target_services=["api"], label="x", source="s")
    assert selector._slo_relevance(api) == 0.6  # restarting a service whose breach is inherited is the weaker choice


# --- verification ---------------------------------------------------------------------------


class Entry:
    """The entry point and the metrics of a system after a recovery attempt."""

    def __init__(self) -> None:
        self.fail_every = 0  # every n-th request fails (0 = never)
        self.latency_s = 0.0
        self.always_fail = False
        self.calls = 0
        self.prom = FakeWorld()
        self.prom.requests, self.prom.errors, self.prom.p95 = {"api": 100.0, "worker": 100.0}, {"api": 0.0, "worker": 0.0}, {"api": 0.05, "worker": 0.05}
        self.worker_health = 200

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "prom.test":
            return self.prom._prometheus(request.url.params["query"]) if self.prom.prometheus_up else httpx.Response(503)
        if request.url.path == "/check":
            self.calls += 1
            if self.latency_s:
                await asyncio.sleep(self.latency_s)
            failed = self.always_fail or (self.fail_every and self.calls % self.fail_every == 0)
            return httpx.Response(502 if failed else 200)
        if request.url.host == "worker.test":
            return httpx.Response(self.worker_health)
        return httpx.Response(200)


def verifier(entry: Entry, system: SystemConfig = SYSTEM) -> VerificationAgent:
    return VerificationAgent(system, httpx.AsyncClient(transport=httpx.MockTransport(entry.handler)))


async def test_a_recovered_service_that_holds_its_objectives_is_fully_recovered() -> None:
    run = await verifier(Entry()).run()
    assert run.verified and run.state == "FULLY_RECOVERED" and run.slo["stabilization"] == "complete"
    assert run.slo["requests"] >= 8 and run.slo["error_rate"] == 0.0 and run.slo["metrics_checked"] and "error rate 0.0%" in run.summary


async def test_a_service_that_answers_but_fails_one_request_in_five_is_slo_degraded_not_recovered() -> None:
    entry = Entry()
    entry.fail_every = 5  # 20% of the real transactions fail; every health probe in between is happy
    run = await verifier(entry).run()
    assert not run.verified and run.state == "SLO_DEGRADED" and any("error rate" in p for p in run.slo["problems"])


async def test_a_service_that_answers_but_is_far_too_slow_is_slo_degraded() -> None:
    entry = Entry()
    entry.latency_s = 0.08  # HTTP 200 every time, p95 80 ms against a 50 ms objective
    run = await verifier(entry, with_slo(make_system(), targets={"availability": 0.99, "p95_latency_s": 0.05, "min_requests": 20})).run()
    assert not run.verified and run.state == "SLO_DEGRADED" and any("p95" in p for p in run.slo["problems"])


async def test_a_new_problem_in_another_service_makes_the_recovery_partial() -> None:
    entry = Entry()
    entry.prom.errors = {"api": 0.0, "worker": 40.0}  # the entry point is fine, the worker now fails 40% of its jobs
    run = await verifier(entry).run()
    assert not run.verified and run.state == "PARTIALLY_RECOVERED" and any("worker" in p for p in run.slo["problems"])
    assert {o["service"]: o["state"] for o in run.slo["other_services"]}["worker"] == "breach"


async def test_a_service_that_does_not_answer_is_failed() -> None:
    entry = Entry()
    entry.always_fail = True
    run = await verifier(entry).run()
    assert not run.verified and run.state == "FAILED"  # the old health loop already says so


async def test_too_few_measurements_are_inconclusive_never_a_success() -> None:
    system = with_slo(make_system(), stabilization_s=0.05, verify_interval_s=0.4, verify_min_requests=8)
    result = await verify_slo(system, httpx.AsyncClient(transport=httpx.MockTransport(Entry().handler)))
    assert result.state == "INCONCLUSIVE" and "no verdict" in result.summary


async def test_an_unreadable_metrics_source_does_not_stop_the_judgement_on_real_transactions() -> None:
    entry = Entry()
    entry.prom.prometheus_up = False
    run = await verifier(entry).run()
    assert run.state == "FULLY_RECOVERED" and run.slo["metrics_checked"] is False and any("metrics of the other services" in p for p in run.slo["problems"])


async def test_without_an_slo_section_verification_is_exactly_what_it_was() -> None:
    entry = Entry()
    system = make_system(verification={"settle_s": 0})
    run = await verifier(entry, system).run()
    assert run.verified and run.state == "FULLY_RECOVERED" and run.slo is None


# --- inside the pipeline --------------------------------------------------------------------


class SloRig(Rig):
    pass


async def test_the_pipeline_reports_a_recovery_that_misses_its_objectives_honestly(tmp_path: Path) -> None:
    system = with_slo(make_system(safety={"max_recovery_attempts": 1}))
    rig = Rig(tmp_path, system)
    rig.world.prom.errors = {"api": 0.0, "worker": 0.0}
    rig.world.prom.deps_down = []

    original = rig.world.handler

    def slow_check(request: httpx.Request) -> httpx.Response:  # after the repair the entry point answers 200, but with 60% failures
        if request.url.host == "api.test" and request.url.path == "/check" and not rig.world.broken:
            rig.world.calls = getattr(rig.world, "calls", 0) + 1
            return httpx.Response(502 if rig.world.calls % 5 in (0, 1, 2) else 200)
        return original(request)

    rig.http = httpx.AsyncClient(transport=httpx.MockTransport(slow_check))
    outcome = await Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor).analyze(rig.incident.incident_id)
    verification = [d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "verification"][-1]
    assert outcome.status in ("verification_failed", "slo_degraded") and rig.stored().verification_status == "failed"
    assert verification.output["verified"] is False and verification.output["state"] in ("FAILED", "SLO_DEGRADED")


async def test_the_pipeline_recovers_when_the_objectives_hold(tmp_path: Path) -> None:
    system = with_slo(make_system())
    rig = Rig(tmp_path, system)
    rig.world.prom.errors = {"api": 0.0, "worker": 0.0}
    rig.world.prom.deps_down = []
    outcome = await Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor).analyze(rig.incident.incident_id)
    verification = [d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "verification"][-1]
    assert outcome.status == "recovered" and verification.output["state"] == "FULLY_RECOVERED" and verification.output["slo"]["stabilization"] == "complete"


# --- API ------------------------------------------------------------------------------------


def test_the_slo_endpoints(tmp_path: Path) -> None:
    entry = Entry()
    entry.prom.errors = {"api": 30.0, "worker": 0.0}
    sync_handler = lambda request: entry.prom._prometheus(request.url.params["query"]) if request.url.host == "prom.test" else httpx.Response(200)  # noqa: E731
    repo = IncidentRepository(tmp_path / "api.db")
    repo.create("fake", ["api"], ["api: slo"], "2026-01-01T00:00:00.000+00:00")
    system = with_slo(make_system(), targets={"availability": 0.99, "p95_latency_s": 0.5, "min_requests": 20})
    data = system.model_dump(mode="json")
    data["prometheus_url"] = "http://prom.test"
    system = SystemConfig.model_validate(data)
    plain = make_system()
    with TestClient(create_app(registry=SystemRegistry({"fake": system, "plain": plain.model_copy(update={"system_id": "plain"})}), http=httpx.AsyncClient(transport=httpx.MockTransport(sync_handler)), incidents=repo)) as client:
        live = client.get("/api/systems/fake/slo").json()
        assert live["configured"] and live["report"]["overall"] == "breach" and live["report"]["services"][0]["service"] == "api" and live["targets"]["availability"] == 0.99
        assert client.get("/api/systems/plain/slo").json() == {"system_id": "plain", "configured": False}
        assert client.get("/api/systems/nope/slo").status_code == 404
        assert client.get("/api/systems/fake/slo/history?minutes=5").json()["samples"] == []
        assert client.get("/api/incidents/INC-001/slo").json()["verifications"] == []
        assert client.get("/api/incidents/INC-404/slo").status_code == 404


def test_the_shipped_systems_define_objectives_and_stay_valid() -> None:
    registry = SystemRegistry.from_directory(Path(__file__).resolve().parents[2] / "systems")
    for system in registry.all():
        assert system.slo is not None and system.slo.enabled and system.slo.targets.availability < 1
        assert all(system.slo_targets(s.id) for s in system.services)
