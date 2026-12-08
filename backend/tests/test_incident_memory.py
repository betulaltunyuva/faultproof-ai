"""Incident memory: recording, similarity, evidence for Diagnosis, warnings for Planning, and no shortcut around Safety."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.memory.recorder import build_record
from app.memory.signature import Signature, extract_signature, redact
from app.memory.store import MemoryRecord, MemoryStore, PastAction, compare
from tests.test_analysis_agents import ScriptedLLM
from tests.test_recovery_pipeline import Rig, forced_plan, make_system

pytestmark = pytest.mark.anyio

OPENED = "2026-01-01T00:00:00.000+00:00"


class MemRig(Rig):
    """A Rig whose orchestrator has an incident memory (shared across several incidents of the same rig)."""

    def __init__(self, tmp_path: Path, system, llm=None) -> None:  # type: ignore[no-untyped-def]
        super().__init__(tmp_path, system, llm)
        self.memory = MemoryStore(tmp_path / "rig.db")

    def orchestrator(self, executor=None) -> Orchestrator:  # type: ignore[no-untyped-def]
        return Orchestrator(
            SystemRegistry({"fake": self.system}), self.http, self.repo, self.llm, executor or self.executor, memory=self.memory
        )

    def new_incident(self) -> str:
        self.world.broken = True
        return self.repo.create("fake", ["api", "worker"], ["api: 5xx error rate 90%", "worker: dependency 'db' unreachable"], OPENED).incident_id

    async def analyze(self, incident_id: str):  # type: ignore[no-untyped-def]
        return await self.orchestrator().analyze(incident_id)


# --- similarity ----------------------------------------------------------------------------


def test_similarity_is_weighted_jaccard_with_an_explanation() -> None:
    a = Signature(affected=["api", "worker"], error_kinds=["http_5xx", "dependency_down"], edges=["worker->db"])
    assert compare(a, a)[0] == 1.0
    assert compare(a, Signature(affected=["x"], error_kinds=["y"], edges=["x->y"]))[0] == 0.0
    score, matched, only_past, only_current = compare(a, Signature(affected=["worker"], error_kinds=["http_5xx", "high_latency"], edges=["worker->db"]))
    assert 0.4 < score < 1.0
    assert matched == {"affected": ["worker"], "error_kinds": ["http_5xx"], "edges": ["worker->db"]}
    assert only_past["error_kinds"] == ["high_latency"] and only_current["affected"] == ["api"]


def test_signature_keeps_features_not_raw_text() -> None:
    evidence = [
        {"id": "worker-LOG-7", "kind": "log", "summary": "ERROR db_error dependency=db error=connection refused password=hunter2", "refers_to": ["worker", "db"]},
        {"id": "metric:api:error_rate", "kind": "metric", "summary": "5xx error rate 90%", "refers_to": ["api"]},
        {"id": "metric:worker:dependency_up:db", "kind": "metric", "summary": "x", "refers_to": ["worker", "db"]},
        {"id": "memory:INC-001", "kind": "memory", "summary": "PRIOR", "refers_to": ["db"]},
    ]
    sig = extract_signature(["worker", "api", "api"], evidence)
    assert sig.affected == ["api", "worker"]
    assert set(sig.error_kinds) == {"db_error", "http_5xx", "dependency_down"}  # memory evidence is never fed back in
    assert sig.edges == ["worker->db"]
    assert "hunter2" not in sig.model_dump_json()


# Built from parts so secret scanners do not flag this fake test key.
FAKE_GOOGLE_KEY = "AIza" + "SyA1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q"


@pytest.mark.parametrize(
    "secret",
    [FAKE_GOOGLE_KEY, "sk-" + "abcdefghijklmnop1234", "Bearer abcdef123456", "api_key=abc12345", "betul@example.com", "a" * 40],
)
def test_secrets_and_personal_data_are_redacted(secret: str) -> None:
    out = redact(f"restart failed, credential {secret} was used")
    assert secret not in out and "redacted" in out


def test_saved_summaries_are_redacted_and_capped(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "m.db")
    store.save(MemoryRecord(incident_id="INC-001", system_id="s", recorded_at="t", signature=Signature(), outcome="recovered",
                            summary="key " + FAKE_GOOGLE_KEY + " " + "x" * 500))
    stored = store.get("INC-001")
    assert "AIza" not in stored.summary and len(stored.summary) <= 200


# --- recording -----------------------------------------------------------------------------


async def test_a_verified_recovery_is_remembered_with_its_confirmed_root_cause(tmp_path: Path) -> None:
    rig = MemRig(tmp_path, make_system())
    first = rig.incident.incident_id
    assert (await rig.analyze(first)).status == "recovered"
    rec = rig.memory.get(first)
    assert rec.outcome == "recovered" and rec.predicted_root_cause == "db" and rec.confirmed_root_cause == "db" and rec.diagnosis_correct is True
    assert [(a.type, a.target, a.result) for a in rec.actions] == [("restart", "fake-db", "success")]
    assert set(rec.signature.affected) == {"api", "worker"} and "worker->db" in rec.signature.edges


async def test_a_wrong_diagnosis_and_a_failed_recovery_are_remembered_too(tmp_path: Path) -> None:
    llm = ScriptedLLM(planning=[forced_plan("restart", "fake-worker")])  # the first plan hits the wrong service
    rig = MemRig(tmp_path, make_system(), llm)
    first = rig.incident.incident_id
    await rig.analyze(first)
    rec = rig.memory.get(first)
    results = [(a.target, a.result) for a in rec.actions]
    assert ("fake-worker", "failed") in results and ("fake-db", "success") in results
    assert rec.confirmed_root_cause == "db" and rec.outcome == "recovered"


async def test_rejected_actions_are_remembered_as_rejected(tmp_path: Path) -> None:
    llm = ScriptedLLM(planning=[forced_plan("rollback_config", "fake-db")])
    rig = MemRig(tmp_path, make_system(), llm)
    first = rig.incident.incident_id
    assert (await rig.analyze(first)).status == "stopped_by_safety"
    rec = rig.memory.get(first)
    assert [(a.type, a.result) for a in rec.actions] == [("rollback_config", "rejected")] and rec.confirmed_root_cause is None


async def test_memory_trouble_never_breaks_the_incident(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = MemRig(tmp_path, make_system())
    monkeypatch.setattr(rig.memory, "save", lambda record: (_ for _ in ()).throw(RuntimeError("disk full")))
    assert (await rig.analyze(rig.incident.incident_id)).status == "recovered"


# --- using it ------------------------------------------------------------------------------


async def test_a_similar_new_incident_finds_the_old_one_as_labelled_evidence(tmp_path: Path) -> None:
    rig = MemRig(tmp_path, make_system())
    await rig.analyze(rig.incident.incident_id)
    second = rig.new_incident()
    await rig.analyze(second)
    diagnosis = next(d for d in rig.repo.list_decisions(second) if d.agent == "diagnosis")
    memory_items = [e for e in diagnosis.input_summary["evidence"] if e["kind"] == "memory"]
    assert [e["id"] for e in memory_items] == [f"memory:{rig.incident.incident_id}"]
    assert memory_items[0]["summary"].startswith("PRIOR (not proof)") and "similarity" in memory_items[0]["summary"]
    assert memory_items[0]["service"] == "db"


async def test_history_never_replaces_the_safety_check(tmp_path: Path) -> None:
    """The same restart worked last time. This time the policy forbids touching db: it is rejected anyway."""
    rig = MemRig(tmp_path, make_system())
    await rig.analyze(rig.incident.incident_id)
    assert rig.memory.get(rig.incident.incident_id).actions[0].result == "success"
    rig.system = make_system(safety={"protected_services": ["db"]})
    second = rig.new_incident()
    outcome = await rig.analyze(second)
    assert outcome.status == "stopped_by_safety"
    assert rig.docker.restarted == ["fake-db"]  # only the first incident's restart ever happened
    safety = next(d for d in rig.repo.list_decisions(second) if d.agent == "safety")
    assert any("service_not_protected" in r for r in safety.output["reasons"])


async def test_a_past_success_is_a_hint_not_an_approval(tmp_path: Path) -> None:
    rig = MemRig(tmp_path, make_system())
    await rig.analyze(rig.incident.incident_id)
    second = rig.new_incident()
    await rig.analyze(second)
    planning = next(d for d in rig.repo.list_decisions(second) if d.agent == "planning")
    first_option = planning.output["options"][0]
    assert "history_note" in first_option and "still goes through every safety check" in first_option["history_note"]
    assert planning.input_summary["similar_incidents"][0]["incident_id"] == rig.incident.incident_id
    assert "safety" in rig.agents() or any(d.agent == "safety" for d in rig.repo.list_decisions(second))  # nothing skipped


async def test_actions_that_failed_before_are_flagged_and_put_behind_alternatives(tmp_path: Path) -> None:
    rig = MemRig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-worker")]))
    await rig.analyze(rig.incident.incident_id)  # restart worker failed, restart db worked
    two_options = (
        '{"options": [{"type": "restart", "target": "fake-worker", "rationale": "first"},'
        ' {"type": "restart", "target": "fake-db", "rationale": "second"}]}'
    )
    rig.llm = ScriptedLLM(planning=[two_options])
    second = rig.new_incident()
    await rig.analyze(second)
    planning = next(d for d in rig.repo.list_decisions(second) if d.agent == "planning")
    options = planning.output["options"]
    worker = next(o for o in options if o["target"] == "fake-worker")
    assert "failed" in worker["history_warning"] and options[0]["target"] == "fake-db"  # reordered
    assert planning.output["proposed_action"]["target"] == "fake-db"


async def test_dissimilar_incidents_are_not_used(tmp_path: Path) -> None:
    rig = MemRig(tmp_path, make_system())
    rig.memory.save(MemoryRecord(incident_id="INC-900", system_id="fake", recorded_at="t", signature=Signature(affected=["zzz"], error_kinds=["other"], edges=["q->r"]), outcome="recovered"))
    await rig.analyze(rig.incident.incident_id)
    diagnosis = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "diagnosis")
    assert not [e for e in diagnosis.input_summary["evidence"] if e["kind"] == "memory"]


def test_memory_is_per_system(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "m.db")
    sig = Signature(affected=["a"], error_kinds=["k"], edges=["a->b"])
    store.save(MemoryRecord(incident_id="INC-001", system_id="one", recorded_at="t", signature=sig, outcome="recovered"))
    assert store.search("one", sig) and store.search("two", sig) == []
    assert store.search("one", sig, exclude="INC-001") == []


# --- API -----------------------------------------------------------------------------------


def test_api_lists_records_and_explains_differences(tmp_path: Path) -> None:
    repo = IncidentRepository(tmp_path / "api.db")
    store = MemoryStore(repo.db_path)
    store.save(MemoryRecord(
        incident_id="INC-100", system_id="fake", recorded_at="2026-01-01T00:00:00+00:00",
        signature=Signature(affected=["api", "worker"], error_kinds=["http_5xx", "db_error"], edges=["worker->db"]),
        predicted_root_cause="worker", confirmed_root_cause="db", diagnosis_correct=False, outcome="recovered",
        actions=[PastAction(type="restart", target="fake-db", result="success")],
    ))
    incident = repo.create("fake", ["worker"], ["x"], OPENED)
    repo.add_decision(incident.incident_id, "diagnosis", 1, "ok", {"evidence": [
        {"id": "worker-LOG-7", "kind": "log", "summary": "ERROR db_error dependency=db", "refers_to": ["worker", "db"]},
        {"id": "metric:worker:error_rate", "kind": "metric", "summary": "x", "refers_to": ["worker"]}]}, {"candidates": []}, OPENED)
    app = create_app(registry=SystemRegistry({}), http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))), incidents=repo)
    with TestClient(app) as client:
        assert [r["incident_id"] for r in client.get("/api/memory").json()] == ["INC-100"]
        assert client.get("/api/memory/INC-100").json()["diagnosis_correct"] is False
        assert client.get("/api/memory/INC-404").status_code == 404
        body = client.get(f"/api/incidents/{incident.incident_id}/similar").json()
        match = body["matches"][0]
        assert match["record"]["incident_id"] == "INC-100" and 0.4 <= match["similarity"] < 1.0
        assert match["matched"]["edges"] == ["worker->db"] and match["only_in_past"]["affected"] == ["api"]
        assert "not instructions" in body["note"] and body["signature"]["affected"] == ["worker"]
        assert client.get("/api/incidents/INC-999/similar").status_code == 404
