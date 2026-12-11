"""Counterfactual Recovery Simulator: engine (fake runtime + fake worlds, no Docker) and orchestrator integration.

The REAL system in these tests is a small fake of the commerce chain that records every request it receives: the isolation tests
assert that only GET requests ever reach it. Each sandbox is its own fake plant behind a fake runtime that records every create/destroy.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry, load_system_file
from app.agents.safety_agent import SafetyAgent
from app.database.incidents import IncidentRepository
from app.database.simulations import SimulationStore
from app.schemas.analysis import PlanStep
from app.schemas.incident import FaultState, IncidentRecord, ProposedAction
from app.schemas.system import SimulationConfig, SystemConfig
from app.simulation.candidates import multi_fault_candidates, single_fault_candidates
from app.simulation.compare import decide, rank_plans
from app.simulation.models import CandidatePlan, PlanSimulation, SafetyReview, SimulationReport
from app.simulation.runtime import PROJECT_RE, DockerComposeRuntime, Sandbox, SandboxError
from app.simulation.simulator import Simulator, sandbox_system
from app.tools.executor_client import ContainerInfo

pytestmark = pytest.mark.anyio
REPO = Path(__file__).resolve().parents[2]
CHAIN = ["gateway", "order", "inventory", "redis"]
PORTS = {"8100": "gateway", "8101": "order", "8102": "inventory"}


# --- fake worlds ---------------------------------------------------------------------------------------


class Plant:
    """gateway -> order -> inventory -> redis. Restarting a service clears its stopped state and its fault configuration (as in the demo)."""

    def __init__(self, stopped: set[str] | None = None, chaos: dict[str, float] | None = None) -> None:
        self.stopped = set(stopped or ())
        self.chaos = dict(chaos or {})  # service -> error_rate
        self.requests: list[tuple[str, str, str]] = []  # (method, service, path)

    def failing(self) -> bool:
        return bool(self.stopped & set(CHAIN)) or any(self.chaos.get(s) for s in CHAIN)

    def handle(self, svc: str, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, svc, request.url.path))
        if svc in self.stopped:
            raise httpx.ConnectError("connection refused")
        path = request.url.path
        if path == "/health":
            below = CHAIN[CHAIN.index(svc) + 1] if CHAIN.index(svc) + 1 < len(CHAIN) else None
            return httpx.Response(503 if below in self.stopped else 200)
        if path == "/chaos":
            if request.method == "POST":
                self.chaos[svc] = json.loads(request.content)["error_rate"]
            elif request.method == "DELETE":
                self.chaos.pop(svc, None)
            return httpx.Response(200, json={"error_rate": self.chaos.get(svc, 0.0), "latency_ms": 0})
        if path == "/checkout-test":
            return httpx.Response(502 if self.failing() else 200)
        return httpx.Response(404)


class SlowPlant(Plant):
    """A degradation instead of a failure: /chaos latency_ms slows a service down, every answer is still correct (below the thresholds)."""

    def __init__(self, slow: dict[str, int] | None = None) -> None:
        super().__init__()
        self.slow = dict(slow or {})  # service -> added latency in ms

    def delay_s(self, svc: str, request: httpx.Request) -> float:
        if request.url.path != "/checkout-test":
            return 0.0
        return sum(self.slow.get(s, 0) for s in CHAIN[CHAIN.index(svc):]) / 1000

    def handle(self, svc: str, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/chaos":
            return super().handle(svc, request)
        self.requests.append((request.method, svc, request.url.path))
        if request.method == "POST":
            self.slow[svc] = int(json.loads(request.content).get("latency_ms") or 0)
        elif request.method == "DELETE":
            self.slow.pop(svc, None)
        return httpx.Response(200, json={"error_rate": 0.0, "latency_ms": self.slow.get(svc, 0)})


class FakeRuntime:
    def __init__(self, real: Plant, *, fail_create: bool = False, create_delay_s: float = 0.0, docker_available: bool = True, leave_junk: bool = False) -> None:
        self.plants: dict[str, Plant] = {}
        self.created: list[str] = []
        self.destroyed: list[str] = []
        self.fail_create, self.create_delay_s, self.docker_available, self.leave_junk = fail_create, create_delay_s, docker_available, leave_junk
        self.real = real
        self.junk: list[str] = []

    async def available(self) -> tuple[bool, str]:
        return self.docker_available, "Docker is available" if self.docker_available else "Docker is not available (test)"

    async def create(self, project: str, config: SimulationConfig, http_services: list[str]) -> Sandbox:
        assert PROJECT_RE.fullmatch(project)
        self.created.append(project)
        self.plants[project] = SlowPlant() if isinstance(self.real, SlowPlant) else Plant()  # a fresh, healthy copy
        if self.create_delay_s:
            await asyncio.sleep(self.create_delay_s)
        if self.fail_create:
            raise SandboxError("docker compose up failed (test)")
        return Sandbox(project, {sid: f"http://{sid}.{project}.sim" for sid in http_services}, dict(config.services))

    async def stop(self, sandbox: Sandbox, service_id: str) -> None:
        self.plants[sandbox.project].stopped.add(service_id)

    async def restart(self, sandbox: Sandbox, service_id: str) -> None:
        plant = self.plants[sandbox.project]
        plant.stopped.discard(service_id)
        plant.chaos.pop(service_id, None)
        getattr(plant, "slow", {}).pop(service_id, None)

    async def destroy(self, project: str) -> bool:
        self.destroyed.append(project)
        return not self.leave_junk

    async def leftovers(self) -> list[str]:
        return list(self.junk)

    def sandbox_transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            sid, project = request.url.host.split(".")[:2]
            plant = self.plants[project]
            delay = plant.delay_s(sid, request) if isinstance(plant, SlowPlant) else 0.0
            if delay:
                await asyncio.sleep(delay)
            return plant.handle(sid, request)

        return httpx.MockTransport(handler)


class FakeExecutor:
    def __init__(self, real: Plant) -> None:
        self.real = real

    async def container_info(self, name: str) -> ContainerInfo:
        return ContainerInfo(name=name, exists=True, managed=True, in_allow_list=True, running=name.removeprefix("demo-") not in self.real.stopped)


def real_transport(real: Plant) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return real.handle(PORTS[str(request.url.port)], request)

    return httpx.MockTransport(handler)


def commerce(**overrides: Any) -> SystemConfig:
    data = load_system_file(REPO / "systems" / "commerce.yaml").model_dump(mode="json")
    data["simulation"].update({"requests": 5, "request_interval_s": 0, "verify_settle_s": 0, "verify_interval_s": 0.01, "recovery_timeout_s": 0.6,
                               "plan_timeout_s": 5, "total_timeout_s": 30, "startup_timeout_s": 2, **overrides})
    data["verification"].update({"settle_s": 0, "timeout_s": 0.5, "interval_s": 0.05})
    return SystemConfig.model_validate(data)


def incident(affected: list[str] | None = None, candidate: str = "order") -> IncidentRecord:
    from app.schemas.incident import RootCauseCandidate

    return IncidentRecord(
        incident_id="INC-001", system_id="commerce-demo", affected_services=affected or ["gateway", "order"], symptoms=["x"], detected_at="2026-12-04T10:00:00+00:00", updated_at="t",
        root_cause_candidates=[RootCauseCandidate(service=candidate, reason="r", evidence_ids=["e1"])],
    )


def plan(pid: str, *steps: tuple[str, str], faults: list[str] | None = None) -> CandidatePlan:
    items = [
        PlanStep(step_id=f"S{i}", fault_ids=faults or ["F1"], action=ProposedAction(type=kind, target=target), rationale="test").model_dump()
        for i, (kind, target) in enumerate(steps, start=1)
    ]
    return CandidatePlan(plan_id=pid, label=" -> ".join(f"{k} {t}" for k, t in steps), source="test", steps=items)


class Rig:
    def __init__(self, real: Plant, system: SystemConfig | None = None, **runtime_kwargs: Any) -> None:
        self.real = real
        self.system = system or commerce()
        self.runtime = FakeRuntime(real, **runtime_kwargs)
        self.sim = Simulator(self.runtime, httpx.AsyncClient(transport=real_transport(real)), FakeExecutor(real),  # type: ignore[arg-type]
                             sandbox_http=httpx.AsyncClient(transport=self.runtime.sandbox_transport()), settle_s=0)
        self.updates = 0

    async def run(self, candidates: list[CandidatePlan], faults: list[FaultState] | None = None, inc: IncidentRecord | None = None, multi: bool = False) -> SimulationReport:
        inc = inc or incident()
        faults = faults or [FaultState(fault_id="F1", root_cause="order", affected_services=["gateway", "order"])]
        safety = SafetyAgent(self.system, None)  # type: ignore[arg-type]
        reviews = {}
        for c in candidates:
            sim_v, real_v = safety.review_plan(c.steps, frozenset())
            reviews[c.plan_id] = (SafetyReview(approved=sim_v.approved, reasons=sim_v.reasons, checks=[x.as_dict() for x in sim_v.checks]),
                                  SafetyReview(approved=real_v.approved, reasons=real_v.reasons, checks=[x.as_dict() for x in real_v.checks]))
        report = SimulationReport(simulation_id="SIM-001-R1-test", incident_id=inc.incident_id, system_id=self.system.system_id, multi=multi, created_at="t")

        async def on_update(_: SimulationReport) -> None:
            self.updates += 1

        return await self.sim.run(self.system, inc, candidates, faults, reviews, report, on_update)


def by_id(report: SimulationReport, pid: str) -> PlanSimulation:
    return next(p for p in report.plans if p.plan_id == pid)


# --- 1. successful simulation, and isolation from the real system --------------------------------------------------------


async def test_a_successful_simulation_is_measured_verified_and_cleaned_up() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("rollback_config", "demo-order"))])
    p = by_id(report, "P1")
    assert p.status == "RECOVERED" and report.decision == "apply_selected" and report.selected_plan_id == "P1"
    assert p.before is not None and p.before.success is False and p.before.error_rate == 1.0  # measured before ...
    assert p.after is not None and p.after.success is True and p.after.error_rate == 0.0 and p.after.p95_s is not None  # ... and after
    assert p.verification and p.verification["verified"] and p.recovery_time_s is not None
    assert [c.repaired for c in p.fault_checks] == [True]
    # where the time went, phase by phase, in order; together they make up the plan's duration
    assert list(p.phases) == ["start", "healthy", "reproduce", "measure_before", "apply", "verify", "measure_after", "fault_checks", "cleanup"]
    assert all(v >= 0 for v in p.phases.values()) and sum(p.phases.values()) <= (p.duration_s or 0) + 0.2
    assert rig.runtime.created == rig.runtime.destroyed and len(rig.runtime.created) == 1 and p.cleaned_up is True


async def test_the_real_system_is_only_ever_read_never_changed() -> None:
    real = Plant(stopped={"redis"}, chaos={"order": 1.0})
    rig = Rig(real)
    await rig.run([plan("P1", ("restart", "demo-redis"), ("rollback_config", "demo-order"))], multi=True)
    assert real.requests and {m for m, _, _ in real.requests} == {"GET"}
    assert real.stopped == {"redis"} and real.chaos == {"order": 1.0}  # not a single thing in the real system changed
    assert all(s in ("gateway", "order", "inventory") for _, s, _ in real.requests)


def test_a_sandbox_copy_of_the_system_definition_cannot_reach_the_real_system() -> None:
    system = commerce()
    sandbox = Sandbox("fpsim-0123abcd", {"gateway": "http://127.0.0.1:50001", "order": "http://127.0.0.1:50002"}, {})
    copy = sandbox_system(system, system.simulation, sandbox) if False else None  # entry service must have an endpoint: use a full set below
    sandbox = Sandbox("fpsim-0123abcd", {"gateway": "http://127.0.0.1:50001"}, {})
    copy = sandbox_system(system, system.simulation, sandbox)  # type: ignore[arg-type]
    urls = [str(u) for s in copy.services for u in (s.base_url, s.health_url, s.logs_url) if u]
    assert urls and all(u.startswith("http://127.0.0.1:50001") for u in urls)  # order/inventory had no sandbox endpoint: no URL left at all
    assert copy.prometheus_url is None and copy.tracing is None and copy.simulation is None
    assert str(copy.verification.endpoint) == "http://127.0.0.1:50001/checkout-test"
    assert copy.service("order").health_url is None  # type: ignore[union-attr]


# --- 2. failed simulation, 3. comparison, 10. selection -----------------------------------------------------------------


async def test_a_plan_that_does_not_help_fails_and_nothing_is_applied() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("restart", "demo-gateway"))])
    p = by_id(report, "P1")
    assert p.status == "FAILED" and p.after is not None and p.after.success is False and not any(c.repaired for c in p.fault_checks)
    assert report.decision == "stop_automatic" and report.selected_plan_id is None and "no automatic action" in report.rationale


async def test_two_alternatives_are_compared_and_the_better_one_is_chosen_with_reasons() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("restart", "demo-gateway")), plan("P2", ("restart", "demo-order")), plan("P3", ("rollback_config", "demo-order"))])
    assert {p.plan_id: p.status for p in report.plans} == {"P1": "FAILED", "P2": "RECOVERED", "P3": "RECOVERED"}
    assert [r.plan_id for r in report.ranking] == ["P3", "P2", "P1"]  # both recover; the config rollback is the lower-risk action
    assert report.selected_plan_id == "P3" and "riskier than P3" in report.ranking[1].reason
    assert len(rig.runtime.created) == 3 and set(rig.runtime.created) == set(rig.runtime.destroyed)  # one sandbox per plan, all removed


async def test_alternatives_are_simulated_side_by_side_up_to_max_parallel_with_the_same_result() -> None:
    """MTTR: the candidate plans are independent (one sandbox each), so they run in parallel; the ranking and decision do not change."""
    plans = [plan("P1", ("restart", "demo-gateway")), plan("P2", ("restart", "demo-order")), plan("P3", ("rollback_config", "demo-order"))]
    for parallel, limit in ((1, 1), (2, 2), (3, 3), (5, 3)):
        rig = Rig(Plant(chaos={"order": 1.0}), create_delay_s=0.2)
        rig.sim._slots = asyncio.Semaphore(parallel)
        live, peak = set(), 0
        create, destroy = rig.runtime.create, rig.runtime.destroy

        async def counting_create(project: str, *a: Any, _create=create, **k: Any) -> Sandbox:
            nonlocal peak
            live.add(project)
            peak = max(peak, len(live))
            return await _create(project, *a, **k)

        async def counting_destroy(project: str, _destroy=destroy) -> bool:
            live.discard(project)
            return await _destroy(project)

        rig.runtime.create, rig.runtime.destroy = counting_create, counting_destroy  # type: ignore[method-assign]
        report = await rig.run(plans)
        assert peak == limit  # sandboxes that existed at the same time: never more than max_parallel, and as many as there are plans
        assert {p.plan_id: p.status for p in report.plans} == {"P1": "FAILED", "P2": "RECOVERED", "P3": "RECOVERED"}
        assert report.selected_plan_id == "P3" and set(rig.runtime.created) == set(rig.runtime.destroyed) and len(rig.runtime.created) == 3 and not live


def test_sandbox_ports_are_never_handed_out_twice_while_in_use() -> None:
    from app.simulation import runtime

    ports = [runtime._free_port() for _ in range(50)]
    assert len(set(ports)) == 50
    runtime._RESERVED.difference_update(ports)


def test_ranking_prefers_success_then_risk_then_side_effects_and_never_invents_missing_numbers() -> None:
    def sim(pid: str, status: str, risk: int | None, effects: int = 0, time_s: float | None = None) -> PlanSimulation:
        return PlanSimulation(plan_id=pid, label=pid, status=status, risk_points=risk, side_effects=["x"] * effects, recovery_time_s=time_s)  # type: ignore[arg-type]

    plans = [sim("A", "RECOVERED", 3, 0, 5), sim("B", "RECOVERED", 3, 1, 1), sim("C", "FAILED", 0), sim("D", "RECOVERED", 3, 0, None), sim("E", "INCONCLUSIVE", 0)]
    assert [r.plan_id for r in rank_plans(plans)] == ["A", "D", "B", "C", "E"]  # D has no measured time: it sorts after A, it is not assumed fast
    assert [r.sufficient for r in rank_plans(plans)] == [True, True, True, False, False]


# --- 4. multi-fault, 5. partial recovery -------------------------------------------------------------------------------


MULTI_FAULTS = [
    FaultState(fault_id="F1", root_cause="redis", affected_services=["redis", "inventory", "order", "gateway"]),
    FaultState(fault_id="F2", root_cause="order", affected_services=["order", "gateway"]),
]


async def test_two_independent_faults_are_recovered_only_when_both_are_repaired() -> None:
    rig = Rig(Plant(stopped={"redis"}, chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("restart", "demo-redis"), ("rollback_config", "demo-order"))], MULTI_FAULTS, multi=True)
    p = by_id(report, "P1")
    assert p.status == "RECOVERED" and {c.fault_id: c.repaired for c in p.fault_checks} == {"F1": True, "F2": True}
    assert [s.status for s in p.step_results] == ["executed", "executed"]


async def test_repairing_only_one_of_two_faults_is_partial_never_full() -> None:
    rig = Rig(Plant(stopped={"redis"}, chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("restart", "demo-redis"))], MULTI_FAULTS, multi=True)
    p = by_id(report, "P1")
    assert p.status == "PARTIALLY_RECOVERED" and {c.fault_id: c.repaired for c in p.fault_checks} == {"F1": True, "F2": False}
    assert p.after is not None and p.after.success is False and "1 of 2" in p.summary
    assert report.decision == "stop_automatic"  # a partial recovery is not good enough to proceed automatically


async def test_a_step_that_repairs_the_other_fault_as_a_side_effect_is_reported() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}, stopped={"inventory"}))
    faults = [FaultState(fault_id="F1", root_cause="inventory", affected_services=["inventory", "order", "gateway"]), FaultState(fault_id="F2", root_cause="order", affected_services=["order", "gateway"])]
    report = await rig.run([plan("P1", ("restart", "demo-inventory"), ("restart", "demo-order"))], faults, multi=True)
    p = by_id(report, "P1")
    assert p.status == "RECOVERED"
    assert any("changed F2" in e for e in p.side_effects)  # restarting inventory made order's health come back: measured, not assumed


def test_multi_fault_candidates_swap_in_alternatives_and_keep_the_dependency_order() -> None:
    steps = [
        PlanStep(step_id="S1", fault_ids=["F1"], action=ProposedAction(type="restart", target="demo-redis"), rationale="r", alternatives=[{"type": "no_action", "target": None}]),
        PlanStep(step_id="S2", fault_ids=["F2"], action=ProposedAction(type="restart", target="demo-order"), rationale="r",
                 alternatives=[{"type": "rollback_config", "target": "demo-order", "rationale": "revert"}], depends_on=["S1"]),
    ]
    plans = multi_fault_candidates(steps, 3)
    assert [p.plan_id for p in plans] == ["P1", "P2"] and [s["step_id"] for s in plans[1].steps] == ["S1", "S2"]
    assert plans[1].steps[0]["action"]["target"] == "demo-redis" and plans[1].steps[1]["action"]["type"] == "rollback_config"  # no_action is never an alternative
    options = [{"type": "restart", "target": "demo-order"}, {"type": "no_action", "target": None}, {"type": "restart", "target": "demo-order"}, {"type": "rollback_config", "target": "demo-order"}]
    assert [p.label for p in single_fault_candidates(options, "F1", 3)] == ["restart demo-order", "rollback_config demo-order"]


# --- 6. unsafe plans, 9. overlapping interventions --------------------------------------------------------------------


async def test_an_unsafe_plan_is_rejected_by_safety_and_never_simulated() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}))
    bad = [plan("P1", ("restart", "fp-prometheus")), plan("P2", ("rollback_config", "demo-redis")), plan("P3", ("restart", "demo-order"))]
    report = await rig.run(bad)
    assert [p.status for p in report.plans] == ["REJECTED", "REJECTED", "RECOVERED"]
    assert len(rig.runtime.created) == 1  # only the permitted plan got a sandbox
    assert "is not a known action on a service" in by_id(report, "P1").summary and "rollback_config" in by_id(report, "P2").summary
    assert report.selected_plan_id == "P3"


async def test_when_every_plan_is_unsafe_nothing_runs_and_automatic_action_stops() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("restart", "fp-jaeger"))])
    assert rig.runtime.created == [] and report.decision == "stop_automatic"


def test_overlapping_steps_on_one_service_and_busy_targets_are_refused() -> None:
    safety = SafetyAgent(commerce(), None)  # type: ignore[arg-type]
    overlap = plan("P1", ("restart", "demo-order"), ("rollback_config", "demo-order"))
    sim_v, real_v = safety.review_plan(overlap.steps)
    assert not sim_v.approved and not real_v.approved and any(c.rule == "no_overlapping_steps" and not c.passed for c in sim_v.checks)
    ok = plan("P2", ("restart", "demo-order"))
    assert safety.review_plan(ok.steps)[0].approved and safety.review_plan(ok.steps)[1].approved
    sim_v, real_v = safety.review_plan(ok.steps, frozenset({"demo-order"}))  # another recovery is working on it in the REAL system
    assert sim_v.approved and not real_v.approved and any(c.rule == "target_not_busy" and not c.passed for c in real_v.checks)


# --- 7. errors, honest "cannot tell", 8. timeout / cancel / cleanup -------------------------------------------------------------


async def test_an_error_in_the_sandbox_is_reported_as_error_cleaned_up_and_never_as_success() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}), fail_create=True)
    report = await rig.run([plan("P1", ("restart", "demo-order"))])
    p = by_id(report, "P1")
    assert p.status == "ERROR" and "failed" in p.summary and p.cleaned_up is True and rig.runtime.created == rig.runtime.destroyed
    assert report.decision == "proceed_unsimulated" and "WITHOUT simulation evidence" in report.rationale  # this system allows the unchanged pipeline
    blocked = Rig(Plant(chaos={"order": 1.0}), commerce(on_unsupported="block"), fail_create=True)
    assert (await blocked.run([plan("P1", ("restart", "demo-order"))])).decision == "stop_automatic"


async def test_a_part_of_the_failure_that_cannot_be_reproduced_caps_the_result_at_partial() -> None:
    class HiddenCause(Plant):  # inventory is unhealthy in the real system for a reason that cannot be read (nothing stopped, no fault configuration)
        def handle(self, svc: str, request: httpx.Request) -> httpx.Response:
            if svc == "inventory" and request.url.path == "/health":
                self.requests.append((request.method, svc, request.url.path))
                return httpx.Response(503)
            return super().handle(svc, request)

    rig = Rig(HiddenCause(chaos={"order": 1.0}))
    report = await rig.run([plan("P1", ("rollback_config", "demo-order"))])
    p = by_id(report, "P1")
    assert p.status == "PARTIALLY_RECOVERED" and "not reproducible" in p.summary and "inventory" in p.summary  # the sandbox looks fine; the claim stays modest
    assert any("inventory" in n for n in p.not_measured) and report.decision == "stop_automatic"


async def test_a_fault_that_cannot_be_reproduced_is_inconclusive_not_a_success() -> None:
    class Invisible(Plant):  # the real system fails, but nothing about it can be read (like latency added on a network link)
        def handle(self, svc: str, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/checkout-test":
                self.requests.append((request.method, svc, request.url.path))
                return httpx.Response(502)
            return super().handle(svc, request)

    rig = Rig(Invisible())
    report = await rig.run([plan("P1", ("restart", "demo-order"))])
    p = by_id(report, "P1")
    assert p.status == "INCONCLUSIVE" and "could not be reproduced" in p.summary and report.reproduction is not None and report.reproduction.supported is False
    assert p.step_results == [] and report.decision == "proceed_unsimulated"  # nothing was "recovered" in a sandbox that never had the fault


def inventory_fault() -> tuple[list[FaultState], IncidentRecord]:
    return [FaultState(fault_id="F1", root_cause="inventory", affected_services=["inventory"])], incident(["inventory"], "inventory")


async def test_a_degradation_below_the_thresholds_is_measured_against_the_sandbox_baseline_and_recovered() -> None:
    # every answer is correct and fast enough for the thresholds: only a measurement against the sandbox's own normal shows the fault
    real = SlowPlant(slow={"inventory": 150})
    rig = Rig(real)
    faults, inc = inventory_fault()
    report = await rig.run([plan("P1", ("rollback_config", "demo-inventory")), plan("P2", ("restart", "demo-gateway"))], faults, inc)
    good, useless = by_id(report, "P1"), by_id(report, "P2")
    assert good.baseline is not None and good.before is not None and good.after is not None
    assert good.before.success is True  # the transaction works with the fault: it is a degradation, not a failure
    assert good.before.p95_s - good.baseline.p95_s >= 0.1  # type: ignore[operator] - reproduced: measurably slower than its own baseline
    assert good.status == "RECOVERED" and "degradation is gone" in good.summary and [c.repaired for c in good.fault_checks] == [True]
    assert good.after.p95_s <= good.baseline.p95_s + rig.system.monitoring.anomaly.min_latency_change_s  # type: ignore[operator]
    assert useless.status == "FAILED" and "stayed degraded" in useless.summary and [c.repaired for c in useless.fault_checks] == [False]
    assert report.decision == "apply_selected" and report.selected_plan_id == "P1"
    assert list(good.phases)[:4] == ["start", "healthy", "measure_baseline", "reproduce"]
    assert {m for m, _, _ in real.requests} == {"GET"} and real.slow == {"inventory": 150}  # the real system was only read


async def test_a_degradation_the_sandbox_does_not_show_is_inconclusive_never_a_success() -> None:
    # 10 ms more is below the system's own 'meaningful change' (50 ms): nothing to compare a repair against
    faults, inc = inventory_fault()
    report = await Rig(SlowPlant(slow={"inventory": 10})).run([plan("P1", ("rollback_config", "demo-inventory"))], faults, inc)
    p = by_id(report, "P1")
    assert p.status == "INCONCLUSIVE" and "not measurably slower" in p.summary and p.step_results == []
    assert report.decision == "proceed_unsimulated"  # exactly what happened before degradations were simulated at all


def test_worse_than_uses_the_margins_and_treats_a_missing_measurement_as_worse() -> None:
    from app.simulation.models import Metrics
    from app.simulation.simulator import worse_than

    base = Metrics(requests=5, error_rate=0.0, p95_s=0.10, success=True)
    assert not worse_than(Metrics(requests=5, error_rate=0.0, p95_s=0.14, success=True), base, 0.05, 0.02)
    assert worse_than(Metrics(requests=5, error_rate=0.0, p95_s=0.16, success=True), base, 0.05, 0.02)
    assert worse_than(Metrics(requests=5, error_rate=0.04, p95_s=0.10, success=True), base, 0.05, 0.02)
    assert worse_than(Metrics(requests=5, error_rate=0.0, p95_s=None, success=False), base, 0.05, 0.02) and worse_than(None, base, 0.05, 0.02)


async def test_without_docker_the_plans_are_unsupported_and_no_sandbox_is_attempted() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}), docker_available=False)
    report = await rig.run([plan("P1", ("restart", "demo-order"))])
    assert by_id(report, "P1").status == "UNSUPPORTED" and rig.runtime.created == []


async def test_a_healthy_real_system_has_nothing_to_simulate() -> None:
    report = await Rig(Plant()).run([plan("P1", ("restart", "demo-order"))])
    assert by_id(report, "P1").status == "INCONCLUSIVE" and "nothing to reproduce" in by_id(report, "P1").summary


async def test_a_simulation_that_takes_too_long_is_stopped_and_its_sandbox_removed() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}), commerce(plan_timeout_s=0.2), create_delay_s=5.0)
    report = await rig.run([plan("P1", ("restart", "demo-order"))])
    p = by_id(report, "P1")
    assert p.status == "TIMEOUT" and p.cleaned_up is True and rig.runtime.created == rig.runtime.destroyed


async def test_the_total_time_budget_stops_the_remaining_plans() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}), commerce(total_timeout_s=0.2), create_delay_s=0.3)
    report = await rig.run([plan("P1", ("restart", "demo-order")), plan("P2", ("rollback_config", "demo-order"))])
    assert [p.status for p in report.plans] == ["RECOVERED", "TIMEOUT"] and len(rig.runtime.created) == 1 and "used up" in report.plans[1].summary


async def test_a_cancelled_simulation_stops_cleans_up_and_blocks_automatic_action() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}), create_delay_s=0.3)
    task = asyncio.create_task(rig.run([plan("P1", ("restart", "demo-order")), plan("P2", ("rollback_config", "demo-order"))]))
    await asyncio.sleep(0.1)
    assert rig.sim.is_running("INC-001") and rig.sim.cancel("INC-001")
    report = await task
    assert [p.status for p in report.plans] == ["CANCELLED", "CANCELLED"] and report.status == "cancelled" and report.decision == "stop_automatic"
    assert rig.runtime.created == rig.runtime.destroyed and not rig.sim.running_sandboxes and not rig.sim.cancel("INC-001")


async def test_a_task_cancelled_from_outside_still_removes_its_sandbox() -> None:
    rig = Rig(Plant(chaos={"order": 1.0}), create_delay_s=5.0)
    task = asyncio.create_task(rig.run([plan("P1", ("restart", "demo-order"))]))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert rig.runtime.created and set(rig.runtime.created) == set(rig.runtime.destroyed)


async def test_leftover_sandboxes_of_a_killed_backend_are_removed_at_startup_and_only_those() -> None:
    rig = Rig(Plant())
    rig.runtime.junk = ["fpsim-deadbeef"]
    assert await rig.sim.cleanup_leftovers() == ["fpsim-deadbeef"] and rig.runtime.destroyed == ["fpsim-deadbeef"]


# --- the runtime's own guards (no Docker needed: they refuse before any command runs) ------------------------------------


async def test_the_runtime_refuses_anything_that_is_not_a_simulation_project() -> None:
    runtime = DockerComposeRuntime()
    for name in ("faultproof", "fpsim-xyz", "fpsim-0123abcd; rm -rf /", "demo-order", ""):
        with pytest.raises(SandboxError):
            await runtime.destroy(name)
        with pytest.raises(SandboxError):
            await runtime.create(name, commerce().simulation, [])  # type: ignore[arg-type]


async def test_the_runtime_refuses_a_compose_file_outside_the_repository(tmp_path: Path) -> None:
    outside = tmp_path / "evil.yaml"
    outside.write_text("services: {}")
    runtime = DockerComposeRuntime(repo_root=tmp_path / "repo")
    (tmp_path / "repo").mkdir()
    with pytest.raises(SandboxError):
        await runtime.create("fpsim-0123abcd", commerce(compose_file="evil.yaml").simulation, [])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        commerce(compose_file="../evil.yaml")  # the configuration itself refuses path escapes


def test_the_sandbox_compose_file_cannot_collide_with_or_touch_the_real_stack() -> None:
    import yaml

    data = yaml.safe_load((REPO / "compose.sim.yaml").read_text(encoding="utf-8"))
    assert data["name"] == "fpsim"
    for name, svc in data["services"].items():
        assert "container_name" not in svc, name  # generated per project: can never equal demo-*
        assert "faultproof.managed" not in (svc.get("labels") or {}), name  # the recovery executor refuses these containers
        assert svc["labels"]["faultproof.sim"] == "true" and svc["pull_policy"] == "never" and svc["mem_limit"] and svc["pids_limit"], name
        assert "volumes" not in svc and "network_mode" not in svc and "privileged" not in svc, name
        assert all(str(p).startswith("127.0.0.1:") for p in svc.get("ports", [])), name
    assert set(data["services"]) == set(commerce().simulation.services.values())


# --- orchestrator integration (fake simulator: the decision logic of the stage, not the engine) -------------------------------


class FakeSimulator:
    def __init__(self, decision: str, selected: str | None = None) -> None:
        self.decision, self.selected, self.calls = decision, selected, []

    async def run(self, system, inc, candidates, faults, reviews, report, on_update):  # type: ignore[no-untyped-def]
        self.calls.append([c.plan_id for c in candidates])
        def full(c: CandidatePlan) -> PlanSimulation:  # a winning plan carries the measurements that justify it (the orchestrator refuses reports without them)
            from app.simulation.models import FaultCheck, Metrics

            win = c.plan_id == self.selected
            return PlanSimulation(
                plan_id=c.plan_id, label=c.label, status="RECOVERED" if win else "FAILED", safety=SafetyReview(approved=True),
                before=Metrics(requests=5, error_rate=1.0, p95_s=0.1, success=False), after=Metrics(requests=5, error_rate=0.0 if win else 1.0, p95_s=0.1, success=win),
                verification={"verified": win, "summary": "test"}, fault_checks=[FaultCheck(fault_id="F1", root_cause="db", reproduced=True, repaired=win)],
                cleaned_up=True, sandbox_project="fpsim-00000000",
            )

        report.plans = [full(c) for c in candidates]
        report.decision, report.selected_plan_id, report.status, report.rationale = self.decision, self.selected, "completed", "test decision"  # type: ignore[assignment]
        return report


def with_simulation(system: SystemConfig, enabled: bool = True) -> SystemConfig:
    data = system.model_dump(mode="json")
    data["simulation"] = {"enabled": enabled, "entry_service": "api", "entry_path": "/check", "services": {"api": "api", "db": "db"}}
    data["strategy"] = {"enabled": False}  # these tests exercise the simulator + Safety on the planner's own options; strategy selection has its own tests (test_strategy.py)
    return SystemConfig.model_validate(data)


def two_option_plan() -> str:
    return json.dumps({"options": [
        {"type": "restart", "target": "fake-db", "rationale": "the database is down"},
        {"type": "restart", "target": "fake-api", "rationale": "restart the api instead"},
    ]})


async def test_the_selected_simulated_plan_replaces_the_planners_first_choice_before_the_real_safety_review(tmp_path: Path) -> None:
    from tests.test_multi_fault import MultiRig, TwoFaultWorld, ScriptedLLM

    from app.agents.orchestrator import Orchestrator

    rig = MultiRig(tmp_path, with_simulation(MultiRig(tmp_path).system), ScriptedLLM(planning=[two_option_plan()]), world=TwoFaultWorld(db=True, api=False))
    sim = FakeSimulator("apply_selected", "P2")
    orch = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01, simulator=sim, simulations=SimulationStore(tmp_path / "m.db"))
    await orch.analyze(rig.incident_id)
    assert sim.calls == [["P1", "P2"]]  # the planner's two acting options became the two candidates
    safety = rig.decisions("safety")[0]
    assert safety.input_summary["proposed_action"]["target"] == "fake-api"  # the real Safety review saw the SIMULATED winner, and still reviewed it itself
    assert "checks" in safety.output
    stored = SimulationStore(tmp_path / "m.db").for_incident(rig.incident_id)
    assert len(stored) == 1 and stored[0].decision == "apply_selected"


async def test_when_no_simulated_plan_is_good_enough_nothing_is_executed(tmp_path: Path) -> None:
    from tests.test_multi_fault import MultiRig, TwoFaultWorld, ScriptedLLM

    from app.agents.orchestrator import Orchestrator

    rig = MultiRig(tmp_path, with_simulation(MultiRig(tmp_path).system), ScriptedLLM(planning=[two_option_plan()]), world=TwoFaultWorld(db=True, api=False))
    orch = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01,
                        simulator=FakeSimulator("stop_automatic"), simulations=SimulationStore(tmp_path / "m.db"))
    outcome = await orch.analyze(rig.incident_id)
    assert outcome.status == "needs_attention" and rig.decisions("recovery") == [] and rig.decisions("safety") == []
    assert rig.docker.restarted == []


async def test_a_simulation_never_replaces_the_real_safety_review_even_for_a_winning_plan(tmp_path: Path) -> None:
    from tests.test_multi_fault import MultiRig, TwoFaultWorld, ScriptedLLM

    from app.agents.orchestrator import Orchestrator

    system = with_simulation(MultiRig(tmp_path).system)
    data = system.model_dump(mode="json")
    data["safety"]["protected_services"] = ["api"]  # the winner targets a protected service: the real review must still refuse it
    system = SystemConfig.model_validate(data)
    rig = MultiRig(tmp_path, system, ScriptedLLM(planning=[two_option_plan()]), world=TwoFaultWorld(db=True, api=False))
    orch = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01,
                        simulator=FakeSimulator("apply_selected", "P2"), simulations=SimulationStore(tmp_path / "m.db"))
    outcome = await orch.analyze(rig.incident_id)
    assert outcome.status == "stopped_by_safety" and rig.docker.restarted == []


async def test_multi_fault_incident_goes_through_the_simulation_and_stops_when_it_says_so(tmp_path: Path) -> None:
    from tests.test_multi_fault import MultiRig, ScriptedLLM, forced_plan

    from app.agents.orchestrator import Orchestrator

    rig = MultiRig(tmp_path, with_simulation(MultiRig(tmp_path).system), ScriptedLLM(planning=[forced_plan("restart", "fake-db"), forced_plan("restart", "fake-api")]))
    sim = FakeSimulator("stop_automatic")
    orch = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01, simulator=sim, simulations=SimulationStore(tmp_path / "m.db"))
    outcome = await orch.analyze(rig.incident_id)
    stored = rig.stored()
    assert sim.calls and outcome.status == "needs_attention" and rig.docker.restarted == []
    assert stored.faults and {f.status for f in stored.faults} == {"needs_attention"} and stored.recovery_state == "NEEDS_ATTENTION"  # never FULLY_RECOVERED


async def test_proceed_unsimulated_and_a_disabled_simulation_leave_the_earlier_pipeline_untouched(tmp_path: Path) -> None:
    from tests.test_multi_fault import MultiRig, TwoFaultWorld, ScriptedLLM, forced_plan

    from app.agents.orchestrator import Orchestrator

    for enabled, decision in ((True, "proceed_unsimulated"), (False, "apply_selected")):
        sub = tmp_path / f"{enabled}"
        sub.mkdir()
        rig = MultiRig(sub, with_simulation(MultiRig(sub).system, enabled), ScriptedLLM(planning=[forced_plan("restart", "fake-db")]), world=TwoFaultWorld(db=True, api=False))
        sim = FakeSimulator(decision, "P1")
        orch = Orchestrator(SystemRegistry({"fake": rig.system}), rig.http, rig.repo, rig.llm, rig.executor, approvals=rig.approvals, approval_poll_s=0.01, simulator=sim, simulations=SimulationStore(sub / "m.db"))
        await orch.analyze(rig.incident_id)
        assert [d.agent for d in rig.repo.list_decisions(rig.incident_id)][:6] == ["diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"][:6]
        assert (len(sim.calls) == 1) == enabled  # a disabled system is never simulated
        assert rig.docker.restarted == ["fake-db"]


def test_decide_without_candidates_and_the_store_round_trip(tmp_path: Path) -> None:
    config = commerce().simulation
    assert decide([], config)[0] == "proceed_unsimulated"  # type: ignore[arg-type]
    store = SimulationStore(tmp_path / "s.db")
    report = SimulationReport(simulation_id="SIM-001-R1-aaaa", incident_id="INC-001", system_id="commerce-demo", created_at="t", plans=[PlanSimulation(plan_id="P1", label="x", status="RECOVERED")])
    store.save(report)
    assert store.get("SIM-001-R1-aaaa").plans[0].status == "RECOVERED"  # type: ignore[union-attr]
    assert store.mark_interrupted() == 1 and store.get("SIM-001-R1-aaaa").status == "error"  # type: ignore[union-attr]
    assert store.for_incident("INC-001")[0].decision == "stop_automatic"
