"""Zero-code agent transfer: the third system (file processing) is handled by the unchanged agents, driven only by systems/file_processing.yaml.

Mock-based (no Docker, no network). A real-Docker run is a separate, reported experiment.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.adapters.system_registry import SystemRegistry
from app.agents.fault_analysis import analyze_faults
from app.agents.safety_agent import SafetyAgent
from app.chaos.catalog import load_catalog
from app.schemas.analysis import Evidence
from app.schemas.incident import IncidentRecord
from app.slo.evaluator import WindowStats, evaluate_slo

REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.anyio
FP = "file-processing-demo"
OPENED = "2026-01-01T00:00:00.000+00:00"


@pytest.fixture(scope="module")
def registry() -> SystemRegistry:
    return SystemRegistry.from_directory(REPO / "systems")


@pytest.fixture(scope="module")
def fp(registry: SystemRegistry):  # type: ignore[no-untyped-def]
    return registry.get(FP)


def incident(affected: list[str]) -> IncidentRecord:
    return IncidentRecord(incident_id="INC-001", system_id=FP, affected_services=affected, detected_at=OPENED, updated_at=OPENED)


def dep_down(caller: str, dep: str) -> Evidence:
    return Evidence(id=f"metric:{caller}:dependency_up:{dep}", kind="metric", service=caller, summary=f"dependency_up{{{caller},{dep}}} = 0", refers_to=[caller, dep])


def log(service: str, n: int, event: str) -> Evidence:
    return Evidence(id=f"{service}-LOG-{n}", kind="log", service=service, summary=f"ERROR {event} path=/x", refers_to=[service])


# --- configuration -----------------------------------------------------------------------------


def test_three_systems_are_loaded_side_by_side(registry: SystemRegistry) -> None:
    assert sorted(s.system_id for s in registry.all()) == ["commerce-demo", FP, "notification-demo"]


def test_the_third_system_is_described_entirely_by_its_file(fp) -> None:  # type: ignore[no-untyped-def]
    assert [s.id for s in fp.services] == ["api", "worker", "result", "queue"]
    assert fp.service("api").dependencies == ["queue", "worker", "result"]
    assert fp.service("queue").kind == "datastore" and fp.safety.risk.auto_approve_up_to == "medium"
    assert fp.slo is not None and fp.slo.enabled and fp.slo_targets("worker").p95_latency_s == 0.3 and fp.slo_targets("api").availability == 0.99
    assert fp.simulation is not None and fp.simulation.compose_file == "compose.sim.fileproc.yaml"


def test_no_container_or_port_is_shared_between_the_three_systems(registry: SystemRegistry) -> None:
    containers = [s.container for sy in registry.all() for s in sy.services if s.container]
    urls = [str(s.base_url) for sy in registry.all() for s in sy.services if s.base_url]
    assert len(containers) == len(set(containers)) and len(urls) == len(set(urls))


def test_the_compose_overlays_and_the_executor_scope_agree_with_the_yaml(fp) -> None:  # type: ignore[no-untyped-def]
    import yaml

    compose = yaml.safe_load((REPO / "compose.fileproc.yaml").read_text(encoding="utf-8"))
    declared = {c["container_name"]: c for c in compose["services"].values()}
    assert {s.container for s in fp.services} == set(declared)
    assert all(c["labels"]["faultproof.managed"] == "true" and c["labels"]["faultproof.system"] == FP for c in declared.values())
    sim = yaml.safe_load((REPO / "compose.sim.fileproc.yaml").read_text(encoding="utf-8"))
    assert set(sim["services"]) == set(fp.simulation.services.values())
    assert all("container_name" not in s and "faultproof.managed" not in s.get("labels", {}) for s in sim["services"].values())  # the executor must refuse a sandbox
    prom = (REPO / "observability" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    assert all(f"{s.container}:8000" in prom for s in fp.services if s.kind != "datastore")


def test_the_notification_sandbox_is_a_copy_of_exactly_its_services(registry: SystemRegistry) -> None:
    import yaml

    nt = registry.get("notification-demo")
    assert nt.simulation is not None and nt.simulation.enabled
    sim = yaml.safe_load((REPO / nt.simulation.compose_file).read_text(encoding="utf-8"))
    assert set(nt.simulation.services) == {s.id for s in nt.services} and set(sim["services"]) == set(nt.simulation.services.values())
    assert all("container_name" not in s and "faultproof.managed" not in s.get("labels", {}) for s in sim["services"].values())  # the executor must refuse a sandbox
    real = yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))["services"]
    assert sim["services"]["api"]["image"] == real["notify-api"]["image"] and sim["services"]["worker"]["image"] == real["notify-worker"]["image"]


def test_the_lab_scenarios_target_real_services_of_the_third_system(fp) -> None:  # type: ignore[no-untyped-def]
    catalog = load_catalog(REPO / "experiments" / "scenarios", REPO / "experiments" / "lab_scenarios")
    mine = {k: v for k, v in catalog.items() if v.system_id == FP}
    assert len(mine) == 6
    ids = {s.id for s in fp.services}
    containers = {s.container for s in fp.services}
    for sc in mine.values():
        assert set(sc.root_causes) <= ids
        assert all(getattr(f, "container", None) in containers | {None} for f in sc.faults)


# --- the unchanged agents on the new topology ---------------------------------------------------


def test_a_dead_queue_is_the_root_cause_found_through_the_dependency_chain(fp) -> None:  # type: ignore[no-untyped-def]
    ev = [dep_down("api", "queue"), dep_down("worker", "queue"), dep_down("result", "queue")]
    found = analyze_faults(fp, incident(["api", "worker", "result"]), ev, {"queue"})
    assert [f.root_cause for f in found.faults] == ["queue"] and not found.multi


def test_two_independent_faults_are_separated(fp) -> None:  # type: ignore[no-untyped-def]
    ev = [dep_down("api", "result"), log("worker", 1, "injected_fault"), log("worker", 2, "injected_fault")]
    found = analyze_faults(fp, incident(["api", "worker"]), ev, {"result"})
    assert found.multi and {f.root_cause for f in found.faults} >= {"result"} and len(found.faults) == 2


def test_the_slo_layer_attributes_a_slow_worker_to_the_worker_not_the_api(fp) -> None:  # type: ignore[no-untyped-def]
    def ws(n: float, e: float, p95: float) -> WindowStats:
        return WindowStats(requests=n, errors=e, p50=0.02, p95=p95, p99=p95)

    report = evaluate_slo(fp, {"api": ws(100, 30, 1.5), "worker": ws(100, 95, 1.0), "result": ws(100, 0, 0.05)}, window_name="30s")
    assert report.get("worker").cause == "own" and report.get("api").cause == "dependency"
    assert report.get("result").state == "ok"
    quiet = evaluate_slo(fp, {"api": ws(0, 0, 0)}, window_name="30s")
    assert quiet.overall == "no_data"  # no traffic is never a success


def test_the_safety_policy_of_the_third_system_comes_from_its_file(fp) -> None:  # type: ignore[no-untyped-def]
    safety = SafetyAgent(fp, None)  # type: ignore[arg-type]
    ok = [{"step_id": "S1", "action": {"type": "restart", "target": "fileproc-worker"}}]
    sim_v, real_v = safety.review_plan(ok)
    assert sim_v.approved and real_v.approved
    for bad in (
        {"type": "restart", "target": "fileproc-nonexistent"},  # not a service of this system
        {"type": "restart", "target": "faultproof-backend"},  # not a managed container at all
        {"type": "scale_up", "target": "fileproc-worker"},  # not an action this system allows
        {"type": "restart", "target": "demo-order"},  # a container of ANOTHER system
    ):
        sim_v, real_v = safety.review_plan([{"step_id": "S1", "action": bad}])
        assert not (sim_v.approved and real_v.approved), bad
    assert not safety.review_plan([{"step_id": "S1", "action": {"type": "rollback_config", "target": "fileproc-queue"}}])[1].approved  # the queue allows only restart


def test_restarting_the_queue_needs_a_human_but_restarting_the_worker_does_not(fp) -> None:  # type: ignore[no-untyped-def]
    from app.agents.risk import assess_risk
    from app.schemas.incident import ProposedAction

    def risk(container: str):  # type: ignore[no-untyped-def]
        inc = incident(["api"])
        inc.proposed_action = ProposedAction(type="restart", target=container, rationale="test")
        return assess_risk(fp, inc)

    queue, worker = risk("fileproc-queue"), risk("fileproc-worker")
    assert queue is not None and worker is not None
    assert queue.needs_approval and not worker.needs_approval


# --- regression: the two existing systems are untouched --------------------------------------------


@pytest.mark.parametrize(("system_id", "services"), [("commerce-demo", ["gateway", "order", "inventory", "redis"]), ("notification-demo", ["api", "worker", "queue"])])
def test_the_existing_systems_still_load_and_keep_their_topology(registry: SystemRegistry, system_id: str, services: list[str]) -> None:
    sy = registry.get(system_id)
    assert sy is not None and [s.id for s in sy.services][: len(services)] == services or {s.id for s in sy.services} >= set(services)
    assert sy.slo is not None and sy.slo.enabled


# --- the zero-code proof itself ---------------------------------------------------------------------


def test_the_core_agent_code_is_byte_identical_to_the_baseline_and_names_no_third_system_service() -> None:
    out = subprocess.run([sys.executable, str(REPO / "scripts" / "zero_code_check.py"), "verify"], capture_output=True, text=True, cwd=REPO)
    assert out.returncode == 0, out.stdout + out.stderr
    base = json.loads((REPO / "docs" / "zero_code_baseline.json").read_text(encoding="utf-8"))
    assert any(k.endswith("orchestrator.py") for k in base) and any(k.endswith("safety_agent.py") for k in base)


# --- systems sharing service ids and ONE Prometheus (found in the real Docker run) ------------------------------------------


def test_queries_are_restricted_to_the_system_so_equal_service_ids_do_not_mix() -> None:
    from app.tools.prometheus import scope_promql

    q = scope_promql('sum by (service) (increase(http_requests_total{status=~"5.."}[30s]))', "system", FP)
    assert q == f'sum by (service) (increase(http_requests_total{{system="{FP}",status=~"5.."}}[30s]))'
    assert scope_promql("dependency_up == 0", "system", FP) == f'dependency_up{{system="{FP}"}} == 0'
    assert f'http_request_duration_seconds_bucket{{system="{FP}"}}' in scope_promql("rate(http_request_duration_seconds_bucket[30s])", "system", FP)
    assert scope_promql("dependency_up == 0", None, FP) == "dependency_up == 0"  # opt-out for a Prometheus that serves one system only
    assert scope_promql('up{job="x"}', "system", FP) == 'up{job="x"}'  # metrics of other kinds are left alone


async def test_the_client_sends_the_scoped_query() -> None:
    import httpx

    from app.tools.prometheus import PrometheusClient

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["query"])
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}})

    sy = SystemRegistry.from_directory(REPO / "systems").get("notification-demo")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await PrometheusClient.for_system(http, sy).query("dependency_up == 0")
    assert seen == ['dependency_up{system="notification-demo"} == 0']
