"""Learned anomaly detection deciding (``detect: true``): an incident it raised is diagnosed with its verdicts as evidence and is
verified only when the detector judges the system normal again (no Docker, no Prometheus)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.orchestrator import Orchestrator
from app.agents.verification_agent import VerificationAgent
from app.anomaly import is_anomaly_symptom
from app.anomaly.detector import Verdict
from app.llm.mock import MockProvider
from app.schemas.system import SystemConfig
from app.tools.prometheus import PrometheusError
from tests.test_recovery_pipeline import Rig, make_system

pytestmark = pytest.mark.anyio

ANOMALY_SYMPTOM = "worker: learned anomaly (outside the learned normal range; Isolation Forest score -0.100, cut-off -0.050): p95 latency 480 ms (usual 40 ms, normal up to 90 ms)"


def fast_system() -> SystemConfig:
    """The pipeline test system with a 1 s metric window, so a re-check that never turns normal ends within seconds."""
    data = make_system().model_dump(mode="json")
    data["monitoring"].update({"window": "1s", "interval_s": 0.05})
    return SystemConfig.model_validate(data)


def verdict(service: str, anomalous: bool) -> Verdict:
    return Verdict(service=service, score=-0.1 if anomalous else 0.1, cutoff=-0.05, unusual=anomalous, anomalous=anomalous,
                   by=["range"] if anomalous else [], values={"p95_latency_s": 0.48 if anomalous else 0.04}, usual={"p95_latency_s": 0.04},
                   reasons=["p95 latency 480 ms (usual 40 ms, normal up to 90 ms)"] if anomalous else [])


class FakeDetector:
    """Stands in for AnomalyMonitor: one list of verdicts per call (the last one repeats), or an error."""

    def __init__(self, *rounds: dict[str, bool] | Exception, deciding: bool = True) -> None:
        self.rounds = list(rounds)
        self.deciding = deciding
        self.calls = 0

    async def judge_now(self) -> dict[str, Verdict]:
        r = self.rounds[min(self.calls, len(self.rounds) - 1)]
        self.calls += 1
        if isinstance(r, Exception):
            raise r
        return {s: verdict(s, bad) for s, bad in r.items()}


def test_symptoms_of_the_learned_detector_are_told_apart_from_threshold_symptoms() -> None:
    assert is_anomaly_symptom(ANOMALY_SYMPTOM)
    assert not is_anomaly_symptom("api: 5xx error rate 90%") and not is_anomaly_symptom("api: p95 latency 2.10s")
    assert not is_anomaly_symptom("api: a learned anomaly (quoted in a log)")


# --- Verification ----------------------------------------------------------------------------------------------------------


async def healthy_rig(tmp_path) -> Rig:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, fast_system())
    rig.world.broken = False  # every threshold, health check and the transaction pass: below the thresholds they always did
    return rig


async def test_a_repair_is_verified_only_when_the_detector_sees_normal_again(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = await healthy_rig(tmp_path)
    det = FakeDetector({"api": True, "worker": True}, {"api": False, "worker": True}, {"api": False, "worker": False})
    run = await VerificationAgent(rig.system, rig.http, anomaly=det).run()
    assert run.verified and run.state == "FULLY_RECOVERED"
    assert run.anomaly_check["state"] == "normal" and len(run.anomaly_check["checks"]) == 4  # 2 anomalous rounds, then 2 normal in a row
    assert "back to their learned normal" in run.summary


async def test_a_repair_that_leaves_the_anomaly_is_not_a_recovery(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = await healthy_rig(tmp_path)
    run = await VerificationAgent(rig.system, rig.http, anomaly=FakeDetector({"api": False, "worker": True})).run()
    assert not run.verified and run.state == "PARTIALLY_RECOVERED"  # the transaction works, the service is still far from its normal
    assert run.anomaly_check["state"] == "still_anomalous" and "worker" in run.summary


async def test_without_a_verdict_or_without_metrics_the_repair_is_not_confirmed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = await healthy_rig(tmp_path)
    no_traffic = await VerificationAgent(rig.system, rig.http, anomaly=FakeDetector({})).run()
    assert not no_traffic.verified and no_traffic.state == "INCONCLUSIVE" and no_traffic.anomaly_check["state"] == "no_verdict"
    down = await VerificationAgent(rig.system, rig.http, anomaly=FakeDetector(PrometheusError("down"))).run()
    assert not down.verified and down.state == "INCONCLUSIVE" and down.anomaly_check["state"] == "unreadable"


async def test_one_normal_round_between_anomalous_ones_is_not_enough(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = await healthy_rig(tmp_path)
    det = FakeDetector({"api": False}, {"api": True}, {"api": False}, {"api": False})
    run = await VerificationAgent(rig.system, rig.http, anomaly=det).run()
    assert run.verified and det.calls == 4  # required_passes in a row, not in total


async def test_a_failing_transaction_is_never_rescued_by_a_normal_verdict(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, fast_system())  # still broken
    det = FakeDetector({"api": False})
    run = await VerificationAgent(rig.system, rig.http, anomaly=det).run()
    assert not run.verified and det.calls == 0  # the detector is asked only after everything else passed


# --- which incidents ----------------------------------------------------------------------------------------------------------


def orchestrator(rig: Rig, detector: Any) -> Orchestrator:
    return Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, MockProvider(), rig.executor, anomaly=lambda sid: detector if sid == "fake" else None)


async def test_only_incidents_the_detector_raised_use_it_and_only_while_its_verdict_counts(tmp_path) -> None:  # type: ignore[no-untyped-def]
    rig = Rig(tmp_path, fast_system())
    det = FakeDetector({"api": False})
    raised = rig.repo.create("fake", ["worker"], [ANOMALY_SYMPTOM], "2026-01-01T00:00:00.000+00:00")
    assert orchestrator(rig, det)._anomaly_for(raised) is det
    assert orchestrator(rig, det)._anomaly_for(rig.incident) is None  # a threshold incident: thresholds, transaction and SLO decide as before
    assert orchestrator(rig, FakeDetector({}, deciding=False))._anomaly_for(raised) is None  # shadow mode or no models yet
    assert orchestrator(rig, None)._anomaly_for(raised) is None
    assert Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, MockProvider())._anomaly_for(raised) is None


# --- Diagnosis ---------------------------------------------------------------------------------------------------------------


async def test_the_detectors_verdicts_become_evidence_and_count_as_failing_now() -> None:
    agent = DiagnosisAgent(fast_system(), httpx.AsyncClient(), MockProvider(), anomaly=FakeDetector({"api": False, "worker": True, "ghost": True}))
    agent.current_anomalies = set()  # the thresholds see nothing: the fault is below them
    notes: list[str] = []
    evidence = await agent._anomaly_evidence(notes)
    assert [e.id for e in evidence] == ["metric:worker:learned_anomaly"] and evidence[0].refers_to == ["worker"]
    assert "usual 40 ms" in evidence[0].summary and agent.current_anomalies == {"worker"} and notes == []


async def test_without_the_detector_or_with_it_failing_the_diagnosis_goes_on_without_it() -> None:
    assert await DiagnosisAgent(fast_system(), httpx.AsyncClient(), MockProvider())._anomaly_evidence([]) == []
    notes: list[str] = []
    agent = DiagnosisAgent(fast_system(), httpx.AsyncClient(), MockProvider(), anomaly=FakeDetector(PrometheusError("down")))
    assert await agent._anomaly_evidence(notes) == [] and "could not judge" in notes[0]


def test_a_service_outside_its_learned_normal_does_not_contradict_the_diagnosis() -> None:
    """Found on the live system: below the thresholds the integrity check called inventory's metrics healthy, flagged 'named a cause, but
    its metrics are healthy', the diagnosis became inconclusive and Safety (rightly) refused the repair."""
    from app.schemas.analysis import DiagnosisCandidate, Evidence
    from app.security.integrity import find_conflicts

    system = fast_system()
    cand = [DiagnosisCandidate(service="worker", reason="r", evidence_ids=["metric:worker:p95_latency_s"], confidence=0.8)]
    measured = [Evidence(id="metric:worker:p95_latency_s", kind="metric", service="worker", summary="p95 0.29s", value=0.29),
                Evidence(id="metric:worker:error_rate", kind="metric", service="worker", summary="5xx 0%", value=0.0)]
    assert any("'worker' is named a cause, but its metrics are healthy" in c for c in find_conflicts(system, measured, cand))
    learned = Evidence(id="metric:worker:learned_anomaly", kind="metric", service="worker", refers_to=["worker"],
                       summary="outside its learned normal: p95 latency 290 ms (usual 40 ms)")
    assert not any("is named a cause" in c for c in find_conflicts(system, [*measured, learned], cand))


def test_a_stopped_container_or_worker_is_not_healthy_although_its_error_rate_reads_zero() -> None:
    """Found on the live system (fileproc_worker_crash): a crashed worker serves nothing, so its 5xx rate reads 0 %. The conflict check
    called the diagnosis "contradicted by measurements", it became inconclusive and Safety stopped the repair."""
    from app.schemas.analysis import DiagnosisCandidate, Evidence
    from app.security.integrity import find_conflicts

    system = fast_system()
    cand = [DiagnosisCandidate(service="worker", reason="r", evidence_ids=["metric:worker:error_rate"], confidence=0.8)]
    quiet = [Evidence(id="metric:worker:p95_latency_s", kind="metric", service="worker", summary="p95 0.01s", value=0.01),
             Evidence(id="metric:worker:error_rate", kind="metric", service="worker", summary="5xx 0%", value=0.0)]
    assert any("'worker' is named a cause" in c for c in find_conflicts(system, quiet, cand))  # quiet metrics alone still contradict
    stopped = Evidence(id="container:worker:not_running", kind="container", service="worker", refers_to=["worker"], summary="container exists but is not running")
    assert not any("is named a cause" in c for c in find_conflicts(system, [*quiet, stopped], cand))
    async_down = Evidence(id="metric:worker:async:worker_stopped", kind="metric", service="worker", summary="worker 'worker' is not running")
    assert not any("is named a cause" in c for c in find_conflicts(system, [*quiet, async_down], cand))
    other = Evidence(id="container:api:not_running", kind="container", service="api", refers_to=["api"], summary="container exists but is not running")
    assert any("'worker' is named a cause" in c for c in find_conflicts(system, [*quiet, other], cand))  # another service's state proves nothing about worker
