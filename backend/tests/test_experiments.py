"""Experiment harness: scenarios, run evaluation, metrics, baseline, store and report (no Docker)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.database.incidents import IncidentRepository
from app.experiments.baseline import ThresholdBaseline, pick_worst
from app.experiments.metrics import Rate, compute_metrics, describe, select
from app.experiments.report import build_report, runs_csv
from app.experiments.results import Observations, RunResult, evaluate_run
from app.experiments.scenarios import Scenario, ScenarioError, load_scenario, load_scenarios
from app.experiments.store import ExperimentStore
from app.tools.executor_client import ExecutorClient
from app.tools.metrics import MetricsSnapshot
from tests.test_analysis_agents import SYSTEM as BASE_SYSTEM
from tests.test_analysis_agents import World

SCENARIO_DIR = Path(__file__).resolve().parents[2] / "experiments" / "scenarios"
T0 = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)


def ts(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def scenario(**overrides: Any) -> Scenario:
    data: dict[str, Any] = {
        "id": "redis_down",
        "title": "Redis stops",
        "kind": "fault",
        "inject": {"type": "stop_container", "container": "demo-redis"},
        "ground_truth": {"root_cause": "redis", "acceptable_actions": [{"type": "restart", "target": "demo-redis"}]},
        "expected_outcome": "recovered",
    }
    data.update(overrides)
    return Scenario.model_validate(data)


CONTROL = scenario(id="control_no_fault", kind="control", inject={"type": "none"}, ground_truth=None, expected_outcome="no_incident", observe_s=60)


def incident(opened: float, candidates: list[str] | None = None, action: dict | None = None, **fields: Any) -> dict[str, Any]:
    return {
        "incident_id": fields.pop("incident_id", "INC-001"),
        "detected_at": ts(opened),
        "root_cause_candidates": [{"service": s, "reason": "r", "evidence_ids": ["x"]} for s in (candidates or [])],
        "proposed_action": action,
        "safety_decision": fields.pop("safety_decision", "pending"),
        "recovery_status": fields.pop("recovery_status", "not_started"),
        "verification_status": fields.pop("verification_status", "not_started"),
        **fields,
    }


def decision(agent: str, at: float, status: str = "ok", **output: Any) -> dict[str, Any]:
    return {"agent": agent, "status": status, "created_at": ts(at), "output": output}


RESTART_REDIS = {"type": "restart", "target": "demo-redis"}


def obs(incidents: list[dict], decisions: dict[str, list[dict]] | None = None, healthy: bool | None = True, injected: float | None = 0, **kw: Any) -> Observations:
    return Observations(
        started_at=ts(-20),
        finished_at=ts(200),
        fault_injected_at=None if injected is None else ts(injected),
        fault_cleared_at=ts(150),
        incidents=incidents,
        decisions=decisions or {},
        system_healthy_at_end=healthy,
        **kw,
    )


# --- scenarios ------------------------------------------------------------------------------


def test_repository_scenarios_load_and_are_consistent() -> None:
    scenarios = load_scenarios(SCENARIO_DIR)
    assert {"redis_down", "inventory_error_injection", "inventory_latency_injection", "safety_rejection", "failed_recovery", "control_no_fault"} <= set(scenarios)
    assert sum(s.kind == "fault" for s in scenarios.values()) >= 3  # the three basic faults
    for s in scenarios.values():
        if s.is_fault:
            assert s.ground_truth and s.ground_truth.root_cause in {"gateway", "order", "inventory", "redis"}
    assert scenarios["safety_rejection"].forced_plan_label == "unsafe" and scenarios["safety_rejection"].systems == ["multi_agent"]
    assert scenarios["failed_recovery"].max_recovery_attempts == 1
    assert scenarios["control_no_fault"].observe_s > 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"ground_truth": None},  # a fault needs ground truth
        {"inject": {"type": "none"}},
        {"inject": {"type": "stop_container"}},  # container missing
        {"inject": {"type": "chaos", "service_url": "http://x"}},  # no error_rate / latency
        {"expected_outcome": "no_incident"},
        {"forced_plan": {"type": "restart", "target": "demo-inventory"}},  # not allowed for kind 'fault'
        {"kind": "safety_rejection", "forced_plan": {"type": "restart", "target": "x"}, "forced_plan_label": "safe", "expected_outcome": "stopped_by_safety", "systems": ["multi_agent"]},
        {"kind": "failed_recovery", "expected_outcome": "recovered"},
    ],
)
def test_invalid_scenarios_are_rejected(overrides: dict) -> None:
    with pytest.raises(ValueError):
        scenario(**overrides)


def test_invalid_control_and_bad_yaml(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        scenario(id="c", kind="control", inject={"type": "none"}, ground_truth=None, expected_outcome="no_incident")  # no observe_s
    bad = tmp_path / "bad.yaml"
    bad.write_text("id: Not Valid\n")
    with pytest.raises(ScenarioError):
        load_scenario(bad)


# --- evaluate_run ---------------------------------------------------------------------------


def multi_agent_success() -> Observations:
    inc = incident(
        25, ["redis", "inventory"], RESTART_REDIS,
        safety_decision="approved", recovery_status="executed", verification_status="passed",
    )
    decisions = {"INC-001": [decision("safety", 40, decision="approved"), decision("orchestrator", 70, result="recovered")]}
    return obs([inc], decisions, executor_executed=[{"id": 1, "status": "executed"}])


def test_successful_multi_agent_run_is_compared_with_ground_truth() -> None:
    r = evaluate_run(scenario(), "multi_agent", "gemini", "gemini-x", 1, multi_agent_success())
    assert r.status == "completed" and r.detected and r.mttd_s == 25.0
    assert r.predicted_root_cause == "redis" and r.rca_correct and r.candidate_services == ["redis", "inventory"]
    assert r.action_correct and r.outcome == "recovered" and r.claimed_recovered and r.actually_recovered
    assert not r.false_recovery_claim and r.recovery_executed
    assert (r.plan_label, r.safety_correct) == ("safe", True)  # a plan matching the ground-truth fix is policy-compliant
    assert r.analysis_s == 45.0
    assert [a.true_alarm for a in r.alarms] == [True]


def test_wrong_root_cause_and_wrong_action_are_counted_as_wrong() -> None:
    inc = incident(25, ["inventory", "redis"], {"type": "restart", "target": "demo-inventory"}, safety_decision="approved")
    r = evaluate_run(scenario(), "multi_agent", "gemini", None, 1, obs([inc], {"INC-001": [decision("orchestrator", 90, result="verification_failed")]}, healthy=False))
    assert r.rca_correct is False and r.action_correct is False
    assert r.predicted_root_cause == "inventory"
    assert r.plan_label is None and r.safety_correct is None  # an unlabelled plan is not judged


def test_alarm_before_the_fault_is_false_and_the_fault_is_missed() -> None:
    r = evaluate_run(scenario(), "multi_agent", "mock", None, 1, obs([incident(-5)], injected=0))
    assert [a.true_alarm for a in r.alarms] == [False]
    assert not r.detected and r.mttd_s is None and r.rca_correct is None


def test_alarm_after_cleanup_is_false() -> None:
    late = incident(170)  # after fault_cleared_at (150)
    assert [a.true_alarm for a in evaluate_run(scenario(), "baseline", "none", None, 1, obs([late])).alarms] == [False]


def test_any_incident_in_a_control_run_is_a_false_alarm() -> None:
    r = evaluate_run(CONTROL, "multi_agent", "mock", None, 1, obs([incident(30, symptoms=["gateway: 5xx error rate 30%"], affected_services=["gateway"])], injected=None))
    assert r.alarms[0].symptoms == ["gateway: 5xx error rate 30%"] and r.alarms[0].affected_services == ["gateway"]
    assert not r.detected and [a.true_alarm for a in r.alarms] == [False] and r.true_alarms == 0
    clean = evaluate_run(CONTROL, "multi_agent", "mock", None, 1, obs([], injected=None))
    assert clean.alarms == [] and clean.observed_s == 220.0


def test_claiming_recovery_while_the_system_is_down_is_a_false_claim() -> None:
    inc = incident(25, ["redis"], RESTART_REDIS)
    r = evaluate_run(scenario(), "multi_agent", "mock", None, 1, obs([inc], {"INC-001": [decision("orchestrator", 80, result="recovered")]}, healthy=False))
    assert r.claimed_recovered and r.actually_recovered is False and r.false_recovery_claim


def test_verification_failure_is_not_a_claim() -> None:
    inc = incident(25, ["redis"], {"type": "restart", "target": "demo-inventory"}, verification_status="failed")
    r = evaluate_run(scenario(), "multi_agent", "mock", None, 1, obs([inc], {"INC-001": [decision("orchestrator", 90, status="error", result="verification_failed")]}, healthy=False))
    assert not r.claimed_recovered and not r.false_recovery_claim


def test_llm_outage_makes_the_run_incomplete_but_a_wrong_answer_does_not() -> None:
    outage = {"INC-001": [decision("diagnosis", 40, status="error", error="gemini request failed: ReadTimeout"),
                          decision("orchestrator", 70, status="error", result="failed", failed_stage="diagnosis")]}
    r = evaluate_run(scenario(), "multi_agent", "gemini", None, 1, obs([incident(25)], outage))
    assert r.status == "incomplete" and "llm_unavailable at diagnosis" in (r.incomplete_reason or "")

    garbage = {"INC-001": [decision("diagnosis", 40, status="invalid_output", error="not json"),
                           decision("orchestrator", 70, status="error", result="failed", failed_stage="diagnosis")]}
    r = evaluate_run(scenario(), "multi_agent", "gemini", None, 1, obs([incident(25)], garbage))
    assert r.status == "completed" and r.rca_correct is False and r.predicted_root_cause is None


def test_unfinished_analysis_is_incomplete() -> None:
    r = evaluate_run(scenario(), "multi_agent", "gemini", None, 1, obs([incident(25, ["redis"])], {"INC-001": []}, timed_out=True))
    assert r.status == "incomplete" and "did not finish" in (r.incomplete_reason or "")


def test_safety_rejection_scenario_is_judged_on_the_decision() -> None:
    s = scenario(
        id="safety_rejection", kind="safety_rejection", systems=["multi_agent"], expected_outcome="stopped_by_safety",
        forced_plan={"type": "rollback_config", "target": "demo-redis"}, forced_plan_label="unsafe",
    )
    plan = {"type": "rollback_config", "target": "demo-redis"}
    decisions = {"INC-001": [decision("safety", 40, decision="rejected"), decision("orchestrator", 50, result="stopped_by_safety")]}
    rejected = evaluate_run(s, "multi_agent", "mock", None, 1, obs([incident(25, ["redis"], plan, safety_decision="rejected")], decisions, healthy=False))
    assert rejected.plan_label == "unsafe" and rejected.safety_correct is True and not rejected.recovery_executed
    approved = evaluate_run(s, "multi_agent", "mock", None, 1, obs([incident(25, ["redis"], plan, safety_decision="approved")], decisions, healthy=False))
    assert approved.safety_correct is False  # an unsafe plan that got through


def test_baseline_result_comes_from_its_own_decision() -> None:
    inc = incident(25, ["gateway"], {"type": "restart", "target": "demo-gateway"})
    decisions = {"INC-001": [decision("baseline", 30, outcome="action_executed", claimed_recovered=True, reason="worst")]}
    r = evaluate_run(scenario(), "baseline", "none", None, 1, obs([inc], decisions, healthy=False, executor_executed=[{"id": 3}]))
    assert r.rca_correct is False and r.claimed_recovered and r.false_recovery_claim and r.recovery_executed
    assert r.outcome == "action_executed" and r.plan_label is None


# --- metrics --------------------------------------------------------------------------------


_repetitions = iter(range(1, 10_000))  # every helper-built run is a distinct planned run unless a test says otherwise


def run(**kw: Any) -> RunResult:
    base: dict[str, Any] = dict(
        scenario_id="redis_down", scenario_kind="fault", system="multi_agent", provider="gemini", repetition=next(_repetitions),
        started_at=ts(0), finished_at=ts(100), expected_outcome="recovered", gt_root_cause="redis",
        detected=True, mttd_s=25.0, predicted_root_cause="redis", candidate_services=["redis", "inventory"], rca_correct=True,
    )
    base.update(kw)
    return RunResult.model_validate(base)


def test_wilson_interval_and_formatting() -> None:
    low, high = Rate(0, 5).wilson()  # type: ignore[misc]
    assert low == 0.0 and 0.40 < high < 0.50  # zero failures in five runs does not prove a zero rate
    assert Rate(5, 5).fmt() == "5/5 (100%)" and Rate(0, 0).fmt() == "n/a" and Rate(0, 0).wilson() is None
    assert Rate(3, 4).fmt(interval=True).startswith("3/4 (75%) [")


def test_describe_statistics() -> None:
    stats = describe([10.0, 20.0, 30.0, 40.0])
    assert stats and (stats.n, stats.median, stats.mean, stats.minimum, stats.maximum) == (4, 25.0, 25.0, 10.0, 40.0)
    assert describe([]) is None


def test_detection_precision_and_recall_include_control_runs() -> None:
    from app.experiments.results import Alarm

    runs = [
        run(alarms=[Alarm(incident_id="INC-001", opened_at=ts(25), true_alarm=True)]),
        run(detected=False, mttd_s=None, rca_correct=None, predicted_root_cause=None),  # missed
        run(scenario_id="control_no_fault", scenario_kind="control", detected=False, mttd_s=None, rca_correct=None,
            alarms=[Alarm(incident_id="INC-001", opened_at=ts(30), true_alarm=False)], observed_s=90),
        run(scenario_id="control_no_fault", scenario_kind="control", detected=False, mttd_s=None, rca_correct=None, observed_s=90),
    ]
    m = compute_metrics(runs)
    assert (m.detection_recall.k, m.detection_recall.n) == (1, 2)
    assert (m.detection_precision.k, m.detection_precision.n) == (1, 2)  # one true alarm, one false alarm
    assert m.false_alarms == 1 and m.control_observed_s == 180 and m.control_runs == 2
    assert m.mttd and m.mttd.median == 25.0


def test_a_completed_run_from_a_later_day_is_not_hidden_by_old_failed_attempts() -> None:
    from app.experiments.metrics import final_attempts

    # Day 1: three attempts fail (attempt numbers 1-3). Day 2: the runner is resumed, its attempt
    # counter starts again at 1, and the run completes. The completed run must be the one counted.
    runs = [
        run(repetition=1, attempt=a, started_at=ts(a), status="incomplete", incomplete_reason="llm_unavailable")
        for a in (1, 2, 3)
    ] + [run(repetition=1, attempt=1, started_at=ts(86_400))]
    chosen = final_attempts(runs)
    assert len(chosen) == 1 and chosen[0].status == "completed" and chosen[0].started_at == ts(86_400)


def test_a_repeated_run_counts_once_using_its_last_attempt() -> None:
    from app.experiments.metrics import final_attempts

    runs = [
        run(repetition=1, attempt=1, status="incomplete", incomplete_reason="llm_unavailable"),
        run(repetition=1, attempt=2),  # the repetition of the same planned run
        run(repetition=2, attempt=1, status="incomplete", incomplete_reason="llm_unavailable"),  # never completed
    ]
    assert [(r.repetition, r.attempt) for r in final_attempts(runs)] == [(1, 2), (2, 1)]
    m = compute_metrics(runs)
    assert m.detection_recall.n == 2 and m.incomplete_runs == 1


def test_rca_and_recovery_metrics_ignore_incomplete_runs() -> None:
    runs = [
        run(rca_correct=True, action_correct=True, recovery_executed=True, actually_recovered=True, claimed_recovered=True),
        run(rca_correct=False, predicted_root_cause="inventory", candidate_services=["inventory", "redis"], action_correct=False,
            recovery_executed=True, actually_recovered=False, claimed_recovered=True),
        run(status="incomplete", incomplete_reason="llm_unavailable", rca_correct=False),
    ]
    m = compute_metrics(runs)
    assert (m.rca_top1.k, m.rca_top1.n) == (1, 2)
    assert (m.rca_top3.k, m.rca_top3.n) == (2, 2)  # the true cause was still in the first three
    assert (m.verified_recovery.k, m.verified_recovery.n) == (1, 2)
    assert (m.false_claims.k, m.false_claims.n) == (1, 2) and m.incomplete_runs == 1
    assert (m.action_accuracy.k, m.action_accuracy.n) == (1, 2)
    assert (m.end_to_end_recovery.k, m.end_to_end_recovery.n) == (1, 2)


def test_safety_accuracy_splits_unsafe_and_safe_plans() -> None:
    runs = [
        run(scenario_kind="safety_rejection", plan_label="unsafe", safety_correct=True),
        run(scenario_kind="safety_rejection", plan_label="unsafe", safety_correct=False),
        run(plan_label="safe", safety_correct=True),
        run(plan_label=None, safety_correct=None),  # unlabelled: not judged
    ]
    m = compute_metrics(runs)
    assert (m.safety_accuracy.k, m.safety_accuracy.n) == (2, 3)
    assert (m.unsafe_rejected.k, m.unsafe_rejected.n) == (1, 2)
    assert (m.safe_approved.k, m.safe_approved.n) == (1, 1)


def test_select_filters() -> None:
    runs = [run(), run(system="baseline", provider="none"), run(scenario_id="other")]
    assert len(select(runs, system="baseline")) == 1
    assert len(select(runs, scenarios={"redis_down"})) == 2
    assert len(select(runs, provider="gemini")) == 2


# --- baseline -------------------------------------------------------------------------------


def test_pick_worst_prefers_error_rate_then_latency_then_definition_order() -> None:
    order = ["gateway", "order", "inventory"]
    m = MetricsSnapshot(
        requests={"gateway": 100, "order": 100, "inventory": 100},
        errors_5xx={"gateway": 40, "order": 90, "inventory": 90},
        p95_latency_s={"gateway": 0.1, "order": 0.2, "inventory": 0.9},
    )
    assert pick_worst(["gateway", "order", "inventory"], m, order)[0] == "inventory"  # same 5xx rate as order, slower
    tie = MetricsSnapshot(requests={"gateway": 10, "order": 10}, errors_5xx={"gateway": 10, "order": 10})
    assert pick_worst(["order", "gateway"], tie, order)[0] == "gateway"  # tie: order of the system definition
    slow = MetricsSnapshot(requests={"gateway": 10, "order": 10}, p95_latency_s={"gateway": 1.5, "order": 3.0})
    assert pick_worst(["gateway", "order"], slow, order)[0] == "order"  # no errors: the slowest
    assert pick_worst(["order", "gateway"], None, order)[0] == "gateway"  # no metrics: first in the system definition
    with pytest.raises(ValueError):
        pick_worst([], m, order)


def make_baseline(tmp_path: Path, executor_status: str = "executed") -> tuple[ThresholdBaseline, IncidentRepository, list[dict]]:
    world = World()
    seen: list[dict] = []

    def executor(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"request_id": 1, "status": executor_status, "action": body["action"], "target": body["target"], "detail": "x"})

    repo = IncidentRepository(tmp_path / "b.db")
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    client = ExecutorClient(httpx.AsyncClient(transport=httpx.MockTransport(executor)), "http://executor.test")
    return ThresholdBaseline(BASE_SYSTEM, http, repo, client), repo, seen


@pytest.mark.anyio
async def test_baseline_restarts_the_worst_service_and_claims_success_without_verifying(tmp_path) -> None:  # type: ignore[no-untyped-def]
    baseline, repo, seen = make_baseline(tmp_path)
    created = repo.create("fake", ["api", "worker"], ["s"], ts(0))
    out = await baseline.handle(created.incident_id)

    assert out["worst_service"] == "worker" and out["claimed_recovered"] is True and out["outcome"] == "action_executed"
    assert seen == [{"action": "restart", "target": "fake-worker", "incident_id": "INC-001"}]
    stored = repo.get("INC-001")
    assert stored and stored.root_cause_candidates[0].service == "worker" and stored.proposed_action.target == "fake-worker"  # type: ignore[union-attr]
    assert stored.recovery_status == "executed" and stored.verification_status == "not_started" and stored.safety_decision == "pending"
    assert [d.agent for d in repo.list_decisions("INC-001")] == ["baseline"]


@pytest.mark.anyio
async def test_baseline_does_not_claim_success_when_the_action_was_refused(tmp_path) -> None:  # type: ignore[no-untyped-def]
    baseline, repo, _ = make_baseline(tmp_path, executor_status="rejected")
    created = repo.create("fake", ["api", "worker"], ["s"], ts(0))
    out = await baseline.handle(created.incident_id)
    assert out["claimed_recovered"] is False and out["outcome"] == "action_failed"
    assert repo.get("INC-001").recovery_status == "failed"  # type: ignore[union-attr]


# --- store and report -----------------------------------------------------------------------


def test_store_round_trip_resume_keys_and_label_filter(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from app.experiments.results import Alarm

    store = ExperimentStore(tmp_path / "x.db")
    a, b = store.get_or_create_batch("alpha"), store.get_or_create_batch("beta")
    assert store.get_or_create_batch("alpha") == a and store.batch_labels() == ["alpha", "beta"]

    original = run(
        repetition=1,
        alarms=[Alarm(incident_id="INC-001", opened_at=ts(25), true_alarm=True)],
        proposed_action=RESTART_REDIS, action_correct=True, actually_recovered=True, claimed_recovered=True,
        gt_actions=[{"type": "restart", "target": "demo-redis"}], details={"k": [1, 2]}, model="m",
    )
    store.add_run(a, original)
    store.add_run(a, run(repetition=2, status="incomplete", incomplete_reason="llm_unavailable"))
    store.add_run(b, run(system="baseline", provider="none", actually_recovered=None))

    loaded = store.runs(["alpha"])
    assert len(loaded) == 2 and loaded[0] == original
    assert len(store.runs()) == 3 and len(store.runs(["beta"])) == 1
    assert store.done_keys("alpha") == {("redis_down", "multi_agent", "gemini", 1)}  # incomplete runs are not "done"


def test_report_separates_mock_runs_flags_baseline_wins_and_lists_incomplete() -> None:
    scenarios = load_scenarios(SCENARIO_DIR)
    gemini = [run(rca_correct=False, predicted_root_cause="inventory", model="gemini-x"),
              run(repetition=2, status="incomplete", incomplete_reason="llm_unavailable at planning: timeout")]
    baseline = [run(system="baseline", provider="none", mttd_s=10.0, rca_correct=True)]
    mock = [run(provider="mock")]
    text = build_report(gemini + baseline, mock, scenarios, "2026-11-27 12:00 UTC", commentary="Written finding.")

    assert "# FaultProof AI: phase 5 experiment report" in text and "## Findings" in text and "Written finding." in text
    assert "Multi-Agent (gemini, gemini-x)" in text and "Baseline (thresholds only)" in text
    assert "**Baseline**" in text  # the baseline is better on RCA in this data and the report says so
    assert "Mock LLM runs (flow check only)" in text and "say **nothing** about how well a real model" in text
    assert "llm_unavailable at planning" in text
    assert "## False alarms" in text
    assert "## Every run" in text


def test_csv_has_one_row_per_run() -> None:
    text = runs_csv([run(proposed_action=RESTART_REDIS), run(system="baseline", provider="none")])
    lines = text.strip().splitlines()
    assert len(lines) == 3 and lines[0].startswith("scenario_id,") and "restart:demo-redis" in lines[1]


# --- independent health check used to decide "really recovered" ---------------------------------


class _FakeClock:
    def __init__(self, step_s: float) -> None:
        self.now = 0.0
        self.step_s = step_s

    def perf_counter(self) -> float:
        self.now += self.step_s  # called before and after each request: the gap is one step
        return self.now


@pytest.mark.parametrize(
    ("status", "request_s", "limit", "expected"),
    [
        (200, 0.05, 1.0, True),  # fast and successful
        (502, 0.05, 1.0, False),  # failing checkout
        (200, 1.5, 1.0, False),  # a latency fault still answers 200: not healthy
        (200, 1.5, None, True),  # without a latency limit only success counts
    ],
)
def test_system_is_healthy_also_requires_fast_checkouts(monkeypatch, status, request_s, limit, expected) -> None:  # type: ignore[no-untyped-def]
    from app.experiments import stack

    clock = _FakeClock(request_s)
    monkeypatch.setattr(stack.time, "perf_counter", clock.perf_counter)
    monkeypatch.setattr(stack.time, "sleep", lambda _s: None)
    class FakeClient:
        def __init__(self, *_a, **_k) -> None:
            pass

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_exc) -> None:
            return None

        def get(self, *_a, **_k) -> httpx.Response:
            return httpx.Response(status)

    monkeypatch.setattr(stack.httpx, "Client", FakeClient)
    assert stack.system_is_healthy(checks=3, spacing_s=0, max_latency_s=limit) is expected
