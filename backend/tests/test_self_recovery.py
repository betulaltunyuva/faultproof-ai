"""Self-recovery reliability (Feature 11): internal health, progress-based watchdog, circuit breakers, dependency outages, admission control.

Mock model, fake Docker, fake HTTP, temporary SQLite: no network, no real containers.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.database.approvals import ApprovalStore
from app.durability import DurabilityStore
from app.llm import MockProvider
from app.llm.base import LLMQuotaExhausted, LLMTimeout, LLMUnavailable
from app.llm.metered import MeteredProvider
from app.schemas.system import SystemConfig
from app.reliability import DEPS, PROGRESS, Reliability, ReliabilityConfig
from app.reliability.core import Admission, Watchdog
from app.reliability.health import DEGRADED, HEALTHY, UNAVAILABLE, UNKNOWN, HealthMonitor
from app.reliability.runtime import DependencyTracker, ProgressTracker, bounded_retry
from app.reliability.store import ReliabilityStore
from app.tools.executor_client import ExecutorClient, ExecutorUnavailable
from tests.test_analysis_agents import ScriptedLLM
from tests.test_recovery_pipeline import Rig, forced_plan, make_system

pytestmark = pytest.mark.anyio


def make_orch(rig: Rig, cfg: ReliabilityConfig | None = None, executor: ExecutorClient | None = None, llm=None) -> Orchestrator:  # type: ignore[no-untyped-def]
    rel = Reliability(rig.repo.db_path, cfg or ReliabilityConfig())
    return Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, llm or rig.llm, executor or rig.executor, reliability=rel)


async def settle(orch: Orchestrator, timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while (orch._tasks or orch._rel.admission.deferred) and time.monotonic() < end:
        await asyncio.sleep(0.02)
    assert not orch._tasks, "analyses are still running"


async def first_hit(wd: Watchdog, timeout: float = 15.0) -> list[dict]:
    """Scan until the watchdog finds the stuck stage. Was a fixed sleep of 0.7-0.8 s, which failed when a loaded machine had not yet
    reached the stage (and exceeded its 0.3 s limit) by then. A scan that finds nothing changes nothing."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        hits = wd.scan()
        if hits:
            return hits
        await asyncio.sleep(0.05)
    raise AssertionError(f"the watchdog found no stuck stage in {timeout:.0f} s")


# --- 12. circuit breaker ------------------------------------------------------------------------------------------------------------------


def test_a_circuit_breaker_opens_after_repeated_failures_tries_once_after_the_cooldown_and_closes_on_success() -> None:
    now = [0.0]
    events: list[tuple[str, str]] = []
    deps = DependencyTracker(clock=lambda: now[0])
    deps.configure(3, 30.0, 300.0)
    deps.on_event = lambda kind, name, detail: events.append((kind, name))
    for _ in range(2):
        deps.failure("executor", "ConnectError")
    assert deps.allow("executor")  # two failures are not yet an outage
    deps.failure("executor", "ConnectError")
    assert not deps.allow("executor") and deps.view("executor")["state"] == "open" and ("breaker_opened", "executor") in events
    now[0] = 31.0
    assert deps.allow("executor") and not deps.allow("executor")  # ONE trial call, not a flood
    deps.failure("executor", "ConnectError")  # the trial fails: open again with a longer cooldown
    assert deps.view("executor")["state"] == "open" and deps.view("executor")["retry_in_s"] == 60.0 and ("breaker_reopened", "executor") in events
    now[0] = 100.0
    assert deps.allow("executor")
    deps.success("executor")
    assert deps.view("executor")["state"] == "closed" and deps.allow("executor") and ("breaker_closed", "executor") in events
    assert deps.view("executor")["last_ok_at"] is not None



def _tracker(store: ReliabilityStore, mono: list[float], wall: list[float]) -> DependencyTracker:
    """A fresh process: its own monotonic clock, the shared wall clock, the breakers of the previous process."""
    deps = DependencyTracker(clock=lambda: mono[0], wall=lambda: wall[0])
    deps.configure(3, 30.0, 300.0)
    deps.restore(store.breakers())
    deps.on_change = store.save_breaker
    return deps


def test_an_open_breaker_stays_open_across_a_restart_for_the_rest_of_its_cooldown(tmp_path: Path) -> None:
    store = ReliabilityStore(tmp_path / "rel.db")
    wall = [1_000_000.0]
    first = _tracker(store, [500.0], wall)
    for _ in range(3):
        first.failure("llm", "LLMTimeout")
    assert first.view("llm")["state"] == "open"
    wall[0] += 10  # the process dies; a new one starts 10 s later with a monotonic clock that starts somewhere else
    second = _tracker(store, [7.0], wall)
    view = second.view("llm")
    assert view["state"] == "open" and not second.allow("llm") and view["retry_in_s"] == 20.0  # the 10 s spent down count
    assert view["consecutive_failures"] == 3 and view["times_opened"] == 1 and view["last_error_kind"] == "LLMTimeout"
    wall[0] += 100  # a restart long after the cooldown: one trial, as before
    third = _tracker(store, [3.0], wall)
    assert third.allow("llm") and not third.allow("llm")
    third.success("llm")
    assert _tracker(store, [0.0], wall).view("llm")["state"] == "closed"  # the recovery is remembered too


def test_a_breaker_that_was_half_open_allows_one_new_trial_after_a_restart(tmp_path: Path) -> None:
    store = ReliabilityStore(tmp_path / "rel.db")
    wall, mono = [2_000_000.0], [0.0]
    first = _tracker(store, mono, wall)
    for _ in range(3):
        first.failure("executor", "ConnectError")
    mono[0] += 31
    wall[0] += 31
    assert first.allow("executor")  # the trial call is in flight when the process dies (half-open is not written: it changes nothing on disk)
    second = _tracker(store, [0.0], wall)
    assert second.allow("executor") and not second.allow("executor")  # the lost trial is replaced by ONE new one


def test_healthy_calls_do_not_write_to_the_database(tmp_path: Path) -> None:
    store = ReliabilityStore(tmp_path / "rel.db")
    deps = _tracker(store, [0.0], [1.0])
    writes: list[str] = []
    deps.on_change = lambda b: writes.append(b["state"])
    for _ in range(100):
        deps.success("prometheus")
    deps.failure("prometheus", "ReadTimeout")
    deps.success("prometheus")
    assert writes == ["closed", "closed"]  # only the failure and the end of the failure streak


def test_a_restored_breaker_never_gets_a_longer_cooldown_than_configured(tmp_path: Path) -> None:
    store = ReliabilityStore(tmp_path / "rel.db")
    store.save_breaker({"name": "llm", "state": "open", "failures": 9, "opened_wall": 100.0, "cooldown_s": 99999.0, "opened_count": 4,
                        "last_fail_wall": 100.0, "last_error_kind": "x", "last_ok_wall": None})
    deps = _tracker(store, [0.0], [110.0])
    assert deps.view("llm")["retry_in_s"] == 290.0  # capped at max_cooldown (300 s), 10 s already spent


def test_the_running_backend_restores_its_breakers_from_its_own_database(tmp_path: Path) -> None:
    store = ReliabilityStore(tmp_path / "rel.db")
    store.save_breaker({"name": "prometheus", "state": "open", "failures": 3, "opened_wall": time.time(), "cooldown_s": 30.0, "opened_count": 1,
                        "last_fail_wall": time.time(), "last_error_kind": "ConnectError", "last_ok_wall": None})
    rel = Reliability(tmp_path / "rel.db")
    assert DEPS.view("prometheus")["state"] == "open" and not DEPS.allow("prometheus")
    assert [e["kind"] for e in rel.store.events(5)] == ["breaker_restored"]
    for _ in range(3):
        DEPS.failure("llm", "LLMTimeout")
    assert {b["name"]: b["state"] for b in store.breakers()} == {"llm": "open", "prometheus": "open"}

async def test_bounded_retry_retries_reads_a_few_times_and_stops_when_the_breaker_is_open() -> None:
    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise ExecutorUnavailable("blip")
        return "ok"

    async def no_sleep(_: float) -> None:
        return None

    assert await bounded_retry(flaky, attempts=3, sleep=no_sleep) == "ok" and calls["n"] == 3
    calls["n"] = -10
    with pytest.raises(ExecutorUnavailable):
        await bounded_retry(flaky, attempts=2, sleep=no_sleep)  # bounded: never an endless loop
    for _ in range(3):
        DEPS.failure("x")
    seen = {"n": 0}

    async def should_not_run() -> None:
        seen["n"] += 1

    with pytest.raises(RuntimeError):
        await bounded_retry(should_not_run, dep="x", sleep=no_sleep)
    assert seen["n"] == 0


# --- 5/6. the language model: timeout, quota, breaker -----------------------------------------------------------------------------


class FailingLLM(MockProvider):
    def __init__(self, error: Exception, live: bool = True) -> None:
        self.error, self.calls_made, self.is_live = error, 0, live

    async def complete(self, task, instructions, payload):  # type: ignore[no-untyped-def]
        self.calls_made += 1
        raise self.error


async def test_repeated_model_timeouts_open_the_breaker_and_stop_hitting_the_model() -> None:
    inner = FailingLLM(LLMTimeout("slow"))
    llm = MeteredProvider(inner)
    for _ in range(3):
        with pytest.raises(LLMTimeout):
            await llm.complete("diagnosis", "i", {})
    with pytest.raises(LLMUnavailable):
        await llm.complete("diagnosis", "i", {})
    assert inner.calls_made == 3 and DEPS.view("llm")["state"] == "open"  # the 4th call never left


async def test_a_quota_failure_is_reported_as_such_and_is_not_mistaken_for_an_outage() -> None:
    inner = FailingLLM(LLMQuotaExhausted("daily quota"))
    llm = MeteredProvider(inner)
    for _ in range(4):
        with pytest.raises(LLMQuotaExhausted):
            await llm.complete("planning", "i", {})
    assert DEPS.view("llm")["state"] == "closed" and llm.status()["last_error_kind"] == "quota_exhausted" and inner.calls_made == 4


@pytest.mark.parametrize("error", [LLMTimeout("t"), LLMQuotaExhausted("q")])
async def test_when_the_model_is_down_the_analysis_uses_the_rule_based_ranking_and_no_action_runs_without_a_plan(tmp_path: Path, error: Exception) -> None:
    data = make_system().model_dump(mode="json")
    data["analysis"]["deterministic_fallback"] = True  # the system opted into the bounded rule-based fallback (Feature 'AI failure resilience')
    rig = Rig(tmp_path, SystemConfig.model_validate(data), FailingLLM(error, live=False))
    outcome = await make_orch(rig).analyze(rig.incident.incident_id)
    diag = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "diagnosis")
    assert diag.status == "ok" and diag.output["source"] == "fallback"  # reliable, bounded, rule-based
    assert outcome.status == "failed" and outcome.failed_stage == "planning" and rig.docker.restarted == []  # no plan from the model: nothing is executed


# --- 7. Prometheus lost --------------------------------------------------------------------------------------------------------------------


async def test_a_lost_prometheus_makes_the_diagnosis_inconclusive_and_records_when_metrics_were_last_read(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))
    ok = rig.world.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "prom.test":
            raise httpx.ConnectError("prometheus is gone")
        return ok(request)

    rig.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await make_orch(rig).analyze(rig.incident.incident_id)
    diag = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "diagnosis")
    assert rig.stored().diagnosis_inconclusive is True
    assert "metrics were unavailable" in diag.output["evidence_integrity"]["reason"] and "never in this process" in diag.output["evidence_integrity"]["reason"]
    assert any("metrics could not be read" in n for n in diag.input_summary["collection_notes"])
    assert not any(e["kind"] == "metric" for e in diag.input_summary["evidence"])  # no measured number was invented or kept from before
    assert DEPS.view("prometheus")["fail_count"] >= 1 and DEPS.view("prometheus")["ok_count"] == 0  # the outage is counted; no read ever succeeded


async def test_old_metrics_are_not_served_after_prometheus_goes_away() -> None:
    from app.tools.prometheus import PrometheusClient, PrometheusError

    state = {"up": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("gone")
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [{"metric": {}, "value": [0, "1"]}]}})

    client = PrometheusClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://prom.test")
    assert await client.query("up") == [({}, 1.0)]
    stamp = DEPS.last_ok("prometheus")
    state["up"] = False
    with pytest.raises(PrometheusError) as err:
        await client.query("up")
    assert stamp in str(err.value)  # the age of the last good read is part of the error, the old value is not returned


# --- 8. SQLite unavailable -----------------------------------------------------------------------------------------------------------------


async def test_when_critical_records_cannot_be_written_no_recovery_action_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))
    orch = make_orch(rig)

    def broken() -> float:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(orch._rel.store, "probe_write", broken)
    outcome = await orch.analyze(rig.incident.incident_id)
    assert outcome.status == "needs_attention" and rig.docker.restarted == []
    assert rig.executor_log() == [] and orch._dur.list_actions(rig.incident.incident_id) == []  # nothing was started, nothing is on record as applied
    assert any(e["kind"] == "recovery_refused" for e in ReliabilityStore(rig.repo.db_path).events())
    assert rig.stored().recovery_status != "executed"


# --- 9. executor unavailable ---------------------------------------------------------------------------------------------------------------


async def test_an_unreachable_executor_means_nothing_is_run_and_nothing_is_reported_as_done(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("executor down")

    dead = ExecutorClient(httpx.AsyncClient(transport=httpx.MockTransport(down)), "http://executor.test")
    outcome = await make_orch(rig, executor=dead).analyze(rig.incident.incident_id)
    assert outcome.status in ("stopped_by_safety", "needs_attention", "recovery_failed") and outcome.status != "recovered"
    assert rig.docker.restarted == [] and rig.stored().recovery_status != "executed"
    assert DEPS.view("executor")["fail_count"] >= 1


async def test_an_open_executor_breaker_refuses_the_recovery_before_anything_is_recorded_as_started(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))
    orch = make_orch(rig)
    for _ in range(3):
        DEPS.failure("executor", "ConnectError")
    result = await orch._recovery_node({"incident_id": rig.incident.incident_id, "round": 1})
    assert result["recovery_ok"] is False and result["outcome"] == "needs_attention" and rig.docker.restarted == []
    assert orch._dur.list_actions(rig.incident.incident_id) == []
    rec = [d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "recovery"]
    assert rec and rec[0].output["not_applied"] is True


# --- 10/11. the watchdog ---------------------------------------------------------------------------------------------------------------------


def watch_rig(tmp_path: Path, cancel_ok: bool = True, **cfg):  # type: ignore[no-untyped-def]
    rel = Reliability(tmp_path / "w.db", ReliabilityConfig(**cfg))
    dur = DurabilityStore(tmp_path / "w.db")
    now = [0.0]
    PROGRESS._clock = lambda: now[0]
    cancelled: list[str] = []
    wd = Watchdog(rel, dur, "me", lambda i: (cancelled.append(i), cancel_ok)[1], ApprovalStore(tmp_path / "w.db"), now=lambda: 1_000.0 + now[0])
    return rel, dur, wd, now, cancelled


def start(dur: DurabilityStore, incident: str, stage: str, status: str = "running", owner: str = "me"):  # type: ignore[no-untyped-def]
    run = dur.start_run(incident, owner, 3600.0)
    dur.set_progress(run.run_id, owner, stage=stage, status=status)
    return run


def test_a_stage_without_any_sign_of_life_is_flagged_persisted_and_cancelled_for_resume(tmp_path: Path) -> None:
    rel, dur, wd, now, cancelled = watch_rig(tmp_path, stage_timeout_s={"diagnosis": 100.0})
    run = start(dur, "INC-001", "diagnosis")
    PROGRESS.enter("INC-001", "diagnosis")
    now[0] = 50.0
    assert wd.scan() == []
    now[0] = 150.0
    (hit,) = wd.scan()
    assert hit["stage"] == "diagnosis" and hit["action"] == "cancelled_for_resume" and cancelled == ["INC-001"]
    flag = rel.store.flags(open_only=True)[0]
    assert flag["run_id"] == run.run_id and flag["cancels"] == 1  # persisted, survives a restart of the backend
    assert any(e["kind"] == "watchdog_stuck" for e in rel.store.events())


def test_a_long_stage_that_keeps_showing_life_is_never_called_stuck(tmp_path: Path) -> None:
    rel, dur, wd, now, cancelled = watch_rig(tmp_path, stage_timeout_s={"verification": 100.0})
    start(dur, "INC-001", "verification")
    PROGRESS.enter("INC-001", "verification")
    for t in range(10, 600, 10):  # six minutes in a stage with a 100 s limit, but a probe answers every 10 s
        now[0] = float(t)
        PROGRESS.beat("INC-001")
        assert wd.scan() == []
    assert cancelled == [] and rel.store.flags(open_only=True) == []
    assert wd.false_alarms_avoided == 1 and any(e["kind"] == "watchdog_long_but_alive" for e in rel.store.events())


def test_waiting_for_a_person_is_not_a_stuck_stage(tmp_path: Path) -> None:
    rel, dur, wd, now, cancelled = watch_rig(tmp_path)
    start(dur, "INC-001", "approval", status="awaiting_approval")
    PROGRESS.enter("INC-001", "approval")
    now[0] = 99_999.0
    assert wd.scan() == [] and cancelled == []


def test_a_run_is_not_cancelled_forever_the_third_time_it_ends_as_needs_attention(tmp_path: Path) -> None:
    rel, dur, wd, now, cancelled = watch_rig(tmp_path, stage_timeout_s={"planning": 10.0}, max_stuck_cancels=2)
    run = start(dur, "INC-001", "planning")
    PROGRESS.enter("INC-001", "planning")
    actions = []
    for t in (20.0, 40.0, 60.0):
        now[0] = t
        actions.append(wd.scan()[0]["action"])
    assert actions == ["cancelled_for_resume", "cancelled_for_resume", "finished_needs_attention"]
    final = dur.get_run(run.run_id)
    assert final.finished_at is not None and final.status == "needs_attention" and final.outcome == "stuck"
    assert wd.scan() == []  # finished: no endless loop


def test_a_run_of_another_worker_is_recorded_but_never_touched(tmp_path: Path) -> None:
    rel, dur, wd, now, cancelled = watch_rig(tmp_path, stage_timeout_s={"diagnosis": 0.001})
    start(dur, "INC-009", "diagnosis", owner="someone-else")
    wd._now = time.time
    time.sleep(0.01)
    (hit,) = wd.scan()
    assert hit["action"] == "recorded_only" and cancelled == []


def test_an_approval_nobody_is_waiting_for_any_more_is_invalidated(tmp_path: Path) -> None:
    rel, dur, wd, now, cancelled = watch_rig(tmp_path)
    approvals = ApprovalStore(tmp_path / "w.db")
    orphan = approvals.request("INC-404", 1, {"type": "restart", "target": "x"}, {}, 600.0)
    start(dur, "INC-001", "approval", status="awaiting_approval")
    waiting = approvals.request("INC-001", 1, {"type": "restart", "target": "x"}, {}, 600.0)
    wd.scan()
    assert approvals.get(orphan.approval_id).status != "pending" and approvals.get(waiting.approval_id).status == "pending"
    assert any(e["kind"] == "approval_invalidated" for e in rel.store.events())


# --- 2/3. a stuck agent is stopped and the run continues exactly once ------------------------------------------------------------------------


class HangOnce(ScriptedLLM):
    def __init__(self, task: str) -> None:
        super().__init__()
        self.task, self.hung = task, False

    async def complete(self, task, instructions, payload):  # type: ignore[no-untyped-def]
        if task == self.task and not self.hung:
            self.hung = True
            await asyncio.sleep(120)
        return await super().complete(task, instructions, payload)


async def test_a_diagnosis_that_hangs_is_cancelled_by_the_watchdog_and_the_run_resumes_to_a_single_recovery(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), HangOnce("diagnosis"))
    orch = make_orch(rig, ReliabilityConfig(stage_timeout_s={"diagnosis": 0.3}))
    wd = Watchdog(orch._rel, orch._dur, orch._worker_id, orch.cancel_analysis, now=time.time)
    orch.schedule(rig.incident.incident_id)
    (hit,) = await first_hit(wd)
    assert hit["action"] == "cancelled_for_resume"
    await settle(orch)
    run = orch._dur.latest_run(rig.incident.incident_id)
    assert run.status == "interrupted"
    orch.resume_interrupted()
    await settle(orch)
    run = orch._dur.latest_run(rig.incident.incident_id)
    assert run.status == "recovered" and run.resume_count == 1
    assert rig.docker.restarted == ["fake-db"]  # repaired once, however many times the run was taken over
    kinds = [e["kind"] for e in orch._rel.store.events(30)]
    assert "watchdog_stuck" in kinds and "run_resumed" in kinds


class HangingExecutor(ExecutorClient):
    """The first recovery request never comes back (the process is stuck after the ledger entry was written)."""

    def __init__(self, inner: ExecutorClient) -> None:
        self.__dict__.update(inner.__dict__)
        self.hung = False

    async def execute(self, action, target, incident_id, action_id=None, grant=None):  # type: ignore[no-untyped-def]
        if not self.hung:
            self.hung = True
            await asyncio.sleep(120)
        return await super().execute(action, target, incident_id, action_id, grant=grant)


async def test_a_recovery_that_hangs_is_never_executed_twice_the_ledger_and_the_executor_decide(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")] * 3))
    orch = make_orch(rig, ReliabilityConfig(stage_timeout_s={"recovery": 0.3}), executor=HangingExecutor(rig.executor))
    wd = Watchdog(orch._rel, orch._dur, orch._worker_id, orch.cancel_analysis, now=time.time)
    orch.schedule(rig.incident.incident_id)
    assert (await first_hit(wd))[0]["stage"] == "recovery"
    await settle(orch)
    first = orch._dur.list_actions(rig.incident.incident_id)
    assert [a.status for a in first] == ["executing"] and rig.docker.restarted == []  # on record BEFORE the call; the executor never received it
    orch.resume_interrupted()
    await settle(orch)
    statuses = [a.status for a in orch._dur.list_actions(rig.incident.incident_id)]
    assert "not_applied" in statuses and statuses.count("executed") == 1  # proven not applied, then applied exactly once
    assert rig.docker.restarted == ["fake-db"] and orch._rel.recovery_slots._value == orch._rel.config.max_concurrent_recoveries  # the recovery slot was given back


async def test_scheduling_the_same_incident_twice_runs_it_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))
    orch = make_orch(rig)
    orch.schedule(rig.incident.incident_id)
    orch.schedule(rig.incident.incident_id)
    await settle(orch)
    assert len(orch._dur.list_runs()) == 1 and rig.docker.restarted == ["fake-db"]


# --- 13. concurrent incident load ----------------------------------------------------------------------------------------------------------


async def test_a_burst_of_incidents_is_limited_deferred_with_reasons_and_none_is_lost(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), MockProvider())
    ids = [rig.incident.incident_id] + [rig.repo.create("fake", ["api", "worker"], ["api: 5xx"], f"2026-01-01T00:00:0{n}.000+00:00").incident_id for n in range(1, 6)]
    orch = make_orch(rig, ReliabilityConfig(max_concurrent_analyses=2, max_per_system=2))
    live = {"now": 0, "peak": 0}
    original = orch.analyze

    async def counted(incident_id: str):  # type: ignore[no-untyped-def]
        live["now"] += 1
        live["peak"] = max(live["peak"], live["now"])
        try:
            return await original(incident_id)
        finally:
            live["now"] -= 1

    orch.analyze = counted  # type: ignore[method-assign]
    for i in ids:
        orch.schedule(i)
    assert len(orch._rel.admission.deferred) == 4  # waiting, not dropped
    await settle(orch, 60)
    assert live["peak"] <= 2
    assert all(any(d.agent == "orchestrator" for d in rig.repo.list_decisions(i)) for i in ids)  # every incident was analysed
    deferred = [e for e in orch._rel.store.events(100) if e["kind"] == "analysis_deferred"]
    assert len(deferred) == 4 and all("slot" in e["detail"] or "system" in e["detail"] for e in deferred)


def test_one_busy_system_cannot_take_all_the_slots_of_the_others_and_a_full_waiting_list_rejects_visibly(tmp_path: Path) -> None:
    store = ReliabilityStore(tmp_path / "a.db")
    adm = Admission(ReliabilityConfig(max_concurrent_analyses=3, max_per_system=2, max_queue=2), store)
    assert adm.admit("A1", "a")[0] and adm.admit("A2", "a")[0]
    assert not adm.admit("A3", "a")[0] and "system 'a'" in adm.deferred["A3"]["reason"]  # a's third waits although a global slot is free
    assert adm.admit("B1", "b")[0]
    assert not adm.admit("A4", "a")[0]  # (global limit reached now)
    assert len(adm.deferred) == 2 and adm.admit("A5", "a") == (False, "rejected: waiting list full") and adm.rejected_total == 1
    assert any(e["kind"] == "analysis_rejected" and e["incident_id"] == "A5" for e in store.events())
    adm.release("B1")
    assert adm.next_ready() is None  # a free global slot, but every waiter belongs to system a, which is still at its own limit
    adm.release("A1")
    assert adm.next_ready()[1] == "a"  # now a waiter may start


# --- 1. restart, startup events, health ------------------------------------------------------------------------------------------------------


def test_the_health_view_never_calls_missing_telemetry_healthy(tmp_path: Path) -> None:
    import asyncio as aio

    rel = Reliability(tmp_path / "h.db")
    snap = aio.run(HealthMonitor(SimpleNamespace(reliability=rel)).snapshot(force=True))
    by = {c["id"]: c["state"] for c in snap["components"]}
    assert by["backend"] == HEALTHY and by["database"] == HEALTHY
    assert by["llm"] == UNKNOWN and by["executor"] == UNKNOWN and by["prometheus"] == UNKNOWN and by["orchestrator"] == UNKNOWN and by["agents"] == UNKNOWN


def test_a_failing_database_and_an_unreachable_executor_put_the_platform_in_degraded_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio as aio

    rel = Reliability(tmp_path / "h.db")
    monkeypatch.setattr(rel.store, "probe_write", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")))

    class Dead:
        async def health(self) -> bool:
            raise ExecutorUnavailable("down")

    snap = aio.run(HealthMonitor(SimpleNamespace(reliability=rel, executor=Dead())).snapshot(force=True))
    by = {c["id"]: c["state"] for c in snap["components"]}
    assert by["database"] == UNAVAILABLE and by["executor"] == UNAVAILABLE and snap["overall"] == UNAVAILABLE
    assert snap["degraded_mode"]["active"] and {r["component"] for r in snap["degraded_mode"]["reasons"]} >= {"database", "executor"}


def test_the_model_state_is_taken_from_its_real_calls_and_a_mock_is_never_shown_as_healthy(tmp_path: Path) -> None:
    import asyncio as aio

    rel = Reliability(tmp_path / "h.db")
    state = lambda llm: {c["id"]: c for c in aio.run(HealthMonitor(SimpleNamespace(reliability=rel, llm=llm)).snapshot(force=True))["components"]}["llm"]  # noqa: E731
    assert state(MeteredProvider(MockProvider()))["state"] == UNKNOWN
    live = MeteredProvider(FailingLLM(LLMTimeout("t")))
    for _ in range(2):
        with pytest.raises(LLMTimeout):
            aio.run(live.complete("x", "i", {}))
    assert state(live)["state"] == UNAVAILABLE
    assert "AIza" not in str(state(live))


def test_the_api_reports_health_events_and_the_watchdog_and_never_a_key(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.database.incidents import IncidentRepository

    world = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    repo = IncidentRepository(tmp_path / "api.db")
    with TestClient(create_app(registry=SystemRegistry({"fake": make_system()}), http=httpx.AsyncClient(transport=world), incidents=repo, start_monitoring=False)) as client:
        body = client.get("/api/reliability/health").json()
        assert {c["id"] for c in body["components"]} == {"backend", "database", "orchestrator", "agents", "llm", "prometheus", "executor"}
        assert {c["id"]: c["state"] for c in body["components"]}["orchestrator"] == UNKNOWN  # agents are off in this backend: stated, not assumed
        assert any(e["kind"] == "backend_started" for e in client.get("/api/reliability/events").json())
        assert client.get("/api/reliability/watchdog").json()["available"] is False and isinstance(client.get("/api/reliability/breakers").json(), dict)
        assert "api_key" not in client.get("/api/reliability/health").text.lower()


# --- progress tracking and supervisor ------------------------------------------------------------------------------------------------------------


def test_the_progress_tracker_counts_any_beat_as_life_and_a_stage_change_resets_it() -> None:
    now = [0.0]
    p = ProgressTracker(clock=lambda: now[0])
    p.enter("INC-1", "diagnosis")
    now[0] = 50.0
    assert p.idle_s("INC-1") == 50.0
    p.beat("INC-1")
    assert p.idle_s("INC-1") == 0.0
    now[0] = 80.0
    p.enter("INC-1", "planning")
    assert p.info("INC-1").stage == "planning" and p.idle_s("INC-1") == 0.0


def test_the_supervisor_restarts_a_crashing_program_with_a_limit_and_leaves_a_clean_exit_alone() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("supervise", Path(__file__).resolve().parents[2] / "scripts" / "supervise.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def fake(codes: list[int]):  # type: ignore[no-untyped-def]
        it = iter(codes)
        return lambda cmd: SimpleNamespace(wait=lambda: next(it))

    clock, sleeps, logs = [0.0], [], []

    def tick() -> float:
        clock[0] += 1.0
        return clock[0]

    code = mod.supervise(["python", "x"], popen=fake([1, 1, 0]), sleep=sleeps.append, clock=tick, log=logs.append)
    assert code == 0 and sleeps == [2.0, 4.0]  # two restarts with growing pauses, then a clean exit is respected
    loop = mod.supervise(["python", "x"], max_restarts=3, popen=fake([1] * 10), sleep=sleeps.append, clock=tick, log=logs.append)
    assert loop == 3 and any("crash loop" in line for line in logs)
    assert not any("secret" in line.lower() for line in logs)
