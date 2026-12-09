"""Per-stage incident timeline (MTTR profiling): built only from what the agents recorded."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord
from app.timeline import incident_timeline


def t(sec: float) -> str:
    return f"2026-12-09T10:00:{sec:06.3f}+00:00" if sec < 60 else f"2026-12-09T10:{int(sec // 60):02d}:{sec % 60:06.3f}+00:00"


def dec(i: int, agent: str, at: float, rnd: int = 1, status: str = "ok") -> AgentDecision:
    return AgentDecision(id=i, incident_id="INC-001", agent=agent, attempt=1, round=rnd, status=status, input_summary={}, output={}, created_at=t(at))


def inc(first_bad: float | None = 0.0, detected: float = 5.0) -> IncidentRecord:
    return IncidentRecord(incident_id="INC-001", system_id="s", detected_at=t(detected), updated_at=t(detected), first_bad_at=None if first_bad is None else t(first_bad))


def test_every_stage_lasts_from_the_previous_record_to_its_own_and_the_simulation_is_taken_out_of_safety() -> None:
    decisions = [dec(1, "diagnosis", 8), dec(2, "planning", 8.5), dec(3, "safety", 30), dec(4, "approval", 30.2), dec(5, "recovery", 31), dec(6, "verification", 45), dec(7, "orchestrator", 45.1)]
    sims = [SimpleNamespace(round=1, created_at=t(9), finished_at=t(29.5))]
    tl = incident_timeline(inc(), decisions, sims)
    assert tl["totals"] == {"monitoring": 5.0, "diagnosis": 3.0, "planning": 0.5, "simulation": 20.5, "safety": 1.0, "approval": 0.2, "recovery": 0.8, "verification": 14.0}
    assert list(tl["totals"]) == ["monitoring", "diagnosis", "planning", "simulation", "safety", "approval", "recovery", "verification"]
    assert tl["longest"] == "simulation" and tl["finished"] is True
    assert tl["detected_to_end_s"] == 40.1 and tl["first_bad_to_end_s"] == 45.1
    assert sum(s["duration_s"] for s in tl["segments"]) == 45.0  # the orchestrator's bookkeeping record is not a stage


def test_retries_and_later_rounds_add_up_per_stage_and_an_unfinished_incident_says_so() -> None:
    decisions = [dec(1, "diagnosis", 7, status="error"), dec(2, "diagnosis", 9), dec(3, "planning", 10), dec(4, "safety", 10.5), dec(5, "recovery", 11),
                 dec(6, "verification", 20), dec(7, "diagnosis", 24, rnd=2)]
    tl = incident_timeline(inc(first_bad=None), decisions)
    assert tl["totals"]["diagnosis"] == 4.0 + 4.0  # both attempts of round 1, and round 2 so far
    assert "monitoring" not in tl["totals"] and tl["first_bad_to_end_s"] is None  # an incident from before first_bad_at was recorded
    assert tl["finished"] is False and [s["round"] for s in tl["segments"]][-1] == 2


def test_the_incident_keeps_monitorings_first_failing_check(tmp_path) -> None:
    repo = IncidentRepository(tmp_path / "x.db")
    created = repo.create("s", ["api"], ["x"], t(12), first_bad_at=t(2))
    assert repo.get(created.incident_id).first_bad_at == t(2)  # type: ignore[union-attr]
    assert repo.create("s", ["api"], ["y"], t(20)).first_bad_at is None


def test_the_timeline_endpoint(tmp_path) -> None:
    from tests.test_anomaly_detection import system

    repo = IncidentRepository(tmp_path / "x.db")
    created = repo.create("fake", ["api"], ["x"], t(5), first_bad_at=t(0))
    repo.add_decision(created.incident_id, "diagnosis", 1, "ok", {}, {}, t(9))
    with TestClient(create_app(registry=SystemRegistry({"fake": system()}), incidents=repo, start_monitoring=False)) as client:
        body = client.get(f"/api/incidents/{created.incident_id}/timeline").json()
        assert body["totals"] == {"monitoring": 5.0, "diagnosis": 4.0}
        assert client.get("/api/incidents/INC-999/timeline").status_code == 404
