"""Learned anomaly detection (Isolation Forest): models, training-data hygiene, the live monitor and its wiring (no Docker, no Prometheus)."""

from __future__ import annotations

import random
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.monitoring_agent import MonitoringAgent, evaluate
from app.anomaly import AnomalyModels, AnomalyMonitor, Persistence, healthy_training_set, incident_periods, persist_checks, snapshot_vectors, to_vector
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.schemas.system import AnomalyConfig, SystemConfig, SystemStatus
from app.tools.metrics import MetricsSnapshot
from app.tools.prometheus import PrometheusError


def system(anomaly: dict | None = None) -> SystemConfig:
    mon = {"interval_s": 10, "window": "30s", "error_rate_threshold": 0.2, "p95_latency_s": 1.0, "min_requests": 5, "confirm_checks": 2}
    if anomaly is not None:
        mon["anomaly"] = anomaly
    return SystemConfig.model_validate({
        "system_id": "fake", "name": "Fake", "prometheus_url": "http://prom.test", "monitoring": mon,
        "services": [{"id": "api", "health_url": "http://api.test/health"}, {"id": "db", "kind": "datastore"}],
        "verification": {"endpoint": "http://api.test/check"},
    })


def healthy(n: int, seed: int = 1, rate: float = 5.0) -> list[tuple[float, float, float]]:
    """Normal behaviour: rare single errors, p95 between 20 and 60 ms, about ``rate`` requests per second."""
    r = random.Random(seed)
    return [(r.choice([0.0] * 30 + [0.007]), r.uniform(0.02, 0.06), r.gauss(rate, rate * 0.08)) for _ in range(n)]


@pytest.fixture(scope="module")
def models() -> AnomalyModels:
    m = AnomalyModels(AnomalyConfig(enabled=True))
    m.fit({"api": healthy(300)})
    return m


# --- the models ---------------------------------------------------------------------------------------------------

def test_subtle_latency_far_below_the_threshold_is_an_anomaly(models: AnomalyModels) -> None:
    v = models.score({"api": (0.0, 0.40, 5.0)})["api"]  # the threshold is 1 s: it would not fire
    assert v.anomalous and v.by == ["range"]  # the forest alone cannot see it (no extrapolation), the learned range does
    assert any("p95 latency 400 ms" in r for r in v.reasons)
    assert "outside the learned normal range" in v.symptom() and "Isolation Forest score" in v.symptom()


def test_every_verdict_says_up_to_where_it_is_normal_and_learned_from_what(models: AnomalyModels) -> None:
    """The dashboard shows 'now' next to 'normal up to': the limit must be exactly the one the finding uses."""
    v = models.score({"api": (0.0, 0.04, 5.0)})["api"]
    limit = v.normal_up_to["p95_latency_s"]
    assert not v.anomalous and v.basis == "at this load" and set(v.normal_up_to) == {"error_ratio", "p95_latency_s"}
    assert 0.06 < limit < 0.4  # above the healthy values (20-60 ms) plus the 50 ms margin, far below the 1 s threshold
    assert models.score({"api": (0.0, limit + 0.01, 5.0)})["api"].by == ["range"]
    assert "range" not in models.score({"api": (0.0, limit - 0.01, 5.0)})["api"].by
    assert v.as_dict()["normal_up_to"]["p95_latency_s"] == round(limit, 4) and v.as_dict()["basis"] == "at this load"


def test_the_forest_does_not_extrapolate(models: AnomalyModels) -> None:
    """Documents why the learned range exists: beyond the training data, 70 ms and 3 s look the same to the forest."""
    a, b = models.score({"api": (0.0, 0.07, 5.0)})["api"], models.score({"api": (0.0, 3.0, 5.0)})["api"]
    assert a.score == b.score


def loaded(n: int, seed: int = 3) -> list[tuple[float, float, float]]:
    """Healthy at triple load: latency is legitimately higher (80-120 ms), as the gateway's was in the long healthy recording."""
    r = random.Random(seed)
    return [(0.0, r.uniform(0.08, 0.12), r.gauss(15.0, 1.0)) for _ in range(n)]


@pytest.fixture(scope="module")
def load_models() -> AnomalyModels:
    m = AnomalyModels(AnomalyConfig(enabled=True))
    m.fit({"api": healthy(300) + loaded(100)})
    return m


def test_an_unusual_combination_is_found_by_the_forest(load_models: AnomalyModels) -> None:
    # latency that is normal at triple load, at normal load and with 2 % errors: neither is past its range + minimum change, together they never occurred
    v = load_models.score({"api": (0.02, 0.115, 5.0)})["api"]
    assert v.unusual and v.anomalous and v.by == ["forest"]
    assert not load_models.score({"api": (0.0, 0.115, 5.0)})["api"].unusual  # documented limit: latency alone between the two clusters is not


def test_latency_that_rises_with_load_is_learned_per_load_and_a_fault_at_that_load_is_still_found(load_models: AnomalyModels) -> None:
    """Found in the long healthy recording: one range over all loads called the gateway's normal latency at 3x traffic a fault."""
    assert not load_models.score({"api": (0.0, 0.11, 15.0)})["api"].anomalous
    v = load_models.score({"api": (0.0, 0.40, 15.0)})["api"]
    assert v.anomalous and v.by == ["range"] and any("at this load" in r for r in v.reasons)
    assert load_models.score({"api": (0.0, 0.04, 5.0)})["api"].usual["p95_latency_s"] < 0.06  # the usual level is the one at THIS load


def test_a_small_error_share_below_the_threshold_is_an_anomaly(models: AnomalyModels) -> None:
    v = models.score({"api": (0.08, 0.04, 5.0)})["api"]  # the threshold is 20 %
    assert v.anomalous and v.unusual
    assert any("5xx share 8%" in r for r in v.reasons)


def test_better_than_usual_is_never_an_anomaly(models: AnomalyModels) -> None:
    v = models.score({"api": (0.0, 0.002, 5.0)})["api"]  # much faster than ever seen
    assert not v.anomalous and not v.reasons


def test_a_higher_load_never_seen_gets_no_verdict_and_says_why(models: AnomalyModels) -> None:
    for rate in (15.0, 40.0):  # trained at about 5 req/s only: more load may legitimately mean more latency
        assert models.score({"api": (0.0, 0.30, rate)}) == {}, rate  # not "normal" and not "anomalous": not judged
        assert "is above every load seen often enough" in models.unjudged["api"]
    assert "api" in models.score({"api": (0.0, 0.04, 5.0)}) and models.unjudged == {}
    models.load_aware = False  # the measurement scripts' comparison: the first version judged every load against one range
    try:
        assert models.score({"api": (0.0, 0.30, 15.0)})["api"].anomalous
    finally:
        models.load_aware = True


def test_a_fault_that_lowers_the_throughput_is_judged_against_the_lowest_learned_load(models: AnomalyModels) -> None:
    """Found when the load-aware range was replayed on the fault recording: +1500 ms on inventory halved the request rate (the clients wait),
    and 'no verdict at an unseen load' would have hidden it. Less load is no reason to be slower."""
    v = models.score({"api": (0.0, 1.5, 2.5)})["api"]
    assert v.anomalous and any("at its lowest learned load" in r for r in v.reasons)
    assert not models.score({"api": (0.0, 0.04, 0.5)})["api"].anomalous  # quiet and as fast as usual: normal


def test_healthy_samples_rarely_alarm(models: AnomalyModels) -> None:
    fresh = healthy(500, seed=7)
    alarms = sum(models.score({"api": x})["api"].anomalous for x in fresh)
    assert alarms <= 5  # at most 1 % (the forest's cut-off), and the health rule removes most of those


def test_unnoticed_faults_in_the_history_do_not_become_normal() -> None:
    """Found on the live system: a few minutes of a subtle fault that never became an incident (below the thresholds) were in the training
    history, and a 99th-percentile limit learned them as normal. The quartile fence ignores a minority of such samples."""
    history = healthy(300) + [(0.0, 0.45, 5.0)] * 40  # 12 % of the history is an unnoticed +400 ms fault
    m = AnomalyModels(AnomalyConfig(enabled=True))
    m.fit({"api": history})
    v = m.score({"api": (0.0, 0.45, 5.0)})["api"]
    assert v.anomalous and "range" in v.by


def test_a_service_without_enough_history_has_no_model_and_no_verdict() -> None:
    m = AnomalyModels(AnomalyConfig(enabled=True, min_train_samples=60))
    m.fit({"api": healthy(300), "db": healthy(10)})
    assert set(m.models) == {"api"}
    assert "insufficient healthy history: 10 samples" in m.notes["db"]
    assert set(m.score({"api": (0, 0.04, 5), "db": (0.5, 3.0, 5)})) == {"api"}


def test_fitting_is_deterministic() -> None:
    a, b = AnomalyModels(AnomalyConfig(enabled=True)), AnomalyModels(AnomalyConfig(enabled=True))
    a.fit({"api": healthy(200)})
    b.fit({"api": healthy(200)})
    probe = {"api": (0.03, 0.2, 4.0)}
    assert a.score(probe)["api"].score == b.score(probe)["api"].score


# --- features -----------------------------------------------------------------------------------------------------

def test_feature_vectors_follow_the_monitoring_rules() -> None:
    s = system()
    assert to_vector(4, 0, 0.05, 30, 5) is None  # too little traffic: no rate is trusted
    assert to_vector(60, 3, None, 30, 5) is None  # no latency measured
    assert to_vector(60, 3, 0.05, 30, 5) == (0.05, 0.05, 2.0)
    snap = MetricsSnapshot(requests={"api": 60, "ghost": 60}, errors_5xx={"api": 6}, p95_latency_s={"api": 0.1, "ghost": 0.1})
    assert snapshot_vectors(s, s.monitoring, snap) == {"api": (0.1, 0.1, 2.0)}  # unknown services are ignored


# --- training-data hygiene ----------------------------------------------------------------------------------------

def test_incidents_threshold_breaches_and_the_newest_history_are_not_learned() -> None:
    s = system()
    pts = [(t, (0.0, 0.04, float(t))) for t in range(0, 1000, 10)]  # the rate carries the timestamp, so kept samples can be traced back
    pts[5] = (50, (0.5, 0.04, 50.0))  # threshold breaches outside any incident
    pts[6] = (60, (0.0, 2.0, 60.0))
    kept = {int(v[2]) for v in healthy_training_set(s, {"api": pts}, [(500.0, 600.0)], until=900)["api"]}
    # incident detected 500, resolved 600: excluded from 500 - (30 s window + 2 confirmations x 10 s) = 450 to 600 + 30 s
    expected = {t for t in range(0, 1000, 10) if t not in (50, 60) and not 450 <= t <= 630 and t <= 900}
    assert kept == expected
    assert 440 in kept and 450 not in kept and 640 in kept and 910 not in kept


def test_incident_periods_read_the_history(tmp_path) -> None:
    repo = IncidentRepository(tmp_path / "x.db")
    a = repo.create("fake", ["api"], ["x"], "2026-12-09T10:00:00+00:00")
    repo.resolve(a.incident_id, "2026-12-09T10:05:00+00:00")
    repo.create("fake", ["api"], ["y"], "2026-12-09T11:00:00+00:00")
    now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc).timestamp()
    got = sorted(incident_periods(repo, "fake", now))
    assert got[0][1] - got[0][0] == 300
    assert got[1][1] == now  # still open


# --- the live monitor ---------------------------------------------------------------------------------------------

class FakeProm:
    """Range history: healthy for every timestamp; ``fail`` makes it raise like an unreachable Prometheus."""

    def __init__(self) -> None:
        self.fail = False
        self.calls = 0

    async def query_range(self, promql: str, start: float, end: float, step: float):
        self.calls += 1
        if self.fail:
            raise PrometheusError("prometheus range query failed: ConnectError")
        r = random.Random(int(start))
        ts = [start + i * step for i in range(int((end - start) // step) + 1)]
        if "histogram_quantile" in promql:
            return [({"service": "api"}, [(t, r.uniform(0.02, 0.06)) for t in ts])]
        if 'status=~"5.."' in promql:
            return [({"service": "api"}, [(t, 0.0) for t in ts])]
        return [({"service": "api"}, [(t, r.gauss(150, 10)) for t in ts])]


def snapshot(errors: float = 0, p95: float = 0.04, requests: float = 150) -> MetricsSnapshot:
    return MetricsSnapshot(requests={"api": requests}, errors_5xx={"api": errors}, p95_latency_s={"api": p95})


@pytest.mark.anyio
async def test_the_monitor_trains_then_reports_anomalies_as_findings() -> None:
    clock = [10_000.0]
    mon = AnomalyMonitor(system({"enabled": True}), FakeProm(), lambda now: [], clock=lambda: clock[0])
    assert await mon.findings(snapshot()) == {}
    assert mon.models.models and mon.trained_samples["api"] >= 300
    # interval 10 s, window 30 s: a finding needs 4 anomalous cycles in a row (longer than the window, which a burst leaves after 30 s)
    assert mon.persistence.need == 4
    for _ in range(3):
        assert await mon.findings(snapshot(p95=0.5)) == {}
    assert mon.status()["verdicts"][0]["anomalous"] is True and mon.status()["anomalous_for_checks"] == {"api": 3}
    found = await mon.findings(snapshot(p95=0.5))
    assert list(found) == ["api"] and "learned anomaly" in found["api"][0]


@pytest.mark.anyio
async def test_a_burst_shorter_than_the_metric_window_is_never_a_finding() -> None:
    """Found in the long healthy recording: a few slow requests kept the gateway's p95 at 190 ms for 25 s (one window), then it fell back."""
    mon = AnomalyMonitor(system({"enabled": True}), FakeProm(), lambda now: [], clock=lambda: 10_000.0)
    await mon.findings(snapshot())
    for _ in range(5):
        for _ in range(3):
            assert await mon.findings(snapshot(p95=0.19)) == {}
        assert await mon.findings(snapshot()) == {}  # back to normal: the streak starts again
    assert await mon.findings(None) == {} and mon.persistence.streak == {}


def test_the_required_duration_follows_the_window_or_the_configuration() -> None:
    assert persist_checks(None, 30, 5) == 7 and persist_checks(None, 30, 10) == 4 and persist_checks(0, 30, 5) == 1 and persist_checks(60, 30, 5) == 13
    p = Persistence(2)
    assert p.update({"a", "b"}) == set() and p.update({"a"}) == {"a"} and p.update({"a", "b"}) == {"a"} and p.update({"b"}) == {"b"}


@pytest.mark.anyio
async def test_the_monitor_says_why_it_cannot_find_a_fault_yet() -> None:
    """A fresh clone has no history: a scenario below the thresholds would silently never be found. The reason is given instead."""
    mon = AnomalyMonitor(system({"enabled": True}), FakeProm(), lambda now: [], clock=lambda: 10_000.0)
    reason = mon.not_ready_reason(["api"])
    assert reason is not None and "no model for api" in reason and "0 so far" in reason and "traffic" in reason
    await mon.findings(snapshot())  # trains from the history
    assert mon.not_ready_reason(["api"]) is None
    assert "no model for other" in (mon.not_ready_reason(["api", "other"]) or "")
    shadow = AnomalyMonitor(system({"enabled": True, "detect": False}), FakeProm(), lambda now: [], clock=lambda: 10_000.0)
    await shadow.findings(snapshot())
    assert "shadow mode" in (shadow.not_ready_reason(["api"]) or "")


@pytest.mark.anyio
async def test_shadow_mode_scores_but_reports_no_findings() -> None:
    mon = AnomalyMonitor(system({"enabled": True, "detect": False}), FakeProm(), lambda now: [], clock=lambda: 10_000.0)
    assert await mon.findings(snapshot(p95=0.5)) == {}
    assert mon.last_verdicts["api"].anomalous  # recorded, not acted on


@pytest.mark.anyio
async def test_prometheus_down_keeps_the_old_models_and_retries_later() -> None:
    prom, clock = FakeProm(), [10_000.0]
    mon = AnomalyMonitor(system({"enabled": True, "retrain_s": 60}), prom, lambda now: [], clock=lambda: clock[0])
    await mon.findings(snapshot())
    old = mon.models
    prom.fail = True
    clock[0] += 61
    await mon.findings(snapshot())
    assert mon.models is old and mon.last_error
    calls = prom.calls
    clock[0] += 10
    await mon.findings(snapshot())
    assert prom.calls == calls  # no retry storm: next attempt after a pause
    prom.fail = False
    clock[0] += 60
    await mon.findings(snapshot())
    assert mon.last_error is None and mon.models is not old


def test_anomaly_findings_are_merged_like_other_findings() -> None:
    s = system()
    health = SystemStatus.model_validate({"system_id": "fake", "status": "healthy", "checked_at": "now", "services": [], "verification_ok": True})
    found = evaluate(s, s.monitoring, health, None, anomaly_findings={"api": ["learned anomaly (...)"], "ghost": ["x"]})
    assert found == {"api": ["api: learned anomaly (...)"]}


def test_off_by_default_and_reported_as_not_configured(tmp_path) -> None:
    import httpx

    repo = IncidentRepository(tmp_path / "x.db")
    off = MonitoringAgent(system(), httpx.AsyncClient(), repo)
    on = MonitoringAgent(system({"enabled": True}), httpx.AsyncClient(), repo)
    assert off.anomaly is None and isinstance(on.anomaly, AnomalyMonitor)
    reg = SystemRegistry({"fake": system()})
    with TestClient(create_app(registry=reg, incidents=repo, start_monitoring=False)) as client:
        assert client.get("/api/systems/fake/anomaly").json() == {"system_id": "fake", "configured": False}
        assert client.get("/api/systems/nope/anomaly").status_code == 404
