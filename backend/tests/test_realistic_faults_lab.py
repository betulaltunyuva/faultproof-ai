"""Chaos Lab side of the three realistic faults: scenarios, fault drivers, the simulator's release copy, the predictive memory warning, memory signatures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters.system_registry import SystemRegistry
from app.chaos.catalog import load_catalog
from app.chaos.driver import DockerFaultDriver, DriverError
from app.chaos.lab import ChaosLab, LabError
from app.chaos.models import LabFault, LabScenario
from app.memory.signature import extract_signature
from app.predictive.assess import assess_system
from app.predictive.metrics import build_catalog, threshold_for
from app.predictive.model import Point, Series
from app.schemas.system import SimulationConfig
from app.simulation.simulator import Simulator, sandbox_system

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = SystemRegistry.from_directory(ROOT / "systems")
COMMERCE = REGISTRY.get("commerce-demo")
assert COMMERCE is not None
CATALOG = load_catalog(ROOT / "experiments" / "scenarios", ROOT / "experiments" / "lab_scenarios")


# --- scenarios ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scenario_id,category,roots,fault_types", [
    ("bad_deploy_order", "bad_deploy", ["order"], ["bad_deploy"]),
    ("pool_exhaustion_inventory", "resource_exhaustion", ["inventory"], ["pool_leak"]),
    ("memory_leak_order", "resource_exhaustion", ["order"], ["memory_leak"]),
    ("bad_deploy_with_redis_down", "multi_fault", ["redis", "order"], ["bad_deploy", "stop_container"]),
])
def test_the_new_scenarios_are_offered_with_the_right_ground_truth(scenario_id, category, roots, fault_types) -> None:  # type: ignore[no-untyped-def]
    scenario = CATALOG[scenario_id]
    assert (scenario.category, scenario.root_causes, [f.type for f in scenario.faults]) == (category, roots, fault_types)
    ChaosLab._validate_faults(scenario, COMMERCE)  # type: ignore[arg-type]  # every URL, container and release endpoint belongs to the system definition


def test_a_fault_must_name_what_it_needs() -> None:
    with pytest.raises(ValueError):
        LabFault(type="bad_deploy", service_url="http://127.0.0.1:8101")  # no version
    with pytest.raises(ValueError):
        LabFault(type="pool_leak", service_url="http://127.0.0.1:8102", container="demo-inventory")  # no leak rate
    with pytest.raises(ValueError):
        LabFault(type="memory_leak", service_url="http://127.0.0.1:8101", leak_per_request=100)  # no container
    assert LabFault(type="bad_deploy", service_url="http://127.0.0.1:8101", version="1.5.0").label() == "bad deploy 1.5.0 on http://127.0.0.1:8101"


def test_a_scenario_outside_the_system_definition_is_refused() -> None:
    wrong = LabScenario(id="x", title="x", category="bad_deploy", faults=[LabFault(type="bad_deploy", service_url="http://10.0.0.9:1", version="1.5.0")], root_causes=["order"])
    with pytest.raises(LabError):
        ChaosLab._validate_faults(wrong, COMMERCE)  # type: ignore[arg-type]
    leak = LabScenario(id="y", title="y", category="resource_exhaustion",
                       faults=[LabFault(type="memory_leak", service_url="http://127.0.0.1:8101", container="demo-redis-other", leak_per_request=10)], root_causes=["order"])
    with pytest.raises(LabError):
        ChaosLab._validate_faults(leak, COMMERCE)  # type: ignore[arg-type]


# --- the real driver, against a fake service ----------------------------------------------------------------------------


class FakeService:
    """The /release, /chaos, /health and /metrics of one demo service, enough for the driver."""

    def __init__(self) -> None:
        self.release = {"current": "1.4.0", "previous": None}
        self.chaos: dict[str, Any] = {"error_rate": 0.0, "latency_ms": 0, "leak_per_request": 0}
        self.pool_in_use = 0
        self.memory = (60e6, 256e6)
        self.restarts: list[str] = []
        self.down = False

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        req = httpx.Request(method, url)
        path = req.url.path
        if self.down:
            raise httpx.ConnectError("down", request=req)
        if path == "/release" and method == "GET":
            return httpx.Response(200, json=self.release, request=req)
        if path == "/release" and method == "POST":
            self.release = {"current": kwargs["json"]["version"], "previous": self.release["current"]}
            return httpx.Response(200, json=self.release, request=req)
        if path == "/release/rollback":
            self.release = {"current": self.release["previous"], "previous": self.release["current"]}
            return httpx.Response(200, json=self.release, request=req)
        if path == "/chaos" and method == "POST":
            self.chaos.update(kwargs["json"])
            return httpx.Response(200, json=self.chaos, request=req)
        if path == "/chaos" and method == "DELETE":
            self.chaos["leak_per_request"] = 0
            return httpx.Response(200, json=self.chaos, request=req)
        if path == "/chaos":
            return httpx.Response(200, json=self.chaos, request=req)
        if path == "/health":
            return httpx.Response(200, json={"pool": {"in_use": self.pool_in_use, "max": 10}}, request=req)
        if path == "/metrics":
            return httpx.Response(200, text=f'app_memory_usage_bytes{{service="order"}} {self.memory[0]}\napp_memory_limit_bytes{{service="order"}} {self.memory[1]}\n', request=req)
        return httpx.Response(404, request=req)


@pytest.fixture
def service(monkeypatch) -> FakeService:  # type: ignore[no-untyped-def]
    svc = FakeService()
    for verb in ("get", "post", "delete"):
        monkeypatch.setattr(httpx, verb, lambda url, _v=verb, **kw: svc.request(_v.upper(), url, **kw))
    return svc


def driver(monkeypatch) -> tuple[DockerFaultDriver, list[str]]:  # type: ignore[no-untyped-def]
    d = DockerFaultDriver({})
    calls: list[str] = []
    monkeypatch.setattr(DockerFaultDriver, "_docker", staticmethod(lambda *args: calls.append(" ".join(args))))
    return d, calls


def test_bad_deploy_is_injected_and_cleanup_rolls_back_exactly_once(service, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    d, _ = driver(monkeypatch)
    fault = LabFault(type="bad_deploy", service_url="http://127.0.0.1:8101", version="1.5.0")
    d.inject(fault)
    assert service.release["current"] == "1.5.0" and d.fault_active(fault) is True
    service.release = {"current": "1.4.0", "previous": "1.5.0"}  # the agents already rolled back
    assert d.fault_active(fault) is False
    d.clear(fault)
    assert service.release["current"] == "1.4.0"  # a cleanup after a repair must NOT roll back again (that would redeploy the bad release)
    service.release = {"current": "1.5.0", "previous": "1.4.0"}
    d.clear(fault)
    assert service.release["current"] == "1.4.0" and d.fault_active(fault) is False


def test_bad_deploy_cleanup_reports_a_release_that_cannot_be_removed(service, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    d, _ = driver(monkeypatch)
    fault = LabFault(type="bad_deploy", service_url="http://127.0.0.1:8101", version="1.5.0")
    service.release = {"current": "1.5.0", "previous": None}  # nothing to go back to
    with pytest.raises(DriverError):
        d.clear(fault)


def test_a_pool_leak_is_cleaned_up_by_a_restart_because_the_connections_stay_taken(service, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    d, docker_calls = driver(monkeypatch)
    fault = LabFault(type="pool_leak", service_url="http://127.0.0.1:8102", container="demo-inventory", leak_per_request=1)
    d.inject(fault)
    assert service.chaos["leak_per_request"] == 1 and d.fault_active(fault) is True
    service.pool_in_use = 10
    service.chaos["leak_per_request"] = 0  # the trigger is off (what rollback_config does) ...
    assert d.fault_active(fault) is True  # ... but the connections are still taken: the fault is still in effect
    d.clear(fault)
    assert docker_calls == ["restart demo-inventory"]


def test_a_pool_leak_the_agents_already_repaired_is_not_restarted_again(service, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    d, docker_calls = driver(monkeypatch)
    fault = LabFault(type="pool_leak", service_url="http://127.0.0.1:8102", container="demo-inventory", leak_per_request=1)
    d.inject(fault)
    service.chaos["leak_per_request"], service.pool_in_use = 0, 0  # a restart by the executor: new process, empty pool, trigger gone
    assert d.fault_active(fault) is False
    d.clear(fault)
    assert docker_calls == []


def test_a_memory_leak_that_killed_the_container_is_cleaned_up_by_starting_it_again(service, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    d, docker_calls = driver(monkeypatch)
    fault = LabFault(type="memory_leak", service_url="http://127.0.0.1:8101", container="demo-order", leak_per_request=400)
    d.inject(fault)
    service.down = True  # OOMKilled
    assert d.fault_active(fault) is True
    d.clear(fault)
    assert docker_calls == ["restart demo-order"]
    service.down, service.chaos["leak_per_request"], service.memory = False, 0, (62e6, 256e6)
    docker_calls.clear()
    assert d.fault_active(fault) is False
    d.clear(fault)
    assert docker_calls == []  # healthy memory, trigger off: nothing to restart


def test_memory_that_is_still_full_after_the_trigger_was_switched_off_is_restarted(service, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    d, docker_calls = driver(monkeypatch)
    fault = LabFault(type="memory_leak", service_url="http://127.0.0.1:8101", container="demo-order", leak_per_request=400)
    service.memory = (200e6, 256e6)
    d.clear(fault)
    assert docker_calls == ["restart demo-order"]


# --- the simulator copies the release state into its sandbox ------------------------------------------------------------


class SandboxApi:
    def __init__(self) -> None:
        self.release = {"current": "1.4.0", "previous": None}
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/release" and request.method == "POST":
            import json

            self.release = {"current": json.loads(request.content)["version"], "previous": self.release["current"]}
        elif request.url.path == "/release/rollback":
            self.release = {"current": self.release["previous"], "previous": self.release["current"]}
        return httpx.Response(200, json=self.release)


class FakeSandbox:
    endpoints = {"order": "http://sandbox-order", "gateway": "http://sandbox-gateway", "inventory": "http://sandbox-inventory", "redis": "http://sandbox-redis"}


def sim(api: SandboxApi) -> Simulator:
    return Simulator(None, httpx.AsyncClient(), None, sandbox_http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)))  # type: ignore[arg-type]


async def test_the_deployed_release_is_reproduced_in_the_sandbox_and_its_rollback_is_simulated() -> None:
    api = SandboxApi()
    config = COMMERCE.simulation  # type: ignore[union-attr]
    ssys = sandbox_system(COMMERCE, config, FakeSandbox())  # type: ignore[arg-type]
    assert str(ssys.service("order").release_url) == "http://sandbox-order/release"  # every URL points into the sandbox, none to the real system
    simulator = sim(api)
    problems = await simulator._reproduce(FakeSandbox(), config, [{"service": "order", "reproduce": "release", "release": "1.5.0"}], ssys)  # type: ignore[arg-type]
    assert problems == [] and api.release["current"] == "1.5.0"
    ok, detail = await simulator._apply(FakeSandbox(), ssys, config, {"action": {"type": "rollback_deployment", "target": "demo-order"}})  # type: ignore[arg-type]
    assert ok and "1.5.0 to 1.4.0" in detail and api.release["current"] == "1.4.0"


async def test_a_rollback_that_does_not_reach_the_previous_release_is_a_failed_step() -> None:
    api = SandboxApi()
    api.release = {"current": "1.5.0", "previous": "1.4.0"}
    simulator = sim(api)
    ssys = sandbox_system(COMMERCE, COMMERCE.simulation, FakeSandbox())  # type: ignore[arg-type, union-attr]
    original = api.handler
    api.handler = lambda r: httpx.Response(200, json=api.release) if r.url.path == "/release/rollback" else original(r)  # type: ignore[method-assign]
    simulator = sim(api)
    ok, detail = await simulator._apply(FakeSandbox(), ssys, COMMERCE.simulation, {"action": {"type": "rollback_deployment", "target": "demo-order"}})  # type: ignore[arg-type, union-attr]
    assert not ok and "expected 1.4.0" in detail


async def test_a_service_without_a_release_endpoint_is_reported_as_not_simulated() -> None:
    data = COMMERCE.model_dump(mode="json")  # type: ignore[union-attr]
    for s in data["services"]:
        s["release_url"] = None
    import asyncio

    from app.schemas.system import SystemConfig
    from app.simulation.models import CandidatePlan, PlanSimulation, Reproduction
    from app.simulation.simulator import RealState

    system = SystemConfig.model_validate(data)
    plan = CandidatePlan(plan_id="P1", label="rollback_deployment demo-order", source="test", steps=[{"step_id": "S1", "fault_ids": ["F1"], "action": {"type": "rollback_deployment", "target": "demo-order"}, "rationale": ""}])
    real = RealState(False, 500, None, ["order"], Reproduction(supported=True))
    out = await sim(SandboxApi()).simulate_plan(system, system.simulation, plan, [], real, asyncio.Event(), PlanSimulation(plan_id="P1", label=plan.label))  # type: ignore[arg-type]
    assert out.status == "UNSUPPORTED" and "NOT simulated" in out.summary


# --- predictive: the memory trend warns before the container is killed --------------------------------------------------


def test_the_live_definition_warns_early_about_a_memory_leak_and_never_starts_a_recovery() -> None:
    cfg = COMMERCE.predictive  # type: ignore[union-attr]
    now, step = 1_800_000_000.0, cfg.step_s
    spec = next(s for s in build_catalog(COMMERCE, cfg) if s.name == "memory_usage_ratio")  # type: ignore[arg-type]
    n_flat, n_leak = 36, 14  # 3 min of a steady 25 % baseline, then 70 s of a leak (up to ~70 % of the limit: the container is not dead yet)
    values = [0.25 + 0.002 * (i % 3) for i in range(n_flat)] + [0.25 + 0.45 * (i + 1) / n_leak for i in range(n_leak)]
    series = Series(service="order", metric="memory_usage_ratio", unit=spec.unit, direction=spec.direction, threshold=threshold_for(COMMERCE, spec, "order"),  # type: ignore[arg-type]
                    points=[Point(t=now - (len(values) - 1 - i) * step, v=v) for i, v in enumerate(values)])
    out = assess_system(COMMERCE, [series], cfg, now)  # type: ignore[arg-type]
    order = next(s for s in out.services if s.service == "order")
    assert order.level in ("MEDIUM", "HIGH"), order.summary
    assert any(sg.kind == "memory_growth" and sg.degrading for sg in order.signals)
    assert any("memory" in s.lower() for s in out.suggestions)
    steady = Series(service="order", metric="memory_usage_ratio", unit=spec.unit, direction=spec.direction, threshold=0.9,
                    points=[Point(t=now - (n_flat - 1 - i) * step, v=0.25 + 0.002 * (i % 3)) for i in range(n_flat)])
    assert next(s for s in assess_system(COMMERCE, [steady], cfg, now).services if s.service == "order").level == "LOW"  # type: ignore[arg-type]


# --- memory: the signature knows the new evidence ------------------------------------------------------------------------


def test_incident_signatures_carry_the_new_kinds_of_evidence() -> None:
    sig = extract_signature(["order"], [
        {"kind": "container", "id": "container:order:oom_killed", "summary": "x", "refers_to": ["order"]},
        {"kind": "change", "id": "change:order:deploy", "summary": "x", "refers_to": ["order"]},
        {"kind": "metric", "id": "metric:inventory:resource:connection_pool", "summary": "x", "refers_to": ["inventory"]},
    ])
    assert {"oom_killed", "recent_deploy", "saturated_connection_pool"} <= set(sig.error_kinds)


# --- fault analysis: a decisive signal is never pushed out by a pile of logs ---------------------------------------------


def test_the_deploy_of_an_independent_cause_stays_in_its_evidence_when_logs_pile_up() -> None:
    from datetime import datetime, timezone

    from app.agents.fault_analysis import MAX_EVIDENCE_PER_FAULT, analyze_faults
    from app.schemas.analysis import Evidence
    from app.schemas.incident import IncidentRecord

    now = datetime.now(timezone.utc)
    logs = [Evidence(id=f"order-LOG-{i}", kind="log", service="order", summary="bad_upstream_request", refers_to=["order"]) for i in range(MAX_EVIDENCE_PER_FAULT + 4)]
    change = Evidence(id="change:order:deploy", kind="change", service="order", summary="1.5.0 became active 40 s before the first error", refers_to=["order"])
    incident = IncidentRecord(incident_id="INC-001", system_id="commerce-demo", affected_services=["order", "gateway"], service_first_seen={"order": now.isoformat()}, detected_at=now.isoformat(), updated_at=now.isoformat())  # type: ignore[call-arg]
    found = analyze_faults(COMMERCE, incident, [*logs, change], {"order"}, [])  # type: ignore[arg-type]
    order = next(f for f in found.faults if f.root_cause == "order")
    assert order.evidence_ids[0] == "change:order:deploy" and len(order.evidence_ids) <= MAX_EVIDENCE_PER_FAULT


def test_docker_commands_run_with_stdin_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Started from a hidden PowerShell window (scripts/start_demo.ps1) the backend's `docker stop` never returned: a docker
    CLI that sees an interactive console may wait for Docker Desktop's CLI hooks. Every docker call gets a closed stdin."""
    import subprocess

    from app.experiments import stack

    calls: list[dict[str, Any]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(args, 0, stdout="true\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    DockerFaultDriver._docker("stop", "demo-redis")
    stack.docker("ps")
    assert [c["args"][:2] for c in calls] == [["docker", "stop"], ["docker", "ps"]]
    assert all(c.get("stdin") is subprocess.DEVNULL for c in calls)
