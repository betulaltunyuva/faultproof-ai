"""Benchmark and ablation: variants, graph RCA, run plan, honest reports. No Docker, no LLM, no phase 5 data touched."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path

import pytest
import yaml

from app.experiments.ablation import (
    VARIANT_ORDER,
    VARIANTS,
    GraphRcaBaseline,
    build_ablation,
    compare_rates,
    graph_pick,
    plan_runs,
    render_csv,
    render_markdown,
    variant_env,
    write_reports,
    write_variant_systems,
)
from app.experiments.baseline import ThresholdBaseline
from app.experiments.metrics import Rate
from app.experiments.results import Alarm, RunResult
from app.experiments.scenarios import load_scenarios
from app.tools.metrics import MetricsSnapshot
from tests.test_analysis_agents import SYSTEM

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = load_scenarios(ROOT / "experiments" / "scenarios")


# --- graph-based root cause -----------------------------------------------------------------


def test_graph_pick_follows_dependency_up_down_to_the_datastore() -> None:
    metrics = MetricsSnapshot(requests={"api": 100, "worker": 100}, errors_5xx={"api": 90, "worker": 100}, dependencies_down=[("worker", "db")])
    service, why = graph_pick(SYSTEM, ["api", "worker"], metrics)
    assert service == "db" and "dependency_up" in why  # the rule baseline would have restarted the worker


def test_graph_pick_without_a_down_dependency_takes_the_deepest_failing_service() -> None:
    metrics = MetricsSnapshot(requests={"api": 100, "worker": 100}, errors_5xx={"api": 90, "worker": 100})
    assert graph_pick(SYSTEM, ["api", "worker"], metrics)[0] == "worker"
    assert graph_pick(SYSTEM, ["api"], None)[0] == "api"


def test_graph_pick_needs_something_to_pick_from() -> None:
    with pytest.raises(ValueError):
        graph_pick(SYSTEM, [], None)


def test_the_graph_baseline_replaces_only_the_choice_of_root_cause() -> None:
    assert GraphRcaBaseline.choose is not ThresholdBaseline.choose
    for method in ("handle", "schedule", "shutdown"):
        assert getattr(GraphRcaBaseline, method) is getattr(ThresholdBaseline, method)  # same restart, same lack of verification
    metrics = MetricsSnapshot(requests={"api": 100, "worker": 100}, errors_5xx={"api": 90, "worker": 100}, dependencies_down=[("worker", "db")])
    graph = GraphRcaBaseline(SYSTEM, None, None, None)  # type: ignore[arg-type]
    rule = ThresholdBaseline(SYSTEM, None, None, None)  # type: ignore[arg-type]
    assert graph.choose(["api", "worker"], metrics)[0] == "db" and rule.choose(["api", "worker"], metrics)[0] == "worker"


# --- configuration and plan -----------------------------------------------------------------


def test_the_five_systems_add_one_thing_each() -> None:
    assert VARIANT_ORDER == ["rule_baseline", "graph_rca", "ma_no_memory", "ma_hypothesis", "full"]
    flags = {v: (VARIANTS[v].uses_llm, VARIANTS[v].hypothesis_testing, VARIANTS[v].tracing, VARIANTS[v].memory) for v in VARIANT_ORDER}
    assert flags["rule_baseline"] == flags["graph_rca"] == (False, False, False, False)
    assert flags["ma_no_memory"] == (True, False, False, False)
    assert flags["ma_hypothesis"] == (True, True, False, False)
    assert flags["full"] == (True, True, True, True)


def test_variant_systems_switch_features_and_keep_the_originals(tmp_path: Path) -> None:
    before = (ROOT / "systems" / "commerce.yaml").read_bytes()
    for vid, hypothesis, tracing in (("ma_no_memory", False, False), ("ma_hypothesis", True, False), ("full", True, True)):
        target = write_variant_systems(tmp_path / vid, ROOT / "systems", VARIANTS[vid], 1, 20)
        data = yaml.safe_load((target / "commerce.yaml").read_text(encoding="utf-8"))
        assert data["analysis"]["hypothesis_testing"] is hypothesis and ("tracing" in data) is tracing
        assert data["safety"]["max_recovery_attempts"] == 1 and data["verification"]["timeout_s"] == 20
    assert (ROOT / "systems" / "commerce.yaml").read_bytes() == before


def test_memory_is_only_switched_on_for_the_full_system(tmp_path: Path) -> None:
    assert variant_env(VARIANTS["ma_hypothesis"], tmp_path / "m.db") == {"FAULTPROOF_MEMORY": "0"}
    env = variant_env(VARIANTS["full"], tmp_path / "m.db")
    assert env["FAULTPROOF_MEMORY"] == "1" and env["FAULTPROOF_MEMORY_DB"].endswith("m.db")


def test_every_system_meets_every_scenario_in_the_same_order() -> None:
    plan = plan_runs(VARIANT_ORDER, SCENARIOS, 2)
    assert plan == plan_runs(VARIANT_ORDER, SCENARIOS, 2)  # reproducible
    fault_cells = [(r, s, v) for r, s, v in plan if s == "redis_down"]
    assert [v for r, _, v in fault_cells if r == 1] == VARIANT_ORDER
    forced = [v for _, s, v in plan if s == "safety_rejection"]
    assert forced and all(VARIANTS[v].kind == "agents" for v in forced)  # a forced plan only exists for the agents
    assert len([1 for r, s, v in plan if r == 1]) == len([1 for r, s, v in plan if r == 2])


# --- reports --------------------------------------------------------------------------------


def run(variant: str, scenario: str, rep: int, *, provider: str | None = None, recovered: bool = True, rca: bool = True, status: str = "completed",
        reason: str | None = None, attempt: int = 1, llm: dict | None = None, mttd: float = 20.0, analysis: float = 30.0) -> RunResult:
    v = VARIANTS[variant]
    return RunResult(
        scenario_id=scenario, scenario_kind="fault", system=variant, provider=provider or (("mock" if v.uses_llm else "none")), repetition=rep, attempt=attempt,
        status=status, incomplete_reason=reason, started_at=f"2026-01-0{rep}T00:00:00+00:00", finished_at=f"2026-01-0{rep}T00:05:00+00:00",
        expected_outcome="recovered", detected=True, mttd_s=mttd, analysis_s=analysis, rca_correct=rca, predicted_root_cause="x", candidate_services=["x"],
        gt_root_cause="x" if rca else "y", recovery_executed=True, claimed_recovered=True, actually_recovered=recovered,
        alarms=[Alarm(incident_id=f"INC-{rep:03d}", opened_at="2026-01-01T00:00:20+00:00", true_alarm=True)],
        details={"llm": llm} if llm else {},
    )


def synthetic() -> list[RunResult]:
    runs: list[RunResult] = []
    for rep in range(1, 7):
        runs.append(run("rule_baseline", "redis_down", rep, recovered=False, rca=False))
        runs.append(run("ma_no_memory", "redis_down", rep, recovered=True, rca=True, llm={"requests": 2, "failures": {}, "latency_avg_s": 10.0, "cost_estimate_usd": 0.001, "cache_hits": 0}))
    return runs


def test_a_clear_difference_is_called_supported_and_an_unclear_one_is_not() -> None:
    data = build_ablation(synthetic(), ["rule_baseline", "ma_no_memory"])
    group = data["groups"][0]
    verdicts = {s["metric"]: s["verdict"] for s in group["steps"]}
    assert verdicts["End-to-end recovery"].startswith("supported: ma_no_memory higher than rule_baseline")
    assert compare_rates(Rate(2, 3), Rate(1, 3), "a", "b").startswith("no supported difference")  # three runs prove nothing
    assert compare_rates(Rate(0, 0), Rate(1, 3), "a", "b") == "not comparable (no data)"


def test_mock_and_real_results_are_never_mixed() -> None:
    runs = synthetic() + [run("ma_no_memory", "redis_down", r, provider="gemini", recovered=False, rca=False) for r in range(1, 4)]
    data = build_ablation(runs, ["ma_no_memory"])
    by_provider = {g["provider"]: g for g in data["groups"]}
    assert set(by_provider) == {"mock", "gemini"} and by_provider["mock"]["real_llm"] is False
    assert by_provider["mock"]["variants"][0]["metrics"]["end_to_end_recovery"]["text"].startswith("6/6")
    assert by_provider["gemini"]["variants"][0]["metrics"]["end_to_end_recovery"]["text"].startswith("0/3")
    md = render_markdown(data)
    assert "MOCK LLM" in md and "real LLM" in md


def test_unfinished_runs_and_repeated_attempts_are_reported_not_hidden() -> None:
    runs = [
        run("ma_hypothesis", "redis_down", 1, provider="gemini", status="incomplete", reason="llm_unavailable at diagnosis: 503", attempt=1),
        run("ma_hypothesis", "redis_down", 1, provider="gemini", attempt=2),
        run("ma_hypothesis", "redis_down", 2, provider="gemini", status="incomplete", reason="llm_unavailable at diagnosis: 503"),
    ]
    summary = build_ablation(runs, ["ma_hypothesis"])["groups"][0]["variants"][0]
    assert summary["runs"] == 2 and summary["completed"] == 1 and summary["incomplete"] == 1 and summary["incomplete_rate"] == 0.5
    assert summary["failed_attempts_not_hidden"] == 1 and summary["incomplete_reasons"] == {"llm_unavailable at diagnosis: 503": 1}
    md = render_markdown(build_ablation(runs, ["ma_hypothesis"]))
    assert "Unfinished runs by reason" in md and "llm_unavailable" in md and "50%" in md


def test_times_llm_calls_and_cost_are_summarized_with_their_sample_size() -> None:
    summary = build_ablation(synthetic(), ["rule_baseline", "ma_no_memory"])["groups"][0]["variants"]
    baseline, agents = summary
    assert agents["mttd_s"] == {"n": 6, "mean": 20.0, "median": 20.0, "min": 20.0, "max": 20.0}
    assert agents["time_to_verified_recovery_s"]["median"] == 50.0 and baseline["time_to_verified_recovery_s"] is None  # nothing recovered
    assert agents["llm"]["calls_total"] == 12 and agents["llm"]["failed_calls_total"] == 0 and agents["llm"]["cost_estimate_usd_total"] == 0.006
    md = render_markdown(build_ablation(synthetic(), ["rule_baseline", "ma_no_memory"]))
    assert "| LLM calls per run (median) | no LLM | 2.0 |" in md  # a count, not a duration
    assert baseline["llm"] is None  # no model, no model cost
    no_prices = build_ablation([run("ma_no_memory", "redis_down", 1, llm={"requests": 1, "failures": {}, "latency_avg_s": 1.0, "cost_estimate_usd": None})])
    assert no_prices["groups"][0]["variants"][2]["llm"]["cost_estimate_usd_total"] is None


def test_variants_without_a_model_appear_in_every_group() -> None:
    runs = synthetic() + [run("ma_no_memory", "redis_down", 1, provider="gemini")]
    groups = build_ablation(runs, ["rule_baseline", "ma_no_memory"])["groups"]
    assert len(groups) == 2 and all(g["variants"][0]["runs"] == 6 for g in groups)  # the baseline's runs count in both comparisons


def test_csv_and_json_carry_every_run(tmp_path: Path) -> None:
    runs = synthetic()
    rows = list(csv.DictReader(io.StringIO(render_csv(runs))))
    assert len(rows) == len(runs) and {"variant", "provider", "scenario", "status", "llm_calls"} <= set(rows[0])
    paths = write_reports(runs, tmp_path, "unit", ["rule_baseline", "ma_no_memory"])
    assert [p.name for p in paths] == ["ablation_unit.md", "ablation_unit.json", "ablation_unit_runs.csv"]
    assert json.loads(paths[1].read_text(encoding="utf-8"))["groups"][0]["variants"][0]["metrics"]["end_to_end_recovery"]["n"] == 6


def test_reports_never_touch_the_phase5_files(tmp_path: Path) -> None:
    reports = ROOT / "experiments" / "reports"
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in reports.glob("phase5_*")}
    assert before
    write_reports(synthetic(), reports, "unit-test-do-not-keep", ["rule_baseline", "ma_no_memory"])
    try:
        after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in reports.glob("phase5_*")}
        assert after == before
        assert not any(p.name.startswith("phase5") for p in reports.glob("ablation_unit-test-do-not-keep*"))
    finally:
        for p in reports.glob("ablation_unit-test-do-not-keep*"):
            p.unlink()


# --- no leaking of the ground truth -----------------------------------------------------------


def test_agents_and_tools_never_see_scenarios_or_the_ground_truth() -> None:
    forbidden = re.compile(r"ground_truth|app\.experiments|experiments/scenarios|acceptable_actions|gt_root_cause")
    offenders = []
    for folder in ("agents", "tools", "llm", "memory", "chaos"):
        for path in (ROOT / "backend" / "app" / folder).glob("*.py"):
            text = path.read_text(encoding="utf-8")
            if forbidden.search(text) and not (folder == "chaos" and path.name == "catalog.py"):
                offenders.append(f"{folder}/{path.name}")
    assert offenders == [], offenders  # (the chaos catalogue reads scenario files to START faults; it never feeds an agent)


# --- dashboard API ----------------------------------------------------------------------------


def test_api_serves_only_generated_ablation_studies(tmp_path: Path) -> None:
    import httpx
    from fastapi.testclient import TestClient

    from app.adapters.system_registry import SystemRegistry
    from app.main import create_app

    app = create_app(registry=SystemRegistry({}), http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))))
    app.state.reports_dir = tmp_path
    with TestClient(app) as client:
        assert client.get("/api/experiments/ablation").json() == []  # nothing has been run: nothing is invented
        assert client.get("/api/experiments/ablation/mock").status_code == 404
        write_reports(synthetic(), tmp_path, "mock", ["rule_baseline", "ma_no_memory"])
        assert client.get("/api/experiments/ablation").json() == ["mock"]
        body = client.get("/api/experiments/ablation/mock").json()
        assert body["groups"][0]["variants"][0]["variant"] == "rule_baseline"
        assert client.get("/api/experiments/ablation/..%2Fsecret").status_code in (404, 422)
        assert client.get("/api/experiments/ablation/.hidden").status_code == 422
        (tmp_path / "ablation_broken.json").write_text("{not json", encoding="utf-8")
        assert client.get("/api/experiments/ablation/broken").status_code == 500
