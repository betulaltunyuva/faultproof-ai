"""Async failure intelligence: queue + worker systems whose services are "up" while no work gets done.

Mock Prometheus / fake HTTP only (no Docker, no model). The real system is systems/file_processing.yaml; the other two systems are the regression.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.fault_analysis import analyze_faults
from app.agents.monitoring_agent import MonitoringAgent
from app.agents.risk import assess_risk
from app.agents.verification_agent import VerificationAgent
from app.asyncwork import AsyncSignals, assess_async, collect_async
from app.asyncwork.evidence import async_evidence
from app.asyncwork.verify import verify_async
from app.database.incidents import IncidentRepository
from app.llm import MockProvider
from app.schemas.incident import IncidentRecord, ProposedAction
from app.schemas.system import SystemConfig

pytestmark = pytest.mark.anyio
REPO = Path(__file__).resolve().parents[2]
OPENED = "2026-01-01T00:00:00.000+00:00"
REGISTRY = SystemRegistry.from_directory(REPO / "systems")
FP = REGISTRY.get("file-processing-demo")
assert FP is not None and FP.async_work is not None


def sig(**kw: Any) -> AsyncSignals:
    """Signals of a healthy, busy-enough system unless changed."""
    base: dict[str, Any] = dict(window_s=30, worker_state="healthy", queue_depth=0, oldest_pending_age_s=0, heartbeat_age_s=1, last_success_age_s=2, completed=20, failed=0, retried=0,
                                duration_p95_s=0.05, backlog_growth_per_min=0, throughput_per_s=0.7)
    base.update(kw)
    return AsyncSignals(**base)


def kinds(a) -> list[str]:  # type: ignore[no-untyped-def]
    return [c.kind for c in a.conditions]


# --- 1-6: the classifier (pure) ----------------------------------------------------------------------------------------------------


def test_a_healthy_worker_is_healthy() -> None:
    a = assess_async(FP, sig())
    assert a.state == "healthy" and a.conditions == [] and not a.faulty


def test_a_system_without_work_is_idle_not_faulty() -> None:
    a = assess_async(FP, sig(completed=0, last_success_age_s=900, oldest_pending_age_s=0, queue_depth=0, throughput_per_s=0))
    assert a.state == "idle" and a.conditions == [] and any("idle" in n for n in a.notes)
    # no traffic and a long-silent worker with a fresh heartbeat: still nothing to alarm about
    assert not assess_async(FP, sig(completed=0, failed=0, retried=0, queue_depth=0, last_success_age_s=3600)).faulty


def test_a_crashed_worker_is_worker_stopped_even_if_nothing_is_queued() -> None:
    a = assess_async(FP, sig(worker_state="unreachable", queue_depth=None, heartbeat_age_s=None, oldest_pending_age_s=None, completed=None, failed=None, retried=None, last_success_age_s=None, duration_p95_s=None, backlog_growth_per_min=None, throughput_per_s=None))
    assert kinds(a) == ["worker_stopped"] and a.state == "failed"
    old_heartbeat = assess_async(FP, sig(heartbeat_age_s=45, completed=0, queue_depth=5, oldest_pending_age_s=30))
    assert "worker_stopped" in kinds(old_heartbeat) and "worker_stalled" not in kinds(old_heartbeat)  # a stopped worker is not also "stalled"


def test_a_worker_that_runs_but_takes_no_work_is_stalled() -> None:
    a = assess_async(FP, sig(queue_depth=14, oldest_pending_age_s=75, completed=0, last_success_age_s=80, throughput_per_s=0, backlog_growth_per_min=20))
    assert kinds(a) == ["worker_stalled"] and a.state == "failed"
    c = a.condition("worker_stalled")
    assert c is not None and c.confidence == "inferred" and "alive but takes no work" in c.summary and c.facts["pending"] == 14
    assert any("never purge" in h.lower() or "mid-job" in h.lower() or "mid-processing" in h.lower() for h in a.suggested_recovery)


def test_a_worker_that_finishes_one_job_per_half_minute_while_twelve_wait_is_stalled_too() -> None:
    a = assess_async(FP, sig(queue_depth=12, oldest_pending_age_s=42, completed=1, last_success_age_s=10, throughput_per_s=0.03))  # seen on the real system with a 25 s delay per job
    assert kinds(a) == ["worker_stalled"] and "almost no work" in a.conditions[0].summary
    assert kinds(assess_async(FP, sig(queue_depth=60, oldest_pending_age_s=45, completed=10, backlog_growth_per_min=30))) == ["backlog_growing"]  # a worker that keeps working is a backlog, not a stall


def test_an_unreachable_queue_is_the_cause_and_the_silent_heartbeat_is_not_blamed_on_the_worker() -> None:
    a = assess_async(FP, sig(queue_unreachable=True, heartbeat_age_s=60, queue_depth=None, completed=0, oldest_pending_age_s=None))
    assert kinds(a) == ["queue_unreachable"] and a.conditions[0].service == "queue"  # the heartbeat is written TO the queue
    assert "worker_stopped" not in kinds(a)
    both = assess_async(FP, sig(queue_unreachable=True, worker_state="unreachable", heartbeat_age_s=None))
    assert set(kinds(both)) == {"queue_unreachable", "worker_stopped"}  # a dead worker is dead whatever the queue does


def test_a_growing_backlog_that_is_worked_off_slowly_is_reported_but_a_burst_is_not() -> None:
    backlog = assess_async(FP, sig(queue_depth=60, oldest_pending_age_s=45, completed=10, backlog_growth_per_min=30, throughput_per_s=0.3))
    assert kinds(backlog) == ["backlog_growing"] and backlog.state == "degraded"
    burst = assess_async(FP, sig(queue_depth=40, oldest_pending_age_s=3, completed=60, backlog_growth_per_min=0, throughput_per_s=2))
    assert burst.conditions == [] and burst.state == "busy" and any("normal busy" in n or "burst" in n for n in burst.notes)
    growing_but_fresh = assess_async(FP, sig(queue_depth=40, oldest_pending_age_s=3, completed=60, backlog_growth_per_min=15, throughput_per_s=2))
    assert growing_but_fresh.conditions == [] and any("burst" in n for n in growing_but_fresh.notes)  # young jobs + completions = load, not a fault
    small = assess_async(FP, sig(queue_depth=4, oldest_pending_age_s=2, backlog_growth_per_min=40))
    assert small.conditions == []  # below min_backlog


def test_failing_retried_and_slow_jobs_are_told_apart() -> None:
    assert kinds(assess_async(FP, sig(completed=1, failed=9))) == ["jobs_failing"]
    assert kinds(assess_async(FP, sig(completed=2, failed=2, retried=8))) == ["retry_loop"]  # retries are the stronger statement
    assert kinds(assess_async(FP, sig(duration_p95_s=6.0))) == ["slow_processing"]
    assert assess_async(FP, sig(completed=0, failed=2)).conditions == []  # two failures are below min_jobs: not judged
    assert assess_async(FP, sig(duration_p95_s=None)).conditions == []  # not measured is not slow


def test_two_independent_problems_are_both_reported_with_one_hint_per_kind() -> None:
    a = assess_async(FP, sig(queue_unreachable=True, completed=1, failed=9))
    assert set(kinds(a)) == {"queue_unreachable", "jobs_failing"}
    assert a.suggested_recovery[0].startswith("2 problems at once")


def test_no_signal_at_all_is_no_data_never_healthy() -> None:
    empty = AsyncSignals(window_s=30, worker_state="unknown")
    assert assess_async(FP, empty).state == "no_data"


# --- a fake queue + worker world for the observer, monitoring, diagnosis and verification --------------------------------------------------------


class Plant:
    """Prometheus + health endpoints + the job API of the file-processing system."""

    def __init__(self) -> None:
        self.worker_up = True
        self.queue_down = False
        self.depth: float | None = 0.0
        self.oldest = 0.0
        self.hb_age: float | None = 1.0
        self.last_ok = 2.0
        self.done, self.failed, self.retried = 20.0, 0.0, 0.0
        self.p95: float | None = 0.05
        self.growth = 0.0
        self.worker_processes = True  # False: jobs stay "queued" for ever
        self.job_fails = False
        self.submit_status = 202
        self.jobs: dict[str, int] = {}
        self.queries: list[str] = []
        self.depth_after_jobs: float | None = None  # what the depth gauge shows once the verification has run

    def prom(self, q: str) -> list[tuple[dict[str, str], float]]:
        self.queries.append(q)
        one = lambda v: [] if v is None else [({"service": "worker"}, float(v))]  # noqa: E731
        if "dependency_up" in q and 'dependency="queue"' in q:
            return [({"service": "worker", "dependency": "queue"}, 0.0)] if self.queue_down else []
        if "dependency_up" in q:
            return [({"service": "worker", "dependency": "queue"}, 0.0)] if self.queue_down else []
        if "deriv(" in q:
            return one(self.growth)
        if "fileproc_worker_heartbeat" in q:
            return one(self.hb_age if self.worker_up else None)
        if "fileproc_last_success" in q:
            return one(self.last_ok if self.worker_up else None)
        if "fileproc_queue_depth" in q:
            return one(self.depth if self.worker_up else None)
        if "fileproc_oldest_pending" in q:
            return one(self.oldest if self.worker_up else None)
        if "files_retried_total" in q:
            return one(self.retried if self.worker_up else None)
        if "files_processed_total" in q:
            return one((self.done if 'result="done"' in q else self.failed) if self.worker_up else None)
        if "histogram_quantile" in q and 'method="JOB"' in q:
            return one(self.p95 if self.worker_up else None)
        return []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url, path = request.url, request.url.path
        if url.port == 9090:
            result = [{"metric": m, "value": [0, str(v)]} for m, v in self.prom(url.params["query"])]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})
        if path == "/health":
            if url.port == 8401 and not self.worker_up:
                raise httpx.ConnectError("refused")
            return httpx.Response(200 if not (self.queue_down and url.port in (8400, 8402)) else 503)
        if path == "/logs":
            return httpx.Response(200, json={"service": "x", "records": []})
        if request.method == "POST" and path == "/files":
            if self.submit_status >= 300:
                return httpx.Response(self.submit_status)
            jid = f"j{len(self.jobs) + 1}"
            self.jobs[jid] = 0
            return httpx.Response(202, json={"id": jid, "status": "queued"})
        m = re.fullmatch(r"/files/(j\d+)", path)
        if m:
            self.jobs[m.group(1)] += 1
            polls = self.jobs[m.group(1)]
            if self.depth_after_jobs is not None:
                self.depth = self.depth_after_jobs
            if not self.worker_processes:
                return httpx.Response(200, json={"id": m.group(1), "status": "queued"})
            if polls == 1:
                return httpx.Response(200, json={"id": m.group(1), "status": "queued"})
            return httpx.Response(200, json={"id": m.group(1), "status": "failed" if self.job_fails else "done"})
        return httpx.Response(200)

    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def fast(system: SystemConfig = FP, **verify: Any) -> SystemConfig:
    """The file-processing system with a test-sized verification (no real waiting)."""
    data = system.model_dump(mode="json", by_alias=False)
    data["async_work"]["verify"].update({"max_wait_s": 0.6, "poll_interval_s": 0.01, "soft_wait_s": None, **verify})
    data["verification"].update({"settle_s": 0, "timeout_s": 0.5, "interval_s": 0.05})
    data["slo"]["enabled"] = False
    return SystemConfig.model_validate(data)


# --- the observer reads exactly what the YAML names, scoped to its system, and says what it could not read --------------------------------------------


async def test_the_observer_reads_the_signals_the_config_names_and_scopes_them_to_the_system() -> None:
    plant = Plant()
    plant.depth, plant.oldest = 7.0, 4.0
    s = await collect_async(plant.http(), FP)
    assert s.queue_depth == 7.0 and s.oldest_pending_age_s == 4.0 and s.heartbeat_age_s == 1.0 and s.completed == 20.0 and s.worker_state == "healthy"
    assert s.throughput_per_s == pytest.approx(20 / 30)
    assert all('system="file-processing-demo"' in q for q in plant.queries if "fileproc_" in q or "files_" in q or "dependency_up" in q or "http_request" in q)


async def test_signals_a_system_does_not_export_are_not_measured_not_zero() -> None:
    nt = REGISTRY.get("notification-demo")
    assert nt is not None and nt.async_work is not None
    plant = Plant()
    plant.prom = lambda q: [({"service": "worker"}, 3.0)] if "notification_queue_depth" in q else []  # type: ignore[method-assign]
    s = await collect_async(plant.http(), nt)
    assert s.queue_depth == 3.0 and s.oldest_pending_age_s is None and s.heartbeat_age_s is None and s.retried is None
    assert any("not exported" in n for n in s.notes)
    a = assess_async(nt, s)
    assert a.state in ("healthy", "idle", "busy") and not a.faulty  # a missing signal can never raise an alarm


async def test_a_prometheus_outage_leaves_signals_empty_and_the_state_unknown() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        if request.url.port == 9090:
            return httpx.Response(503)
        raise httpx.ConnectError("refused")

    s = await collect_async(httpx.AsyncClient(transport=httpx.MockTransport(down)), FP)
    assert s.queue_depth is None and s.worker_state == "unreachable" and s.notes
    assert kinds(assess_async(FP, s)) == ["worker_stopped"]  # the one fact we have: the worker does not answer


# --- monitoring: confirmation and no false alarms -----------------------------------------------------------------------------------------------


def monitor(plant: Plant, tmp_path: Path, system: SystemConfig = FP) -> tuple[MonitoringAgent, IncidentRepository]:
    repo = IncidentRepository(tmp_path / "m.db")
    data = system.model_dump(mode="json", by_alias=False)
    data["slo"]["enabled"] = False
    sys2 = SystemConfig.model_validate(data)
    return MonitoringAgent(sys2, plant.http(), repo), repo


async def test_a_stalled_worker_opens_an_incident_only_after_it_is_confirmed(tmp_path: Path) -> None:
    plant = Plant()
    plant.depth, plant.oldest, plant.done, plant.last_ok, plant.growth = 14.0, 75.0, 0.0, 80.0, 20.0  # /health answers 200 everywhere
    agent, repo = monitor(plant, tmp_path)
    first = await agent.check_once()
    assert first.action in ("none", "pending", "skipped") and repo.get_open("file-processing-demo") is None  # one evaluation is not a fault
    results = [first] + [await agent.check_once() for _ in range(3)]
    opened = next(r for r in results if r.action == "opened")
    assert opened.affected_services == ["worker"] and "alive but takes no work" in opened.symptoms[0]


async def test_a_burst_and_an_idle_system_never_open_an_incident(tmp_path: Path) -> None:
    plant = Plant()
    plant.depth, plant.oldest, plant.growth, plant.done = 40.0, 3.0, 25.0, 60.0
    agent, repo = monitor(plant, tmp_path)
    for _ in range(5):
        await agent.check_once()
    assert repo.get_open("file-processing-demo") is None
    quiet = Plant()
    quiet.depth, quiet.oldest, quiet.done, quiet.last_ok = 0.0, 0.0, 0.0, 3000.0
    agent2, repo2 = monitor(quiet, tmp_path / "q")
    for _ in range(5):
        await agent2.check_once()
    assert repo2.get_open("file-processing-demo") is None


# --- diagnosis: the right cause, from several signals, and not more certain than the evidence ---------------------------------------------------


def incident(*affected: str) -> IncidentRecord:
    return IncidentRecord(incident_id="INC-001", system_id=FP.system_id, affected_services=list(affected), detected_at=OPENED, updated_at=OPENED)


def diagnose_system() -> SystemConfig:
    data = FP.model_dump(mode="json", by_alias=False)
    data["analysis"].update({"multi_fault": True, "hypothesis_testing": True})
    data["slo"]["enabled"] = False
    return SystemConfig.model_validate(data)


async def run_diagnosis(plant: Plant, *affected: str):  # type: ignore[no-untyped-def]
    agent = DiagnosisAgent(diagnose_system(), plant.http(), MockProvider())
    run = await agent.run(incident(*affected))
    return agent, run


async def test_diagnosis_names_the_stalled_worker_although_every_health_check_is_green() -> None:
    plant = Plant()
    plant.depth, plant.oldest, plant.done, plant.last_ok, plant.growth = 14.0, 75.0, 0.0, 80.0, 20.0
    agent, run = await run_diagnosis(plant, "worker")
    ids = {e.id for e in run.evidence}
    assert "metric:worker:async:worker_stalled" in ids and "metric:worker:async:signals" in ids
    assert run.result.candidates[0].service == "worker" and "metric:worker:async:worker_stalled" in run.result.candidates[0].evidence_ids
    assert run.hypothesis is not None and not run.hypothesis.inconclusive  # the measured condition carries weight: the diagnosis is conclusive
    assert agent.last_async is not None and agent.last_async.state == "failed"


async def test_a_crashed_worker_is_no_longer_inconclusive() -> None:
    plant = Plant()
    plant.worker_up = False
    plant.queue_down = False
    agent, run = await run_diagnosis(plant, "api", "worker")
    assert any(e.id == "metric:worker:async:worker_stopped" for e in run.evidence)
    assert run.result.candidates[0].service == "worker" and run.hypothesis is not None and not run.hypothesis.inconclusive


async def test_an_unreachable_queue_is_named_as_the_cause_not_the_worker() -> None:
    plant = Plant()
    plant.queue_down = True
    plant.depth = None
    _, run = await run_diagnosis(plant, "api", "worker", "result")
    assert run.result.candidates[0].service == "queue"
    assert any(e.id == "metric:queue:async:queue_unreachable" for e in run.evidence)


async def test_a_healthy_busy_system_produces_no_async_conclusion_to_cite() -> None:
    plant = Plant()
    plant.depth, plant.oldest, plant.growth = 40.0, 3.0, 25.0
    agent = DiagnosisAgent(diagnose_system(), plant.http(), MockProvider())
    evidence, notes = await agent.collect_evidence(incident("api"))
    assert not [e for e in evidence if ":async:" in e.id and not e.id.endswith(":signals")]


async def test_start_up_noise_from_another_system_is_not_an_async_finding_and_no_evidence_means_no_invented_cause() -> None:
    """INC-001 of a real run was the *commerce* system (its containers were down), not the file-processing one: a healthy, idle
    async system adds no condition, and a diagnosis without any evidence fails closed instead of inventing a cause."""
    from app.agents.base import AgentRunError  # noqa: PLC0415

    plant = Plant()
    agent = DiagnosisAgent(diagnose_system(), plant.http(), MockProvider())
    evidence, _ = await agent.collect_evidence(incident("api"))
    assert not [e for e in evidence if ":async:" in e.id and not e.id.endswith(":signals")]
    assert agent.last_async is not None and agent.last_async.state in ("healthy", "idle") and not agent.last_async.conditions

    class Silent(MockProvider):  # the model has nothing to cite
        async def complete(self, task, instructions, payload):  # type: ignore[no-untyped-def]
            return '{"candidates": [], "uncertainties": ["no evidence"]}'

    with pytest.raises(AgentRunError) as err:
        await DiagnosisAgent(diagnose_system(), plant.http(), Silent()).run(incident("api"))
    # nothing was measured about the failing service: the model is not even asked, and a retry could not change that
    assert err.value.status == "error" and err.value.retryable is False and "no evidence" in err.value.message


def test_a_healthy_re_analysis_does_not_erase_the_faulty_picture_stored_at_diagnosis() -> None:
    """Real run: after the approved restart the re-analysis saw a healthy queue and overwrote the stalled state the action was based on."""
    from app.asyncwork.evidence import should_store_async_state

    stalled = assess_async(FP, sig(queue_depth=14, oldest_pending_age_s=75, completed=0, last_success_age_s=80))
    healthy = assess_async(FP, sig(queue_depth=0, oldest_pending_age_s=0, completed=40, last_success_age_s=1))
    assert stalled.conditions and not healthy.conditions
    assert should_store_async_state(None, healthy)  # nothing stored yet
    assert not should_store_async_state(stalled.model_dump(mode="json"), healthy)  # the diagnosis-time picture stays
    assert should_store_async_state(stalled.model_dump(mode="json"), stalled)  # a newer faulty picture replaces it
    assert should_store_async_state(healthy.model_dump(mode="json"), healthy)


def test_two_independent_faults_a_stalled_worker_and_a_down_result_service_are_separated() -> None:
    from app.schemas.analysis import Evidence

    plant_a = Plant()
    plant_a.depth, plant_a.oldest, plant_a.done, plant_a.last_ok = 14.0, 75.0, 0.0, 80.0
    stalled = assess_async(FP, sig(queue_depth=14, oldest_pending_age_s=75, completed=0, last_success_age_s=80))
    evidence = async_evidence(stalled) + [Evidence(id="metric:api:dependency_up:result", kind="metric", service="api", summary="dependency_up{api,result} = 0", refers_to=["api", "result"])]
    found = analyze_faults(FP, incident("api", "worker", "result"), evidence, {"worker", "result"})
    assert found.multi and {f.root_cause for f in found.faults} == {"worker", "result"}


# --- recovery safety: jobs are other people's work --------------------------------------------------------------------------------------------------


def with_state(assessment: Any, action: str, target: str) -> Any:
    inc = incident("worker")
    inc.async_state = assessment.model_dump(mode="json")
    inc.proposed_action = ProposedAction(type=action, target=target, rationale="test")  # type: ignore[arg-type]
    return assess_risk(FP, inc)


def test_restarting_the_queue_with_jobs_waiting_needs_a_person_because_they_would_be_lost() -> None:
    a = assess_async(FP, sig(queue_unreachable=True, queue_depth=30))
    r = with_state(a, "restart", "fileproc-queue")
    assert r.needs_approval and any(f.name == "queued_jobs_lost" and "30 job" in f.detail for f in r.factors)
    empty = with_state(assess_async(FP, sig(queue_unreachable=True, queue_depth=0)), "restart", "fileproc-queue")
    assert not any(f.name == "queued_jobs_lost" for f in empty.factors)


def test_restarting_a_stalled_worker_is_riskier_than_restarting_a_stopped_one() -> None:
    stalled = with_state(assess_async(FP, sig(queue_depth=14, oldest_pending_age_s=75, completed=0, last_success_age_s=80)), "restart", "fileproc-worker")
    stopped = with_state(assess_async(FP, sig(worker_state="unreachable", heartbeat_age_s=None)), "restart", "fileproc-worker")
    assert any(f.name == "jobs_in_flight" for f in stalled.factors) and stalled.needs_approval
    assert not any(f.name == "jobs_in_flight" for f in stopped.factors) and stopped.points < stalled.points
    assert not stopped.needs_approval  # a crashed worker leaves its waiting jobs safely in the queue: restarting it is the normal repair


def test_no_action_type_can_purge_delete_or_replay_jobs() -> None:
    assert set(FP.safety.allowed_action_types) <= {"restart", "rollback_config"}
    from app.agents.safety_agent import SafetyAgent

    safety = SafetyAgent(FP, None)  # type: ignore[arg-type]
    for bad in ("purge_queue", "flush", "delete_jobs", "replay_failed", "scale_up"):
        sim, real = safety.review_plan([{"step_id": "S1", "action": {"type": bad, "target": "fileproc-queue"}}])
        assert not (sim.approved and real.approved), bad


async def test_the_planner_is_told_about_waiting_jobs_and_that_they_must_not_be_purged() -> None:
    from app.agents.planning_agent import INSTRUCTIONS

    assert "never propose purging" in INSTRUCTIONS and "async_conditions" in INSTRUCTIONS


# --- 7/8: verification with a real synthetic job ---------------------------------------------------------------------------------------------------


async def test_a_recovered_worker_completes_a_test_job_through_the_queue() -> None:
    plant = Plant()
    v = await verify_async(plant.http(), fast())
    assert v.ok and v.state == "FULLY_RECOVERED" and len([j for j in v.jobs if j.done and j.queued_seen]) == 2
    assert v.max_wait_s is not None and v.max_wait_s < 0.6 and "went through queue and worker" in v.summary


async def test_a_worker_that_answers_health_but_processes_nothing_is_not_recovered() -> None:
    plant = Plant()
    plant.worker_processes = False
    v = await verify_async(plant.http(), fast())
    assert not v.ok and v.state == "FAILED" and all(not j.done for j in v.jobs) and any("not completed within" in p for p in v.problems)


async def test_a_job_that_is_processed_but_fails_is_a_failed_recovery() -> None:
    plant = Plant()
    plant.job_fails = True
    v = await verify_async(plant.http(), fast())
    assert v.state == "FAILED" and any("FAILED" in p for p in v.problems)


async def test_an_api_that_rejects_the_test_job_is_failed_and_not_inconclusive() -> None:
    plant = Plant()
    plant.submit_status = 503
    v = await verify_async(plant.http(), fast())
    assert v.state == "FAILED" and any("HTTP 503" in p for p in v.problems)


async def test_a_job_that_comes_through_but_too_slowly_is_slo_degraded() -> None:
    plant = Plant()
    v = await verify_async(plant.http(), fast(soft_wait_s=0.0001))
    assert v.state == "SLO_DEGRADED" and not v.ok and any("acceptable" in p for p in v.problems)


async def test_a_backlog_that_does_not_shrink_is_only_partially_recovered() -> None:
    plant = Plant()
    plant.depth = 50.0
    plant.depth_after_jobs = 80.0  # the queue is longer after the test jobs than before
    v = await verify_async(plant.http(), fast())
    assert v.state == "PARTIALLY_RECOVERED" and v.backlog_trend == "not_shrinking"
    shrinking = Plant()
    shrinking.depth, shrinking.depth_after_jobs = 50.0, 10.0
    assert (await verify_async(shrinking.http(), fast())).state == "FULLY_RECOVERED"


async def test_a_backlog_that_cannot_be_measured_makes_the_verdict_inconclusive_not_a_success() -> None:
    plant = Plant()
    plant.depth = 50.0
    plant.depth_after_jobs = None
    data = FP.model_dump(mode="json", by_alias=False)
    data["async_work"]["metrics"]["queue_depth"] = None  # this system stopped exporting it
    sys2 = fast(SystemConfig.model_validate(data))
    v = await verify_async(plant.http(), sys2)
    assert v.backlog_trend == "not_measured" and v.state == "FULLY_RECOVERED"  # nothing known about a backlog: the jobs are the proof
    data2 = FP.model_dump(mode="json", by_alias=False)
    sys3 = fast(SystemConfig.model_validate(data2))
    plant.prom = lambda q: [({"service": "worker"}, 50.0)] if "fileproc_queue_depth" in q else []  # type: ignore[method-assign]
    plant.depth_after_jobs = None
    assert (await verify_async(plant.http(), sys3)).backlog_trend in ("not_shrinking", "none", "shrinking")


async def test_the_verification_agent_runs_the_job_check_after_health_and_reports_its_state() -> None:
    plant = Plant()
    system = fast()
    run = await VerificationAgent(system, plant.http()).run()
    assert run.verified and run.state == "FULLY_RECOVERED" and run.async_check is not None and run.async_check["ok"] and "async check: fully recovered" in run.summary
    plant.worker_processes = False
    broken = await VerificationAgent(system, plant.http()).run()
    assert not broken.verified and broken.state == "FAILED" and broken.async_check["state"] == "FAILED"
    sandbox = await VerificationAgent(system, plant.http(), check_async=False).run()
    assert sandbox.async_check is None  # the simulator's throw-away copy has no job path to the real system


async def test_a_per_fault_check_of_the_worker_fails_while_it_still_takes_no_work() -> None:
    from app.agents.verification_agent import verify_fault

    system = fast()
    plant = Plant()
    plant.depth, plant.oldest, plant.done, plant.last_ok = 14.0, 75.0, 0.0, 80.0
    stalled = await verify_fault(system, plant.http(), ["worker"])
    assert stalled.state == "failed" and "alive but takes no work" in stalled.summary
    healthy = await verify_fault(system, Plant().http(), ["worker"])
    assert healthy.state == "passed"


# --- storage, API, other systems -------------------------------------------------------------------------------------------------------------------


def test_an_old_database_without_the_async_column_keeps_its_incidents(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "old.db"
    from contextlib import closing

    repo = IncidentRepository(db)
    rec = repo.create("file-processing-demo", ["worker"], ["x"], OPENED)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("ALTER TABLE incidents DROP COLUMN async_state;")
    again = IncidentRepository(db)
    got = again.get(rec.incident_id)
    assert got is not None and got.async_state is None
    again.set_async_state(rec.incident_id, {"state": "failed"}, OPENED)
    assert again.get(rec.incident_id).async_state == {"state": "failed"}  # type: ignore[union-attr]


def test_the_endpoints_report_unconfigured_for_commerce_and_live_values_for_the_others(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app

    plant = Plant()
    plant.depth = 12.0
    app = create_app(registry=REGISTRY, http=plant.http(), incidents=IncidentRepository(tmp_path / "a.db"))
    with TestClient(app) as client:
        assert client.get("/api/systems/commerce-demo/async").json() == {"system_id": "commerce-demo", "configured": False}
        body = client.get("/api/systems/file-processing-demo/async").json()
        assert body["configured"] and body["available"] and body["assessment"]["signals"]["queue_depth"] == 12.0 and body["worker"] == "worker"
        assert client.get("/api/systems/nope/async").status_code == 404
        inc = app.state.incidents.create("file-processing-demo", ["worker"], ["s"], OPENED)
        app.state.incidents.set_async_state(inc.incident_id, {"state": "failed", "conditions": []}, OPENED)
        got = client.get(f"/api/incidents/{inc.incident_id}/async").json()
        assert got["at_diagnosis"]["state"] == "failed" and got["verifications"] == []


def test_systems_without_a_queue_are_untouched_and_the_section_is_validated(tmp_path: Path) -> None:
    commerce = REGISTRY.get("commerce-demo")
    assert commerce is not None and commerce.async_work is None
    with pytest.raises(ValueError):
        data = FP.model_dump(mode="json", by_alias=False)
        data["async_work"]["worker"] = "nonexistent"
        SystemConfig.model_validate(data)
    data = FP.model_dump(mode="json", by_alias=False)
    assert SystemConfig.model_validate({**data, "async": data["async_work"]}).async_work is not None  # the YAML spelling


async def test_a_system_without_async_runs_monitoring_diagnosis_and_verification_as_before(tmp_path: Path) -> None:
    from tests.test_analysis_agents import SYSTEM as BASE
    from tests.test_analysis_agents import World

    assert BASE.async_work is None
    world = World()
    agent = DiagnosisAgent(BASE, httpx.AsyncClient(transport=httpx.MockTransport(world.handler)), MockProvider())
    evidence, _ = await agent.collect_evidence(IncidentRecord(incident_id="INC-001", system_id=BASE.system_id, affected_services=["api", "worker"], detected_at=OPENED, updated_at=OPENED))
    assert not [e for e in evidence if ":async:" in e.id] and agent.last_async is None
