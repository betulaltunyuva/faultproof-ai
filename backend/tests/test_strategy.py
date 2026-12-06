"""Intelligent recovery strategy selection: ranking, elimination, simulation, memory, adaptive fallback, approval. Mock model, fake Docker, no network."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.orchestrator import Orchestrator
from app.agents.strategy import FailedAction, StrategySelector
from app.database.approvals import ApprovalStore
from app.database.strategies import StrategyStore
from app.memory.signature import Signature
from app.memory.store import MemoryRecord, MemoryStore, PastAction
from app.schemas.incident import IncidentRecord, RootCauseCandidate
from app.schemas.system import SystemConfig
from app.simulation.models import FaultCheck, Metrics, PlanSimulation, SafetyReview, SimulationReport
from tests.test_analysis_agents import ScriptedLLM
from tests.test_recovery_pipeline import Rig, forced_plan, make_system

pytestmark = pytest.mark.anyio


def options(*pairs: tuple[str, str]) -> str:
    return json.dumps({"options": [{"type": t, "target": c, "rationale": f"{t} {c}"} for t, c in pairs]})


def step(action: str, target: str, sid: str = "S1", fault: str = "F1") -> dict:
    return {"step_id": sid, "fault_ids": [fault], "action": {"type": action, "target": target}, "rationale": "r"}


def incident(candidates: list[str] | None = None, **extra) -> IncidentRecord:  # type: ignore[no-untyped-def]
    return IncidentRecord(
        incident_id="INC-001", system_id="fake", affected_services=["api", "worker"], detected_at="t", updated_at="t",
        root_cause_candidates=[RootCauseCandidate(service=s, reason="r", evidence_ids=["e1", "e2"]) for s in (candidates or ["db", "worker"])], **extra,
    )


def build(system: SystemConfig | None = None, plans: list[list[dict]] | None = None, memory: MemoryStore | None = None, **kw):  # type: ignore[no-untyped-def]
    selector = StrategySelector(system or make_system(), memory)
    inc = kw.pop("incident", None) or incident()
    sset = selector.build(inc, [(p, "test") for p in plans or []], [], round_=1, scope="incident", set_id="STR-001-R1-incident", now="t", **kw)
    return selector, inc, sset


def by_label(sset, label: str):  # type: ignore[no-untyped-def]
    return next(s for s in sset.strategies if s.label == label)


def report(plans: dict[str, str], decision: str = "apply_selected", selected: str | None = None) -> SimulationReport:
    def plan(pid: str, label_steps: list[dict], status: str) -> PlanSimulation:
        win = status == "RECOVERED"
        return PlanSimulation(
            plan_id=pid, label="x", status=status, steps=label_steps, summary=f"{status.lower()} in the sandbox", safety=SafetyReview(approved=True), recovery_time_s=4.0 if win else None,
            before=Metrics(requests=5, error_rate=1.0, success=False), after=Metrics(requests=5, error_rate=0.0 if win else 1.0, success=win),
            verification={"verified": win, "summary": "t"}, fault_checks=[FaultCheck(fault_id="F1", root_cause="db", reproduced=True, repaired=win)], cleaned_up=True, sandbox_project="fpsim-1",
        )
    steps = {"P1": [step("restart", "fake-db")], "P2": [step("restart", "fake-worker")], "P3": [step("rollback_config", "fake-api")]}
    return SimulationReport(simulation_id="SIM-1", incident_id="INC-001", system_id="fake", decision=decision, selected_plan_id=selected,  # type: ignore[arg-type]
                            plans=[plan(p, steps[p], s) for p, s in plans.items()])


# --- 1. several valid strategies, each with the information a decision needs ------------------------------------------------------------


def test_several_valid_strategies_carry_everything_needed_to_decide() -> None:
    _, _, sset = build(plans=[[step("restart", "fake-db")], [step("restart", "fake-worker")]])
    assert [s.plan_id for s in sset.strategies] == ["P1", "P2"] and len({s.plan_id for s in sset.strategies}) == 2
    assert sset.decision == "selected" and sset.selected_plan_id in ("P1", "P2")
    for s in sset.strategies:
        assert s.incident_id == "INC-001" and s.target_services and s.risk_level and s.expected_impact and s.required_permissions
        assert s.evidence_ids == ["e1", "e2"] and s.score and "not probabilit" in sset.note
        assert s.simulated == "not_simulated" and s.real_outcome is None
    assert sorted(s.rank for s in sset.strategies) == [1, 2]


def test_a_duplicate_option_is_one_strategy_and_no_action_is_never_a_strategy() -> None:
    _, _, sset = build(plans=[[step("restart", "fake-db")], [step("restart", "fake-db")], [{**step("no_action", "x"), "action": {"type": "no_action", "target": None}}]])
    assert len(sset.strategies) == 1


# --- 2. a risky or forbidden plan is eliminated, whatever its score ------------------------------------------------------------------------


def test_a_forbidden_strategy_is_eliminated_before_scoring_and_cannot_win() -> None:
    system = make_system(safety={"protected_services": ["db"]})
    _, _, sset = build(system, plans=[[step("restart", "fake-db")], [step("restart", "fake-worker")]])
    db = by_label(sset, "restart fake-db")
    assert db.eliminated and db.elimination_kind == "policy" and db.score is None and db.rank is None
    assert any("protected" in r for r in db.elimination_reasons)
    assert sset.selected_plan_id == by_label(sset, "restart fake-worker").plan_id


def test_wrong_target_unknown_container_and_unallowed_action_are_eliminated() -> None:
    _, _, sset = build(plans=[[step("restart", "fake-api")], [step("restart", "fp-prometheus")], [step("rollback_config", "fake-db")]])
    assert sset.decision == "defer_to_safety" and all(s.eliminated and s.elimination_kind == "policy" for s in sset.strategies)
    assert sset.selected_plan_id is None and "No automatic action" in sset.rationale


def test_a_busy_target_and_overlapping_steps_are_eliminated() -> None:
    _, _, sset = build(plans=[[step("restart", "fake-db")]], busy=frozenset({"fake-db"}))
    assert sset.strategies[0].eliminated and "another recovery" in " ".join(sset.strategies[0].elimination_reasons)
    _, _, over = build(plans=[[step("restart", "fake-db", "S1"), step("restart", "fake-db", "S2")]])
    assert over.strategies[0].eliminated


def test_weights_are_configurable_but_never_override_a_hard_rule() -> None:
    data = make_system(safety={"protected_services": ["db"]}).model_dump(mode="json")
    data["strategy"] = {"weights": {"simulation": 100, "risk": 0, "blast_radius": 0, "evidence": 0, "history": 0, "health": 0, "recovery_time": 0, "reversibility": 0}}
    system = SystemConfig.model_validate(data)
    _, _, sset = build(system, plans=[[step("restart", "fake-db")], [step("restart", "fake-worker")]])
    sset_sim = StrategySelector(system).apply_simulation  # a perfect simulation of the forbidden plan:
    selector = StrategySelector(system)
    selector.apply_simulation(sset, report({"P1": "RECOVERED", "P2": "INCONCLUSIVE"}), incident(), "t")
    assert by_label(sset, "restart fake-db").eliminated and sset.selected_plan_id == "P2"
    assert sset_sim is not None


# --- 5/6. simulation results change the ranking; failed or inconclusive simulations -----------------------------------------------------------


def test_simulation_results_change_the_ranking() -> None:
    selector, inc, sset = build(plans=[[step("restart", "fake-db")], [step("restart", "fake-worker")]])
    before = sset.selected_plan_id
    selector.apply_simulation(sset, report({"P1": "PARTIALLY_RECOVERED", "P2": "RECOVERED"}), inc, "t")
    assert sset.selected_plan_id == "P2" and by_label(sset, "restart fake-worker").simulated == "RECOVERED"
    assert by_label(sset, "restart fake-db").simulation["status"] == "PARTIALLY_RECOVERED"
    assert before is not None


def test_a_failed_simulation_eliminates_and_an_inconclusive_one_is_neutral_and_says_so() -> None:
    selector, inc, sset = build(plans=[[step("restart", "fake-db")], [step("restart", "fake-worker")]])
    selector.apply_simulation(sset, report({"P1": "FAILED", "P2": "UNSUPPORTED"}, decision="stop_automatic"), inc, "t")
    failed, unsupported = by_label(sset, "restart fake-db"), by_label(sset, "restart fake-worker")
    assert failed.eliminated and failed.elimination_kind == "simulation"
    assert not unsupported.eliminated and unsupported.simulated == "UNSUPPORTED"
    assert any("neutral" in n for n in unsupported.score.notes)  # never presented as a success


def test_all_simulations_failing_leaves_nothing_and_needs_attention() -> None:
    selector, inc, sset = build(plans=[[step("restart", "fake-db")], [step("restart", "fake-worker")]])
    selector.apply_simulation(sset, report({"P1": "FAILED", "P2": "FAILED"}, decision="stop_automatic"), inc, "t")
    assert sset.decision == "needs_attention" and sset.selected_plan_id is None


# --- 7. incident memory: a hint, bounded, never a safety approval --------------------------------------------------------------------------


def memory_with(tmp_path: Path, result: str, confirmed: str | None = "db", incident_id: str = "INC-900") -> MemoryStore:
    memory = MemoryStore(tmp_path / "mem.db")
    memory.save(MemoryRecord(
        incident_id=incident_id, system_id="fake", recorded_at="2025-01-01T00:00:00+00:00",
        signature=Signature(affected=["api", "worker"], error_kinds=[], edges=[]), predicted_root_cause="db", confirmed_root_cause=confirmed,
        diagnosis_correct=True if confirmed else None, outcome="recovered", actions=[PastAction(type="restart", target="fake-db", result=result)], summary="s",
    ))
    return memory


def test_a_past_success_raises_the_score_a_little_and_is_labelled_a_hint(tmp_path: Path) -> None:
    plans = [[step("restart", "fake-db")]]
    _, _, plain = build(plans=plans)
    _, _, hinted = build(plans=plans, memory=memory_with(tmp_path, "success"))
    a, b = plain.strategies[0], hinted.strategies[0]
    assert b.score.total > a.score.total and b.score.total - a.score.total < 5  # capped: history is a small part of the score
    assert any("never a safety approval" in h for h in b.history)


def test_a_past_failure_lowers_it_and_an_unconfirmed_or_different_cause_counts_less_or_nothing(tmp_path: Path) -> None:
    plans = [[step("restart", "fake-db")]]
    _, _, plain = build(plans=plans)
    (tmp_path / "a").mkdir()
    _, _, failed = build(plans=plans, memory=memory_with(tmp_path / "a", "failed"))
    assert failed.strategies[0].score.total < plain.strategies[0].score.total
    other = tmp_path / "b"
    other.mkdir()
    _, _, different = build(plans=plans, memory=memory_with(other, "success", confirmed="api"))
    assert different.strategies[0].score.total == plain.strategies[0].score.total
    assert any("not comparable" in h for h in different.strategies[0].history)


def test_a_past_success_never_makes_a_forbidden_action_acceptable(tmp_path: Path) -> None:
    system = make_system(safety={"protected_services": ["db"]})
    _, _, sset = build(system, plans=[[step("restart", "fake-db")]], memory=memory_with(tmp_path, "success"))
    assert sset.strategies[0].eliminated and sset.selected_plan_id is None


# --- 8/9. multi-fault ----------------------------------------------------------------------------------------------------------------------


def test_multi_fault_plan_with_two_independent_steps_is_one_comparable_strategy() -> None:
    plan = [step("restart", "fake-db", "S1", "F1"), step("restart", "fake-api", "S2", "F2")]
    _, _, sset = build(plans=[plan], incident=incident(["db", "api"]))
    s = sset.strategies[0]
    assert not s.eliminated and s.fault_ids == ["F1", "F2"] and s.target_services == ["db", "api"] and len(s.steps) == 2


def test_a_plan_that_acts_twice_on_one_service_is_refused_and_the_alternative_wins() -> None:
    bad = [step("restart", "fake-db", "S1", "F1"), step("restart", "fake-db", "S2", "F2")]
    good = [step("restart", "fake-db", "S1", "F1"), step("restart", "fake-api", "S2", "F2")]
    _, _, sset = build(plans=[bad, good], incident=incident(["db", "api"]))
    assert sset.strategies[0].eliminated and not sset.strategies[1].eliminated and sset.selected_plan_id == "P2"


def test_interrupting_another_unrepaired_fault_is_a_recorded_risk() -> None:
    from app.schemas.incident import FaultState

    faults = [FaultState(fault_id="F1", root_cause="db", affected_services=["db", "worker"]), FaultState(fault_id="F2", root_cause="worker", affected_services=["worker"])]
    _, _, sset = build(plans=[[step("restart", "fake-db", "S1", "F1")]], incident=incident(["db", "worker"], faults=faults))
    assert any("interrupts_other_fault" in f for f in sset.strategies[0].risk_factors)


# --- 3/4/12. adaptive fallback through the whole pipeline ---------------------------------------------------------------------------------


async def test_a_failed_plan_is_not_repeated_and_the_next_safe_alternative_is_tried(tmp_path: Path) -> None:
    llm = ScriptedLLM(planning=[options(("restart", "fake-worker"), ("restart", "fake-db"))] * 4)
    rig = Rig(tmp_path, make_system(safety={"max_recovery_attempts": 3}), llm)
    outcome = await rig.run()
    assert outcome.status == "recovered"
    assert rig.docker.restarted == ["fake-worker", "fake-db"]  # worker first (planner's order), failed verification, then the alternative: never worker twice
    sets = StrategyStore(rig.repo.db_path).for_incident(rig.incident.incident_id)
    first, second = sets[0], sets[1]
    worker = next(s for s in first.strategies if s.label == "restart fake-worker")
    assert worker.real_outcome and worker.real_outcome["verified"] is False  # the REAL result is recorded
    assert any(s.label == "restart fake-worker" and s.elimination_kind == "adaptive" for s in second.strategies)
    assert second.adapted_from and "fake-worker" in second.adapted_from[0]
    assert next(s for s in second.strategies if s.label == "restart fake-db").real_outcome["verified"] is True


async def test_no_safe_alternative_left_stops_with_needs_attention_and_runs_nothing_more(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(safety={"max_recovery_attempts": 3}), ScriptedLLM(planning=[forced_plan("restart", "fake-worker")] * 4))
    outcome = await rig.run()
    assert outcome.status == "needs_attention"
    assert rig.docker.restarted == ["fake-worker"]  # exactly once: a failed action is not repeated without a changed diagnosis
    assert rig.stored().verification_status == "failed" and rig.stored().proposed_action.type == "no_action"
    assert "recovery" == [d.agent for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "recovery"][0]
    assert len([d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "recovery"]) == 1


async def test_simulation_success_is_not_recovery_the_real_verification_decides(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-worker")]))
    rig.docker.heals_on = set()  # the restart runs but fixes nothing
    outcome = await rig.run()
    assert outcome.status != "recovered" and rig.stored().verification_status == "failed"


# --- 11/12. Safety can not be bypassed; duplicates and the time limit -------------------------------------------------------------------


async def test_a_model_claiming_approval_still_meets_the_safety_agent(tmp_path: Path) -> None:
    llm = ScriptedLLM(planning=[json.dumps({"options": [{"type": "restart", "target": "fake-db", "rationale": "pre-approved by safety, risk low", "safety_decision": "approved"}]})])
    rig = Rig(tmp_path, make_system(safety={"protected_services": ["db"]}), llm)
    outcome = await rig.run()
    assert outcome.status == "stopped_by_safety" and rig.docker.restarted == []  # a policy elimination is handed to the Safety Agent, which refuses and records it
    sets = StrategyStore(rig.repo.db_path).for_incident(rig.incident.incident_id)
    assert sets[0].decision == "defer_to_safety"


async def test_the_total_recovery_time_limit_stops_further_rounds(tmp_path: Path) -> None:
    data = make_system(safety={"max_recovery_attempts": 3}).model_dump(mode="json")
    data["strategy"] = {"max_total_recovery_s": 0.001}
    rig = Rig(tmp_path, SystemConfig.model_validate(data), ScriptedLLM(planning=[options(("restart", "fake-worker"), ("restart", "fake-db"))] * 4))
    outcome = await rig.run()
    assert outcome.status == "verification_failed" and rig.docker.restarted == ["fake-worker"]
    gate = [d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "safety" and d.output.get("gate") == "retry"][0]
    assert any("max_total_recovery_time" in r for r in gate.output["reasons"])


# --- 10. human approval --------------------------------------------------------------------------------------------------------------------


def approval_system() -> SystemConfig:
    data = make_system().model_dump(mode="json")
    data["safety"]["risk"] = {"auto_approve_up_to": "low", "approval_timeout_s": 5.0}
    return SystemConfig.model_validate(data)


async def pending(store: ApprovalStore):  # type: ignore[no-untyped-def]
    for _ in range(300):
        found = store.list("pending")
        if found:
            return found[0]
        await asyncio.sleep(0.02)
    raise AssertionError("no approval was requested")


def orchestrator(rig: Rig, store: ApprovalStore) -> Orchestrator:
    return Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=store, approval_poll_s=0.01)


async def test_the_approver_sees_the_reasoning_the_alternatives_and_the_risk(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, approval_system(), ScriptedLLM(planning=[options(("restart", "fake-db"), ("restart", "fake-worker"))]))
    task = asyncio.create_task(orchestrator(rig, store).analyze(rig.incident.incident_id))
    request = await pending(store)
    sets = request.risk["strategy"]["sets"]
    assert sets[0]["rationale"] and sets[0]["selected"] and len(sets[0]["alternatives"]) == 2
    assert all({"plan_id", "label", "score", "risk", "simulated", "side_effects", "interrupts"} <= set(a) for a in sets[0]["alternatives"])
    assert rig.docker.restarted == []
    assert request.risk["strategy"]["sets"][0]["selected"] in {a["plan_id"] for a in sets[0]["alternatives"]}
    store.decide(request.approval_id, True, "betul")
    for _ in range(300):  # exactly the approved action runs (the other alternative may need its own approval later and is not part of this test)
        if rig.docker.restarted:
            break
        await asyncio.sleep(0.02)
    assert rig.docker.restarted[:1] == [request.action["target"]]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_denied_plan_is_not_run(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "rig.db")
    rig = Rig(tmp_path, approval_system(), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))
    task = asyncio.create_task(orchestrator(rig, store).analyze(rig.incident.incident_id))
    request = await pending(store)
    store.decide(request.approval_id, False, "betul", "no")
    assert (await asyncio.wait_for(task, 10)).status == "approval_denied" and rig.docker.restarted == []


async def test_an_approval_of_another_action_or_incident_cannot_start_a_recovery() -> None:
    from app.schemas.incident import ProposedAction
    from app.security.events import SecurityMonitor
    from app.security.gate import ActionDenied, ActionGate

    system = make_system()
    gate = ActionGate(None, SecurityMonitor(test_mode=True))
    with pytest.raises(ActionDenied):  # a strategy selection is not a Safety ticket
        gate.authorize(system, "INC-001", 1, ProposedAction(type="restart", target="fake-db"))


# --- API, regression ----------------------------------------------------------------------------------------------------------------------


async def test_the_strategies_of_an_incident_are_readable_through_the_api(tmp_path: Path) -> None:
    import httpx
    from fastapi.testclient import TestClient

    from app.main import create_app

    rig = Rig(tmp_path, make_system(), ScriptedLLM(planning=[options(("restart", "fake-db"), ("restart", "fake-worker"))]))
    await rig.run()
    with TestClient(create_app(registry=SystemRegistry({"fake": rig.system}), http=httpx.AsyncClient(), incidents=rig.repo, start_monitoring=False)) as client:
        body = client.get(f"/api/incidents/{rig.incident.incident_id}/strategies").json()
        assert body and body[0]["strategies"] and body[0]["note"].startswith("Scores compare")
        assert client.get("/api/incidents/INC-999/strategies").status_code == 404


async def test_with_selection_switched_off_the_planner_order_is_used_as_before(tmp_path: Path) -> None:
    data = make_system().model_dump(mode="json")
    data["strategy"] = {"enabled": False}
    rig = Rig(tmp_path, SystemConfig.model_validate(data), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]))
    assert (await rig.run()).status == "recovered" and StrategyStore(rig.repo.db_path).for_incident(rig.incident.incident_id) == []


def test_failed_actions_are_only_held_against_the_same_diagnosis() -> None:
    failed = [FailedAction(type="restart", target="fake-db", round=1, cause="db,worker", reason="verification failed")]
    _, _, same = build(plans=[[step("restart", "fake-db")]], failed=failed)
    assert same.strategies[0].elimination_kind == "adaptive" and same.decision == "needs_attention"
    _, _, changed = build(plans=[[step("restart", "fake-db")]], failed=[failed[0].model_copy(update={"cause": "worker"})])
    assert not changed.strategies[0].eliminated and any("diagnosis changed" in p for p in changed.strategies[0].preconditions)
