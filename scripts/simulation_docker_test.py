"""REAL Docker test of the Counterfactual Recovery Simulator (no LLM at all, no Gemini quota).

Needs ``docker compose up -d`` (the demo stack and its images). It creates a real fault in the demo system, then runs the simulator with
hand-written candidate plans in real, throw-away ``fpsim-*`` compose projects, and checks that:

  * the right plans recover the sandbox and the wrong plan fails (measured with real test transactions),
  * a plan that fixes only one of two faults is PARTIALLY_RECOVERED, never RECOVERED,
  * the unsafe plan (a container that is not part of the system) is rejected and never gets a sandbox,
  * the REAL system is untouched by the simulations (the fault is still there afterwards),
  * no sandbox container, network or volume is left behind, also after a cancellation.

The real fault is always removed again at the end.

  backend\\.venv\\Scripts\\python.exe scripts\\simulation_docker_test.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.adapters.system_registry import load_system_file  # noqa: E402
from app.agents.safety_agent import SafetyAgent  # noqa: E402
from app.experiments import stack  # noqa: E402
from app.schemas.analysis import PlanStep  # noqa: E402
from app.schemas.incident import FaultState, IncidentRecord, ProposedAction, RootCauseCandidate  # noqa: E402
from app.simulation.models import CandidatePlan, SafetyReview, SimulationReport  # noqa: E402
from app.simulation.runtime import DockerComposeRuntime  # noqa: E402
from app.simulation.simulator import Simulator  # noqa: E402
from app.tools.executor_client import ExecutorClient  # noqa: E402

failures: list[str] = []


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def check(condition: bool, what: str) -> None:
    if not condition:
        failures.append(what)
        log(f"  FAIL: {what}")


def plan(pid: str, *steps: tuple[str, str], faults: list[str]) -> CandidatePlan:
    items = [PlanStep(step_id=f"S{i}", fault_ids=faults, action=ProposedAction(type=k, target=t), rationale="test").model_dump() for i, (k, t) in enumerate(steps, 1)]
    return CandidatePlan(plan_id=pid, label=" -> ".join(f"{k} {t}" for k, t in steps), source="docker test", steps=items)


def leftovers() -> str:
    out = stack.docker("ps", "-a", "-q", "--filter", "label=faultproof.sim=true", check=False)
    nets = stack.docker("network", "ls", "-q", "--filter", "name=fpsim-", check=False)
    return (out + nets).strip()


async def simulate(sim: Simulator, system, candidates, faults, incident_id: str = "INC-001", cancel_after: float | None = None) -> SimulationReport:  # type: ignore[no-untyped-def]
    incident = IncidentRecord(
        incident_id=incident_id, system_id=system.system_id, affected_services=["gateway", "order"], symptoms=["x"], detected_at=stack.now_iso(), updated_at=stack.now_iso(),
        root_cause_candidates=[RootCauseCandidate(service=faults[0].root_cause, reason="test", evidence_ids=["e"])],
    )
    safety = SafetyAgent(system, None)  # type: ignore[arg-type]
    reviews = {}
    for c in candidates:
        a, b = safety.review_plan(c.steps)
        reviews[c.plan_id] = (SafetyReview(approved=a.approved, reasons=a.reasons, checks=[x.as_dict() for x in a.checks]), SafetyReview(approved=b.approved, reasons=b.reasons, checks=[x.as_dict() for x in b.checks]))
    report = SimulationReport(simulation_id="SIM-docker-test", incident_id=incident_id, system_id=system.system_id, multi=len(faults) > 1, created_at=stack.now_iso())

    async def on_update(_: SimulationReport) -> None:
        pass

    task = asyncio.create_task(sim.run(system, incident, candidates, faults, reviews, report, on_update))
    if cancel_after is not None:
        await asyncio.sleep(cancel_after)
        sim.cancel(incident_id)
    return await task


def show(report: SimulationReport) -> None:
    for p in report.plans:
        after = p.after
        log(f"  {p.plan_id} {p.label}: {p.status} | before err={p.before and p.before.error_rate} after err={after and after.error_rate} p95={after and after.p95_s} "
            f"recovery={p.recovery_time_s}s risk={p.risk_level} affected={p.affected_services} effects={len(p.side_effects)} {p.duration_s}s cleaned={p.cleaned_up}")
        log(f"      {p.summary}")
    log(f"  decision={report.decision} selected={report.selected_plan_id} ranking={[r.plan_id for r in report.ranking]}")


async def main() -> int:
    if not stack.reset_system():
        log("the demo stack is not clean/up: run `docker compose up -d` first")
        return 1
    system = load_system_file(ROOT / "systems" / "commerce.yaml")
    system.simulation.requests = 10  # type: ignore[union-attr]
    tmp = tempfile.TemporaryDirectory()
    executor = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", "8200", "--log-level", "warning"],
        cwd=ROOT / "recovery-executor", env={**os.environ, "EXECUTOR_AUDIT_DB": str(Path(tmp.name) / "audit.db")},
    )
    http = httpx.AsyncClient(timeout=8.0)
    try:
        if not stack.wait_until(lambda: stack.http_ok("http://127.0.0.1:8200/health"), 30):
            log("the recovery executor did not start")
            return 1
        sim = Simulator(DockerComposeRuntime(), http, ExecutorClient(http, "http://127.0.0.1:8200"), max_parallel=1)
        log(f"leftovers before: {leftovers() or 'none'}")
        await sim.cleanup_leftovers()

        # --- scenario 1: one fault (order answers every request with 500) -------------------------------------------------
        log("=== scenario 1: order errors; wrong plan, restart, rollback, and an unsafe plan ===")
        httpx.post("http://127.0.0.1:8101/chaos", json={"error_rate": 1.0}, timeout=5.0)
        time.sleep(1)
        faults = [FaultState(fault_id="F1", root_cause="order", affected_services=["order", "gateway"])]
        started = time.monotonic()
        report = await simulate(sim, system, [
            plan("P1", ("restart", "demo-gateway"), faults=["F1"]),
            plan("P2", ("restart", "demo-order"), faults=["F1"]),
            plan("P3", ("rollback_config", "demo-order"), faults=["F1"]),
            plan("P4", ("restart", "fp-prometheus"), faults=["F1"]),
        ], faults)
        log(f"  took {time.monotonic() - started:.0f}s")
        show(report)
        status = {p.plan_id: p.status for p in report.plans}
        check(status["P1"] == "FAILED", f"restarting the gateway should not recover order's errors, got {status['P1']}")
        check(status["P2"] == "RECOVERED" and status["P3"] == "RECOVERED", f"restart/rollback of order should recover the sandbox, got {status}")
        check(status["P4"] == "REJECTED", f"a container outside the system must be rejected, got {status['P4']}")
        check(report.selected_plan_id == "P3" and report.decision == "apply_selected", f"the config rollback (lowest risk) should win, got {report.selected_plan_id}")
        check(all(p.sandbox_project is None for p in report.plans if p.status == "REJECTED"), "a rejected plan must not get a sandbox")
        check(all(p.cleaned_up for p in report.plans if p.sandbox_project), "every sandbox must be reported clean")
        real_chaos = httpx.get("http://127.0.0.1:8101/chaos", timeout=5.0).json()
        check(real_chaos.get("error_rate") == 1.0, f"the REAL order service must still carry its fault after the simulation, got {real_chaos}")
        check(not leftovers(), f"sandbox resources left behind: {leftovers()}")
        httpx.delete("http://127.0.0.1:8101/chaos", timeout=5.0)

        # --- scenario 2: two independent faults (redis stopped + order errors) ------------------------------------------------
        log("=== scenario 2: redis stopped AND order errors; a partial plan and a complete plan ===")
        stack.docker("stop", "demo-redis")
        httpx.post("http://127.0.0.1:8101/chaos", json={"error_rate": 1.0}, timeout=5.0)
        time.sleep(2)
        faults = [FaultState(fault_id="F1", root_cause="redis", affected_services=["redis", "inventory", "order", "gateway"]),
                  FaultState(fault_id="F2", root_cause="order", affected_services=["order", "gateway"])]
        report = await simulate(sim, system, [
            plan("P1", ("restart", "demo-redis"), faults=["F1"]),
            plan("P2", ("restart", "demo-redis"), ("rollback_config", "demo-order"), faults=["F1", "F2"]),
        ], faults)
        show(report)
        status = {p.plan_id: p.status for p in report.plans}
        check(status["P1"] == "PARTIALLY_RECOVERED", f"fixing only redis must be PARTIALLY_RECOVERED, got {status['P1']}")
        check(status["P2"] == "RECOVERED", f"both fixes must recover the sandbox, got {status['P2']}")
        check(report.selected_plan_id == "P2", f"the complete plan must be selected, got {report.selected_plan_id}")
        check(stack.docker("inspect", "-f", "{{.State.Running}}", "demo-redis", check=False).strip() == "false", "the REAL redis must still be stopped after the simulation")
        check(not leftovers(), f"sandbox resources left behind: {leftovers()}")

        # --- scenario 3: cancellation cleans up -------------------------------------------------------------------------------
        log("=== scenario 3: cancel while a sandbox is starting ===")
        report = await simulate(sim, system, [plan("P1", ("restart", "demo-redis"), ("rollback_config", "demo-order"), faults=["F1", "F2"])], faults, incident_id="INC-002", cancel_after=4)
        show(report)
        check(report.plans[0].status == "CANCELLED" and report.decision == "stop_automatic", f"cancel must stop automatic action, got {report.plans[0].status}/{report.decision}")
        check(not leftovers() and not sim.running_sandboxes, f"sandbox resources left behind after cancel: {leftovers()}")
    finally:
        await http.aclose()
        stack.terminate(executor)
        stack.reset_system()
        try:
            tmp.cleanup()
        except OSError:
            pass
    log(f"leftovers at the end: {leftovers() or 'none'}")
    if failures:
        log("FAILED:\n  " + "\n  ".join(failures))
        return 1
    log("the simulator behaved as expected on real Docker and left nothing behind")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
