"""Predictive Failure Detection (Feature 13): synthetic time series, mock Prometheus, temp SQLite. No Docker, no model.

These are SYNTHETIC checks of the logic: they say nothing about the real-world accuracy of the predictions (that is for the final benchmark).
"""

from __future__ import annotations

import math
import random
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.monitoring_agent import MonitoringAgent
from app.agents.safety_agent import SafetyAgent
from app.database.incidents import IncidentRepository
from app.database.outcomes import OutcomeStore
from app.predictive import PredictiveMonitor, PredictiveStore
from app.predictive.assess import assess_system
from app.predictive.crosssystem import incident_view, shareable_precursors
from app.predictive.metrics import build_catalog, threshold_for
from app.predictive.model import Point, Series
from app.predictive.signals import analyze_series
from app.reliability.runtime import DEPS
from app.schemas.incident import IncidentRecord, ProposedAction, RootCauseCandidate
from app.tools.prometheus import PrometheusClient, PrometheusError

pytestmark = pytest.mark.anyio
REPO = Path(__file__).resolve().parents[2]
REGISTRY = SystemRegistry.from_directory(REPO / "systems")
LIVE_COMMERCE = REGISTRY.get("commerce-demo")
# These tests were written for the 15 s resolution. The live commerce definition now samples every 5 s (a memory leak fills a container within 1-2 minutes);
# the numbers the tests assume are pinned here, and test_realistic_faults.py checks the live definition against a leak.
COMMERCE = LIVE_COMMERCE and LIVE_COMMERCE.model_copy(update={"predictive": LIVE_COMMERCE.predictive.model_copy(update={
    "interval_s": 15.0, "lookback_s": 900.0, "step_s": 15.0, "min_samples": 12, "warmup_s": 60.0, "transient_s": 45.0, "horizons_min": [5.0, 15.0, 30.0], "extra_metrics": []})})
FP = REGISTRY.get("file-processing-demo")
assert COMMERCE is not None and FP is not None and COMMERCE.predictive and FP.predictive
CFG = COMMERCE.predictive
STEP = CFG.step_s
N = int(CFG.lookback_s / STEP) + 1  # 61 samples = 15 min
NOW = 1_800_000_000.0


def times(now: float, n: int = N, step: float = STEP) -> list[float]:
    return [now - (n - 1 - i) * step for i in range(n)]


def flat(level: float, n: int = N, noise: float = 0.0) -> list[float]:
    r = random.Random(3)
    return [level + r.uniform(-noise, noise) for _ in range(n)]


def ramp(start: float, end: float, flat_first: int = 30, n: int = N, noise: float = 0.0) -> list[float]:
    r = random.Random(5)
    out = []
    for i in range(n):
        base = start if i < flat_first else start + (end - start) * (i - flat_first + 1) / (n - flat_first)
        out.append(base + r.uniform(-noise, noise))
    return out


def mk(system, service: str, metric: str, values: list[float], now: float = NOW, step: float = STEP) -> Series:  # type: ignore[no-untyped-def]
    spec = next(s for s in build_catalog(system, system.predictive) if s.name == metric and (not s.services or service in s.services))
    return Series(service=service, metric=metric, unit=spec.unit, direction=spec.direction, threshold=threshold_for(system, spec, service),
                  points=[Point(t=t, v=v) for t, v in zip(times(now, len(values), step), values)])


def healthy_commerce(now: float = NOW) -> list[Series]:
    out = []
    for svc in ("gateway", "order", "inventory"):
        out += [mk(COMMERCE, svc, "p95_latency", flat(0.1, noise=0.005), now), mk(COMMERCE, svc, "error_rate", flat(0.0), now), mk(COMMERCE, svc, "throughput", flat(10, noise=0.5), now)]
    return out


def judge(series: list[Series], system=COMMERCE, now: float = NOW, open_services: set[str] | None = None):  # type: ignore[no-untyped-def]
    return assess_system(system, series, system.predictive, now, open_services)


def replace(series: list[Series], new: Series) -> list[Series]:
    return [s for s in series if not (s.service == new.service and s.metric == new.metric)] + [new]


@pytest.fixture
def store(tmp_path: Path) -> PredictiveStore:
    return PredictiveStore(tmp_path / "p.db")


def make_monitor(store: PredictiveStore, state: dict[str, Any], system=COMMERCE) -> PredictiveMonitor:  # type: ignore[no-untyped-def]
    """A monitor whose 'Prometheus' is a function of the evaluation time (the series are regenerated at every cycle, like a real range query)."""

    async def collector(now: float):  # type: ignore[no-untyped-def]
        return state["gen"](now), {}

    return PredictiveMonitor(system, store, collector=collector)


async def run_cycles(mon: PredictiveMonitor, start: float, count: int, open_incidents: dict[str, str] | None = None) -> float:
    now = start
    for _ in range(count):
        await mon.cycle(now, open_incidents)
        now += STEP
    return now


def rising_latency(now: float) -> list[Series]:
    return replace(healthy_commerce(now), mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.8, noise=0.004), now))


# --- 1-7: the trend detection on single metrics --------------------------------------------------------------------------------------------


def test_1_a_healthy_stable_service_has_low_risk_and_no_forecast() -> None:
    a = judge(healthy_commerce())
    assert {s.level for s in a.services if s.service != "redis"} == {"LOW"}
    assert all(not sig.degrading and sig.forecast is None for s in a.services for sig in s.signals)


def test_2_steadily_rising_latency_is_detected_with_a_forecast() -> None:
    a = judge(rising_latency(NOW))
    order = a.service("order")
    assert order is not None and order.level in ("MEDIUM", "HIGH") and order.kind == "rising_latency"
    sig = next(s for s in order.signals if s.metric == "p95_latency")
    assert sig.degrading and sig.trend and sig.trend.slope_per_min > 0 and sig.onset_t is not None
    assert sig.forecast is not None and any(p.may_reach_threshold for p in sig.forecast.projections if p.supported)
    assert a.service("gateway").level == "LOW"  # the others are not dragged along


def test_3_rising_error_rate_is_detected_and_approaches_the_slo() -> None:
    a = judge(replace(healthy_commerce(), mk(COMMERCE, "inventory", "error_rate", ramp(0.0, 0.04), NOW)))  # SLO allows 5 %
    inv = a.service("inventory")
    assert inv.level in ("MEDIUM", "HIGH") and inv.kind == "rising_error_rate"
    assert inv.slo_risk and inv.slo_risk["approaching"] and "not a recorded breach" in inv.slo_risk["items"][0]["note"]


def test_4_a_growing_queue_and_a_falling_worker_rate_are_judged_together() -> None:
    s = [mk(FP, "worker", "queue_depth", ramp(1, 60), NOW), mk(FP, "worker", "backlog_growth", ramp(0, 8), NOW), mk(FP, "worker", "job_throughput", ramp(1.0, 0.3), NOW),
         mk(FP, "worker", "heartbeat_age", flat(1.0, noise=0.2), NOW)]
    a = judge(s, FP)
    assert a.service("worker").level in ("MEDIUM", "HIGH")
    g = next(g for g in a.groups if g.kind == "queue_worker")
    assert g.corroborated and "slower consumption" in g.summary


def test_5_a_growing_queue_while_the_worker_keeps_pace_is_not_called_a_worker_problem() -> None:
    s = [mk(FP, "worker", "queue_depth", ramp(1, 60), NOW), mk(FP, "worker", "job_throughput", flat(1.0, noise=0.03), NOW)]
    a = judge(s, FP)
    g = next(g for g in a.groups if g.kind == "queue_worker")
    assert not g.corroborated and "burst" in g.summary


def test_6_a_short_burst_is_not_a_trend() -> None:
    v = flat(0.1, noise=0.003)
    v[-2:] = [0.9, 0.95]  # 30 s < transient_s
    sig = analyze_series(mk(COMMERCE, "order", "p95_latency", v), CFG, NOW, "p95", "rising_latency", 0.02, 0.05)
    assert sig.transient and not sig.degrading and sig.risk == "LOW"
    assert any("burst" in r for r in sig.reasons)


def test_7_steadily_growing_memory_is_detected_when_the_service_exports_it() -> None:
    a = judge(replace(healthy_commerce(), mk(COMMERCE, "order", "memory", ramp(200e6, 380e6), NOW)))
    sig = next(s for s in a.service("order").signals if s.metric == "memory")
    assert sig.degrading and sig.kind == "memory_growth" and sig.threshold is None and sig.proximity is None
    assert any("no limit defined" in f.note for f in sig.factors)  # judged on trend/baseline only, and it says so


def test_repeated_short_degradations_are_reported_as_intermittent() -> None:
    v = flat(0.1, noise=0.003)
    for start in (8, 22, 36, 50):
        v[start:start + 2] = [0.9, 0.9]
    sig = analyze_series(mk(COMMERCE, "order", "p95_latency", v), CFG, NOW, "p95", "rising_latency", 0.02, 0.05)
    assert sig.repeated_blips >= 3 and sig.kind == "intermittent_degradation" and sig.degrading


# --- 8-9, 22: missing / stale / insufficient data --------------------------------------------------------------------------------------------


def test_8_missing_metrics_are_unknown_never_an_anomaly() -> None:
    a = judge([mk(COMMERCE, "gateway", "p95_latency", flat(0.1))])
    assert a.service("order").level == "UNKNOWN" and "Insufficient data" in a.service("order").summary
    empty = Series(service="gateway", metric="memory", unit="bytes", note="no samples returned (not exported or not yet scraped)")
    sig = analyze_series(empty, CFG, NOW, "Memory", "memory_growth")
    assert sig.quality.state == "missing" and sig.risk == "UNKNOWN" and not sig.degrading and sig.missing


def test_9_stale_prometheus_data_is_not_judged() -> None:
    old = NOW - 400
    a = judge(replace(healthy_commerce(), mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.9), old)), now=NOW)
    sig = next(s for s in a.service("order").signals if s.metric == "p95_latency")
    assert sig.quality.state == "stale" and sig.risk == "UNKNOWN" and sig.forecast is None and not sig.degrading


def test_22_insufficient_data_gives_no_judgement_and_no_forecast() -> None:
    sig = analyze_series(mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.9, flat_first=2, n=8)), CFG, NOW, "p95", "rising_latency")
    assert sig.quality.state == "insufficient" and sig.risk == "UNKNOWN" and sig.forecast is None and sig.trend is None


def test_a_gap_in_the_data_is_not_interpolated_and_a_restart_gets_a_warm_up() -> None:
    s = mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.9))
    holed = Series(**{**s.model_dump(), "points": [p for i, p in enumerate(s.points) if not 20 <= i < 50]})  # 7.5 min gap
    sig = analyze_series(holed, CFG, NOW, "p95", "rising_latency")
    assert sig.quality.state in ("insufficient", "warming_up") and sig.risk == "UNKNOWN"
    fresh = Series(**{**s.model_dump(), "points": s.points[-3:]})  # the series began 30 s ago
    assert analyze_series(fresh, CFG, NOW, "p95", "rising_latency").quality.state == "warming_up"


# --- 20-21: forecasting ---------------------------------------------------------------------------------------------------------------------


def test_20_horizons_follow_the_history_and_the_values_follow_the_trend() -> None:
    v = [0.1 + 0.002 * i for i in range(N)]  # exact line: 0.002 per 15 s = 0.008/min
    sig = analyze_series(mk(COMMERCE, "order", "p95_latency", v), CFG, NOW, "p95", "rising_latency", 0.02, 0.05)
    f = sig.forecast
    assert f is not None and f.made_at == NOW
    by = {p.horizon_min: p for p in f.projections}
    assert by[5].supported and by[15].supported
    assert by[5].value == pytest.approx(v[-1] + 0.008 * 5, rel=0.02)
    assert by[15].value == pytest.approx(v[-1] + 0.008 * 15, rel=0.02)
    assert not by[30].supported and "does not support" in by[30].reason  # 30 min ahead from ~10 min of fitted history
    assert any("not a failure time" in lim for lim in f.limits)


def test_a_non_linear_trend_states_the_limit_of_the_straight_line() -> None:
    v = [0.1 + 0.00035 * i * i / 3 for i in range(N)]  # accelerating
    sig = analyze_series(mk(COMMERCE, "order", "p95_latency", v), CFG, NOW, "p95", "rising_latency", 0.02, 0.05)
    assert sig.trend and not sig.trend.linear and sig.forecast
    assert any("not linear" in lim for lim in sig.forecast.limits)


def test_21_samples_from_the_future_never_enter_the_judgement() -> None:
    base = mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.5))
    future = [Point(t=NOW + 15 * (i + 1), v=50.0 + i) for i in range(10)]
    polluted = Series(**{**base.model_dump(), "points": [*base.points, *future]})
    a = analyze_series(base, CFG, NOW, "p95", "rising_latency", 0.02, 0.05)
    b = analyze_series(polluted, CFG, NOW, "p95", "rising_latency", 0.02, 0.05)
    assert b.quality.future_points_ignored == 10
    assert (a.current, a.trend, a.forecast) == (b.current, b.trend, b.forecast)


# --- 10-13, 15: false-positive reduction and the lifecycle ----------------------------------------------------------------------------------


async def test_10_one_measurement_never_raises_an_alarm(store: PredictiveStore) -> None:
    def gen(now: float) -> list[Series]:
        v = flat(0.1, noise=0.003)
        if now == NOW + 4 * STEP:
            v[-1] = 5.0  # a single wild sample
        return replace(healthy_commerce(now), mk(COMMERCE, "order", "p95_latency", v, now))

    mon = make_monitor(store, {"gen": gen})
    await run_cycles(mon, NOW, 8)
    assert store.list("commerce-demo") == []


async def test_a_trend_needs_the_confirmation_window_and_then_exists_once(store: PredictiveStore) -> None:
    mon = make_monitor(store, {"gen": rising_latency})
    await run_cycles(mon, NOW, CFG.confirm_cycles - 1)
    assert store.list("commerce-demo") == []  # not yet: confirm_cycles evaluations are needed
    await mon.cycle(NOW + (CFG.confirm_cycles - 1) * STEP)
    ws = store.list("commerce-demo")
    assert len(ws) == 1 and ws[0]["status"] == "PREDICTIVE_WARNING" and ws[0]["service_id"] == "order" and ws[0]["metric"] == "p95_latency"
    assert ws[0]["horizon_s"] > 0 and ws[0]["evidence"]["signal"]["risk_index_note"].startswith("heuristic") and ws[0]["metrics_used"]
    assert ws[0]["outcome"] == "pending" and ws[0]["linked_incident_id"] is None


async def test_11_the_same_condition_is_one_warning_not_many(store: PredictiveStore) -> None:
    mon = make_monitor(store, {"gen": rising_latency})
    await run_cycles(mon, NOW, 12)
    ws = store.list("commerce-demo")
    assert len(ws) == 1 and ws[0]["updates"] >= 1 and ws[0]["cycles_seen"] >= 5
    assert [e["kind"] for e in store.events(ws[0]["warning_id"])].count("created") == 1


async def test_13_a_warning_closes_with_hysteresis_and_keeps_its_history(store: PredictiveStore) -> None:
    state = {"gen": rising_latency}
    mon = make_monitor(store, state)
    t = await run_cycles(mon, NOW, 5)
    state["gen"] = lambda now: healthy_commerce(now)
    t = await run_cycles(mon, t, CFG.clear_cycles - 1)
    assert store.list("commerce-demo")[0]["status"] in ("PREDICTIVE_WARNING", "CONFIRMED_ANOMALY")  # not closed after fewer than clear_cycles
    await run_cycles(mon, t, 1)
    w = store.list("commerce-demo")[0]
    assert w["status"] == "RESOLVED_WARNING" and w["closed_at"] and "hysteresis" in w["status_reason"]
    kinds = [e["kind"] for e in store.events(w["warning_id"])]
    assert kinds[0] == "created" and kinds[-1] == "resolved"  # nothing was deleted


async def test_12_cooldown_suppresses_a_returning_signal_unless_it_is_worse(store: PredictiveStore) -> None:
    state: dict[str, Any] = {"gen": rising_latency}
    mon = make_monitor(store, state)
    t = await run_cycles(mon, NOW, 4)
    state["gen"] = lambda now: healthy_commerce(now)
    t = await run_cycles(mon, t, CFG.clear_cycles)
    first = store.list("commerce-demo")[0]
    assert first["status"] == "RESOLVED_WARNING"
    state["gen"] = rising_latency
    t = await run_cycles(mon, t, CFG.confirm_cycles + 2)  # inside the cooldown
    assert len(store.list("commerce-demo")) == 1
    assert store.get(first["warning_id"])["suppressed"] >= 1
    assert any(e["kind"] == "suppressed" for e in store.events(first["warning_id"]))
    t += CFG.cooldown_s
    await run_cycles(mon, t, CFG.confirm_cycles)  # after the cooldown a new warning may exist
    assert len(store.list("commerce-demo")) == 2


async def test_cooldown_does_not_hide_a_clearly_worse_signal(store: PredictiveStore) -> None:
    state: dict[str, Any] = {"gen": rising_latency}
    mon = make_monitor(store, state)
    t = await run_cycles(mon, NOW, 4)
    state["gen"] = lambda now: healthy_commerce(now)
    t = await run_cycles(mon, t, CFG.clear_cycles)
    first = store.list("commerce-demo")[0]
    assert first["peak_level"] == "MEDIUM"  # this one never got worse than MEDIUM
    state["gen"] = lambda now: replace(healthy_commerce(now), mk(COMMERCE, "order", "p95_latency", ramp(0.1, 2.5), now))  # already far past the 1 s limit
    await run_cycles(mon, t, CFG.confirm_cycles)
    ws = store.list("commerce-demo")
    assert len(ws) == 2 and ws[0]["risk_level"] == "HIGH" and ws[0]["status"] == "CONFIRMED_ANOMALY"  # observed breach, still not an incident


async def test_15_a_warning_that_does_not_materialize_is_unconfirmed_and_a_missing_measurement_is_not_evaluable(store: PredictiveStore, tmp_path: Path) -> None:
    mon = make_monitor(store, {"gen": rising_latency})
    await run_cycles(mon, NOW, 4)
    w = store.list("commerce-demo")[0]
    mon.manager.finalize("commerce-demo", w["expires_ts"] + 1)
    done = store.get(w["warning_id"])
    assert done["status"] == "EXPIRED" and done["outcome"] == "not_materialized" and "not proof" in done["outcome_reason"]
    # same story, but the data disappears: the outcome cannot be judged and is NOT counted as a false alarm
    store2 = PredictiveStore(tmp_path / "q.db")
    state: dict[str, Any] = {"gen": rising_latency}
    mon2 = make_monitor(store2, state)
    t = await run_cycles(mon2, NOW, 4)
    state["gen"] = lambda now: []
    await run_cycles(mon2, t, 6)
    w2 = store2.list("commerce-demo")[0]
    assert w2["status"] == "UNKNOWN"  # neither confirmed nor resolved
    mon2.manager.finalize("commerce-demo", w2["expires_ts"] + 1)
    out = store2.get(w2["warning_id"])
    assert out["outcome"] == "not_evaluable" and out["status"] == "EXPIRED"
    assert store2.summary()["by_outcome"] == {"not_evaluable": 1}


async def test_a_warning_never_opens_for_a_service_that_already_has_an_incident(store: PredictiveStore) -> None:
    mon = make_monitor(store, {"gen": rising_latency})
    await run_cycles(mon, NOW, 6, open_incidents={"order": "INC-001"})
    assert store.list("commerce-demo") == []


# --- 14: warning -> incident ---------------------------------------------------------------------------------------------------------------


async def test_14_a_warning_that_becomes_an_incident_is_linked_not_rewritten(store: PredictiveStore, tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "p.db")
    mon = make_monitor(store, {"gen": rising_latency})
    t = await run_cycles(mon, NOW, 5)
    w = store.list("commerce-demo")[0]
    inc = repo.create("commerce-demo", ["order", "gateway"], ["order: p95 latency 1.20s"], "2026-01-01T00:00:00.000+00:00")
    assert mon.link_incident(inc.incident_id, ["order", "gateway"], t) == [w["warning_id"]]
    linked = store.get(w["warning_id"])
    assert linked["status"] == "ACTUAL_INCIDENT" and linked["linked_incident_id"] == inc.incident_id and linked["outcome"] == "materialized" and linked["link_relation"] == "direct"
    assert [e["kind"] for e in store.events(w["warning_id"])][-1] == "linked_incident" and linked["evidence"]["signal"]["reasons"]  # history kept
    assert repo.get(inc.incident_id).affected_services == ["order", "gateway"]  # the incident is the unchanged record of the real failure
    assert mon.link_incident("INC-777", ["redis"], t) == []  # an unrelated incident leaves it alone
    assert store.get(w["warning_id"])["linked_incident_id"] == inc.incident_id
    view = incident_view(store, IncidentRecord(incident_id=inc.incident_id, system_id="commerce-demo", affected_services=["order"], detected_at="t", updated_at="t",
                                                root_cause_candidates=[RootCauseCandidate(service="order", reason="r")]))
    assert view["warnings"][0]["warning_id"] == w["warning_id"] and "order" in view["rca_alignment"]["agree"] and "not evidence" in view["rca_alignment"]["note"]


async def test_an_incident_on_a_dependent_service_links_through_the_predicted_impact(store: PredictiveStore) -> None:
    s = replace(healthy_commerce(), mk(COMMERCE, "inventory", "p95_latency", ramp(0.1, 0.8), NOW))
    mon = make_monitor(store, {"gen": lambda now: replace(healthy_commerce(now), mk(COMMERCE, "inventory", "p95_latency", ramp(0.1, 0.8), now))})
    t = await run_cycles(mon, NOW, 5)
    w = store.list("commerce-demo")[0]
    assert "gateway" in w["evidence"]["possible_impact"] and s
    assert mon.link_incident("INC-002", ["gateway"], t) == [w["warning_id"]]
    assert store.get(w["warning_id"])["link_relation"] == "dependency_impact"


# --- 16-19: several services -------------------------------------------------------------------------------------------------------------------


def test_16_a_dependency_that_deviates_first_is_a_possible_origin_not_a_confirmed_one() -> None:
    s = healthy_commerce()
    s = replace(s, mk(COMMERCE, "inventory", "p95_latency", ramp(0.1, 0.8, flat_first=20), NOW))  # starts first
    s = replace(s, mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.8, flat_first=36), NOW))
    a = judge(s)
    g = next(g for g in a.groups if g.kind == "dependency_propagation")
    assert g.origin_candidates == ["inventory"] and "Not confirmed" in g.summary and g.corroborated
    assert "gateway" in a.service("inventory").possible_dependency_impact  # a prediction, kept apart from the measured state
    assert a.service("gateway").level == "LOW"  # the predicted chain is not recorded as a failure


def test_16b_the_wrong_order_is_only_a_correlation() -> None:
    s = healthy_commerce()
    s = replace(s, mk(COMMERCE, "inventory", "p95_latency", ramp(0.1, 0.8, flat_first=40), NOW))
    s = replace(s, mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.8, flat_first=20), NOW))  # the dependent moved first
    a = judge(s)
    assert any(g.kind == "correlation_only" for g in a.groups) and not any(g.kind == "dependency_propagation" for g in a.groups)


def test_17_two_unrelated_early_warnings_are_independent_evidence() -> None:
    s = [mk(FP, "worker", "p95_latency", ramp(0.05, 0.4), NOW), mk(FP, "result", "p95_latency", ramp(0.03, 0.2), NOW)]
    a = judge(s, FP)
    assert {"worker", "result"} <= {x.service for x in a.services if x.level in ("MEDIUM", "HIGH")}
    g = next(g for g in a.groups if g.kind == "multiple_independent")
    assert set(g.services) >= {"worker", "result"} and g.corroborated


def test_the_same_metric_in_several_services_is_flagged_without_a_causal_claim() -> None:
    s = healthy_commerce()
    for svc in ("order", "gateway"):
        s = replace(s, mk(COMMERCE, svc, "p95_latency", ramp(0.1, 0.7), NOW))
    g = next(g for g in judge(s).groups if g.kind == "same_metric_multiple_services")
    assert g.metrics == ["p95_latency"] and "does not say which" in g.summary


def test_two_views_of_the_same_evidence_are_not_independent() -> None:
    s = healthy_commerce()
    s = replace(s, mk(COMMERCE, "order", "error_rate", ramp(0.0, 0.04), NOW))
    s = replace(s, mk(COMMERCE, "order", "slo_burn", ramp(0.0, 0.8), NOW))  # the same errors, as budget burn
    assert "independent evidence" not in judge(s).service("order").summary


def test_19_slo_risk_names_the_limit_and_says_it_is_an_expectation() -> None:
    a = judge(replace(healthy_commerce(), mk(COMMERCE, "gateway", "slo_burn", ramp(0.0, 0.9), NOW)))
    r = a.service("gateway").slo_risk
    assert r and r["approaching"] and r["items"][0]["limit"] == 1.0


# --- 23-24, 26: safety and reliability ------------------------------------------------------------------------------------------------------------


def test_23_the_predictive_code_has_no_way_to_start_a_recovery() -> None:
    src = "\n".join(p.read_text(encoding="utf-8") for p in (REPO / "backend/app/predictive").glob("*.py")).replace("rollback_config", "")
    for forbidden in ("executor_client", "ExecutorClient", "recovery_agent", "RecoveryAgent", "orchestrator", "docker", ".restart(", "rollback", "ActionGate", "SafetyAgent"):
        assert forbidden not in src, forbidden
    assert "No automatic action" in src


async def test_23b_a_high_risk_warning_creates_no_incident_and_issues_no_write_request(store: PredictiveStore, tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "prom.test":
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": []}})
        return httpx.Response(200)

    repo = IncidentRepository(tmp_path / "p.db")
    system = COMMERCE.model_copy(update={"prometheus_url": "http://prom.test"})
    agent = MonitoringAgent(system, httpx.AsyncClient(transport=httpx.MockTransport(handler)), repo, predictive_store=store)
    assert agent.predictive is not None
    gen = {"gen": lambda now: replace(healthy_commerce(now), mk(COMMERCE, "order", "p95_latency", ramp(0.1, 2.5), now))}
    agent.predictive._collector = make_monitor(store, gen)._collector
    t = NOW
    for _ in range(5):
        await agent.predictive.cycle(t, agent._open_incident_map())
        t += STEP
    ws = store.list("commerce-demo")
    assert ws and ws[0]["risk_level"] == "HIGH"
    assert repo.list("commerce-demo") == [] and repo.get_open("commerce-demo") is None  # a warning is not an incident
    assert all(r.method == "GET" for r in seen)  # read-only
    assert "health_recheck" in store.get(ws[0]["warning_id"])["evidence"]  # the extra read-only measurement was made


async def test_24_safety_still_refuses_an_action_that_rests_on_a_prediction() -> None:
    class NoExecutor:  # only the read-only container lookup may be asked; there is no way to restart anything through it
        async def container_info(self, name: str) -> Any:
            return type("Info", (), {"exists": True, "managed": True})()

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the executor must not be used: {name}")

    inc = IncidentRecord(incident_id="INC-001", system_id="commerce-demo", affected_services=["order"], detected_at="t", updated_at="t",
                         proposed_action=ProposedAction(type="restart", target="demo-order", rationale="a predictive warning says order may degrade"))
    verdict = await SafetyAgent(COMMERCE, NoExecutor()).review(inc, 0)  # type: ignore[arg-type]
    assert not verdict.approved  # no root-cause evidence: an early warning is not that


async def test_26_when_prometheus_is_unreachable_nothing_is_judged_and_no_warning_is_closed(store: PredictiveStore) -> None:
    mon = make_monitor(store, {"gen": rising_latency})
    t = await run_cycles(mon, NOW, 5)
    wid = store.list("commerce-demo")[0]["warning_id"]

    async def broken(now: float):  # type: ignore[no-untyped-def]
        raise PrometheusError("prometheus circuit breaker is open (last successful read: never)")

    mon._collector = broken
    a = await mon.cycle(t)
    assert a.unavailable and all(s.level == "UNKNOWN" for s in a.services)
    await run_cycles(mon, t + STEP, 8)
    assert store.get(wid)["status"] == "UNKNOWN"  # not RESOLVED: no data is not 'all clear'
    for _ in range(4):  # the real client honours the shared circuit breaker of the self-recovery layer
        DEPS.failure("prometheus", "ReadTimeout")
    prom = PrometheusClient(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))), "http://prom.test")
    with pytest.raises(PrometheusError, match="circuit breaker"):
        await prom.query_range("up", 0, 1, 15)


async def test_the_range_query_keeps_timestamps_and_drops_nan() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/query_range") and 'system="commerce-demo"' in request.url.params["query"]
        body = {"status": "success", "data": {"resultType": "matrix", "result": [{"metric": {"service": "order"}, "values": [[100, "0.1"], [115, "NaN"], [130, "0.3"]]}]}}
        return httpx.Response(200, json=body)

    prom = PrometheusClient.for_system(httpx.AsyncClient(transport=httpx.MockTransport(handler)), COMMERCE)
    rows = await prom.query_range("sum by (service) (rate(http_requests_total[30s]))", 0, 200, 15)
    assert rows == [({"service": "order"}, [(100.0, 0.1), (130.0, 0.3)])]


# --- 25: cross-system intelligence ----------------------------------------------------------------------------------------------------------------


async def test_25_only_verified_policy_compliant_precursors_are_shareable(tmp_path: Path) -> None:
    from app.agents.adaptive import RecoveryOutcome

    db = tmp_path / "x.db"
    store, repo, outcomes = PredictiveStore(db), IncidentRepository(db), OutcomeStore(db)
    mon = make_monitor(store, {"gen": rising_latency})
    t = await run_cycles(mon, NOW, 5)
    inc = repo.create("commerce-demo", ["order"], ["s"], "2026-01-01T00:00:00.000+00:00")
    mon.link_incident(inc.incident_id, ["order"], t)
    systems = {s.system_id: s for s in REGISTRY.all()}
    assert shareable_precursors(store, systems, outcomes, repo) == []  # the incident has no verified recovery yet
    outcomes.save(RecoveryOutcome(outcome_id="OUT-1", incident_id=inc.incident_id, system_id="commerce-demo", round=1, result="success", trusted=True))
    shared = shareable_precursors(store, systems, outcomes, repo)
    assert len(shared) == 1 and shared[0]["kind"] == "rising_latency" and shared[0]["metric_family"] == "latency"
    assert "order" not in str({k: v for k, v in shared[0].items() if k != "note"}) and "reasons" not in shared[0]  # abstract: no service names, no text
    closed = {**systems, "commerce-demo": COMMERCE.model_copy(update={"cross_system": COMMERCE.cross_system.model_copy(update={"share_outcomes": False})})}
    assert shareable_precursors(store, closed, outcomes, repo) == []  # the system's own policy is respected
    outcomes.save(RecoveryOutcome(outcome_id="OUT-1", incident_id=inc.incident_id, system_id="commerce-demo", round=1, result="success", trusted=False))
    assert shareable_precursors(store, systems, outcomes, repo) == []  # an unverified outcome is never a basis


# --- regression of the existing monitoring ----------------------------------------------------------------------------------------------------------


async def test_a_system_without_the_section_is_unaffected(tmp_path: Path) -> None:
    system = COMMERCE.model_copy(update={"predictive": None})
    agent = MonitoringAgent(system, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))), IncidentRepository(tmp_path / "a.db"))
    assert agent.predictive is None
    await agent.predictive_cycle()  # a no-op
    with pytest.raises(ValueError):
        PredictiveMonitor(system, tmp_path / "a.db")


def test_the_default_is_off_and_the_numbers_are_configurable() -> None:
    from app.schemas.system import PredictiveConfig

    assert PredictiveConfig().enabled is False
    tight = CFG.model_copy(update={"min_samples": 40})
    sig = analyze_series(mk(COMMERCE, "order", "p95_latency", ramp(0.1, 0.9, n=30)), tight, NOW, "p95", "rising_latency")
    assert sig.quality.state == "insufficient"
    assert math.isfinite(CFG.step_s) and CFG.horizons_min == [5, 15, 30]


# --- the HTTP API (read-only) -------------------------------------------------------------------------------------------------------------------


def test_the_api_reports_live_risk_history_and_incident_links(tmp_path: Path) -> None:
    import time

    from fastapi.testclient import TestClient

    from app.main import create_app

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path.endswith("/query_range"):
            q = request.url.params["query"]
            end = float(request.url.params["end"])
            ts = [end - (60 - i) * 15 for i in range(61)]
            if "histogram_quantile" in q:
                vals = ramp(0.1, 0.8, noise=0.004)
                rows = [{"metric": {"service": "order"}, "values": [[t, str(v)] for t, v in zip(ts, vals)]}]
            else:
                rows = []
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": rows}})
        return httpx.Response(200, json={})

    repo = IncidentRepository(tmp_path / "api.db")
    plain = COMMERCE.model_copy(update={"system_id": "plain", "predictive": None})
    app = create_app(registry=SystemRegistry({"commerce-demo": COMMERCE, "plain": plain}), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), incidents=repo)
    with TestClient(app) as client:
        assert client.get("/api/systems/plain/predictive").json() == {"system_id": "plain", "configured": False}
        assert client.get("/api/systems/nope/predictive").status_code == 404
        live = client.get("/api/systems/commerce-demo/predictive").json()
        by = {s["service"]: s for s in live["assessment"]["services"]}
        assert live["configured"] and live["available"] and by["order"]["level"] in ("MEDIUM", "HIGH")
        assert by["gateway"]["level"] == "UNKNOWN" and "Insufficient data" in by["gateway"]["summary"]  # nothing measured for it: no invented value
        assert "not a probability" in live["disclaimer"]
        series = client.get("/api/systems/commerce-demo/predictive/series?minutes=15").json()
        order = next(s for s in series["series"] if s["service"] == "order" and s["metric"] == "p95_latency")
        assert len(order["points"]) == 61 and order["points"][-1][0] <= series["now"]
        # stored history
        store = app.state.predictive_store
        mon = make_monitor(store, {"gen": rising_latency})
        t0 = time.time()
        for i in range(4):
            import asyncio

            asyncio.run(mon.cycle(t0 + i * STEP))
        ws = client.get("/api/systems/commerce-demo/predictive/warnings").json()
        assert len(ws) == 1 and ws[0]["status"] == "PREDICTIVE_WARNING"
        one = client.get(f"/api/predictive/warnings/{ws[0]['warning_id']}").json()
        assert one["events"][0]["kind"] == "created" and client.get("/api/predictive/warnings/PW-999").status_code == 404
        s = client.get("/api/predictive/summary").json()
        assert s["by_status"] == {"PREDICTIVE_WARNING": 1} and "accuracy" in s["note"]
        inc = repo.create("commerce-demo", ["order"], ["x"], "2026-01-01T00:00:00.000+00:00")
        mon.link_incident(inc.incident_id, ["order"], t0 + 5 * STEP)
        view = client.get(f"/api/incidents/{inc.incident_id}/predictive").json()
        assert view["warnings"][0]["status"] == "ACTUAL_INCIDENT"
        assert client.get("/api/cross-system/precursors").json() == []  # no verified recovery: nothing shareable


# --- a drop in demand is not a precursor (found on the real stack: docs/PREDICTIVE_VALIDATION_REPORT.md) -----------------------------------


def test_fewer_requests_with_normal_errors_and_latency_is_a_change_in_demand_and_raises_no_warning() -> None:
    """A load step ends: the request rate falls back from 20/s to 10/s while every service stays healthy."""
    series = healthy_commerce()
    for svc in ("gateway", "order", "inventory"):
        series = replace(series, mk(COMMERCE, svc, "throughput", ramp(20, 10, flat_first=40, noise=0.5), NOW))
    a = judge(series)
    for svc in ("gateway", "order", "inventory"):
        sig = next(s for s in a.service(svc).signals if s.metric == "throughput")
        assert not sig.degrading and "change in demand" in sig.reasons[0]
        assert a.service(svc).level == "LOW"


def test_fewer_requests_together_with_rising_errors_still_counts() -> None:
    series = replace(healthy_commerce(), mk(COMMERCE, "order", "throughput", ramp(20, 10, flat_first=40, noise=0.5), NOW))
    series = replace(series, mk(COMMERCE, "order", "error_rate", ramp(0.0, 0.04), NOW))
    order = judge(series).service("order")
    assert next(s for s in order.signals if s.metric == "throughput").degrading
    assert order.level in ("MEDIUM", "HIGH")
