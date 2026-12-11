"""The simulation engine: reproduce the observed fault in a throw-away sandbox, try ONE candidate plan per sandbox, measure, clean up.

What is real here: the sandbox is a separate compose project (see ``runtime.py``); the plan's actions are carried out by the runtime on
sandbox containers only; the verdict comes from the same Verification Agent code that judges the real system, pointed at the sandbox,
plus test transactions measured on the client side. What is NOT here: any estimate. A value that could not be measured stays ``None``.

What the simulator can and cannot reproduce is stated in the report: it re-creates what it can READ from the real system (a stopped container,
a service's own fault-configuration endpoint) and nothing else. A fault it cannot observe (e.g. latency added on a network link) is never
claimed as reproduced. A DEGRADATION (the transaction still works, but a fault state can be read) is judged by measurement: the sandbox's own
healthy baseline first, then the fault must make it measurably worse, and a plan must bring it back within the system's own margin.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.agents.risk import LEVEL_ORDER, assess_risk
from app.agents.verification_agent import VerificationAgent
from app.schemas.incident import FaultState, IncidentRecord, ProposedAction
from app.schemas.system import SimulationConfig, SystemConfig
from app.simulation.compare import decide, rank_plans
from app.simulation.models import (
    CandidatePlan, FaultCheck, Metrics, PlanSimulation, Reproduction, SafetyReview, SimulationReport, StepResult,
)
from app.simulation.runtime import Sandbox, SandboxError, SandboxRuntime, new_project
from app.tools.dependency_graph import build_dependency_graph, dependents_of
from app.tools.executor_client import ExecutorClient, ExecutorUnavailable
from app.tools.health import probe_service, probe_system
from app.tools.release import read_release

log = logging.getLogger("faultproof.simulation")

UpdateCallback = Callable[[SimulationReport], Awaitable[None]]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


POLL_S = 0.25  # how often a starting sandbox / restarted sandbox service is probed (was 1 s: up to a second lost per wait)


class Cancelled(Exception):
    """The simulation was cancelled by a person (or by shutdown)."""


@dataclass
class RealState:
    """What was READ (GET only) from the real system when the simulation started."""

    e2e_ok: bool
    e2e_status: int | None
    e2e_latency_ms: float | None
    unhealthy: list[str]
    reproduction: Reproduction


def worse_than(m: Metrics | None, baseline: Metrics | None, margin_s: float, margin_err: float) -> bool:
    """True if ``m`` is measurably worse than ``baseline``: p95 above it by more than ``margin_s``, or the error share by more than ``margin_err``
    (the margins are the system's own 'meaningful change' from its YAML). A latency that could not be measured counts as worse."""
    if m is None or baseline is None:
        return True
    if m.p95_s is None:
        return True
    slower = baseline.p95_s is not None and m.p95_s > baseline.p95_s + margin_s
    return slower or (m.error_rate or 0.0) > (baseline.error_rate or 0.0) + margin_err


def describe_change(baseline: Metrics | None, m: Metrics | None) -> str:
    def one(x: Metrics | None) -> str:
        if x is None:
            return "not measured"
        return ("p95 not measured" if x.p95_s is None else f"p95 {x.p95_s:.3f} s") + ("" if x.error_rate is None else f", errors {x.error_rate:.0%}")
    return f"{one(baseline)} -> {one(m)}"


def describe_degradation(baseline: Metrics | None, before: Metrics | None, after: Metrics | None) -> str:
    """'sandbox normal -> with the fault -> after the plan', for p95 and for the error share."""
    def p95(x: Metrics | None) -> str:
        return "not measured" if x is None or x.p95_s is None else f"{x.p95_s:.3f} s"

    def err(x: Metrics | None) -> str:
        return "not measured" if x is None or x.error_rate is None else f"{x.error_rate:.0%}"
    return (f"sandbox normal -> with the fault -> after the plan: p95 {p95(baseline)} -> {p95(before)} -> {p95(after)}, "
            f"errors {err(baseline)} -> {err(before)} -> {err(after)}")


def http_services(system: SystemConfig, config: SimulationConfig) -> list[str]:
    return [sid for sid in config.services if (s := system.service(sid)) is not None and s.base_url is not None]


def sandbox_system(system: SystemConfig, config: SimulationConfig, sandbox: Sandbox) -> SystemConfig:
    """A copy of the system definition whose every URL points into the sandbox. A service without a sandbox endpoint gets NO URL at all,
    so nothing run against this copy (probes, verification) can reach the real system."""
    data = system.model_dump(mode="json")
    for svc in data["services"]:
        base = sandbox.endpoints.get(svc["id"])
        for key in ("base_url", "health_url", "logs_url", "release_url"):
            original = svc.get(key)
            if base is None or not original:
                svc[key] = None
            else:
                parts = urlsplit(original)
                svc[key] = base + (parts.path or "") + (f"?{parts.query}" if parts.query else "")
    entry = sandbox.endpoints[config.entry_service]
    data["verification"].update(
        endpoint=entry + config.entry_path, settle_s=config.verify_settle_s, timeout_s=config.recovery_timeout_s, interval_s=config.verify_interval_s
    )
    data.update(prometheus_url=None, tracing=None, monitoring=None, simulation=None)
    return SystemConfig.model_validate(data)


def describe_plan(system: SystemConfig, incident: IncidentRecord, steps: list[dict[str, Any]]) -> tuple[str | None, int | None, list[str]]:
    """(highest risk level, highest risk points, services the plan's actions interrupt) from the same rule-based risk model the Safety Agent uses."""
    graph = build_dependency_graph(system)
    by_container = {s.container: s for s in system.services if s.container}
    level, points, affected = None, None, set()
    for step in steps:
        action = ProposedAction.model_validate(step["action"])
        service = by_container.get(action.target or "")
        if service is not None:
            affected |= {service.id} | dependents_of(graph, service.id)
        risk = assess_risk(system, incident.model_copy(update={"proposed_action": action}))
        if risk is not None and (level is None or LEVEL_ORDER[risk.level] > LEVEL_ORDER[level]):
            level = risk.level
        if risk is not None:
            points = max(points or 0, risk.points)
    return level, points, sorted(affected)


class Simulator:
    def __init__(
        self,
        runtime: SandboxRuntime,
        http: httpx.AsyncClient,
        executor: ExecutorClient | None = None,
        *,
        sandbox_http: httpx.AsyncClient | None = None,
        max_parallel: int = 1,
        settle_s: float = 1.0,
    ) -> None:
        self._runtime = runtime
        self._http = http  # the REAL system: only ever used for GET requests that read its state
        self._executor = executor
        self._sandbox_http = sandbox_http or httpx.AsyncClient(timeout=6.0)
        self._slots = asyncio.Semaphore(max(1, max_parallel))
        self._settle_s = settle_s
        self._cancel: dict[str, asyncio.Event] = {}
        self._projects: set[str] = set()  # sandboxes that exist right now

    # --- housekeeping ------------------------------------------------------------------------------

    @property
    def running_sandboxes(self) -> list[str]:
        return sorted(self._projects)

    def cancel(self, incident_id: str) -> bool:
        event = self._cancel.get(incident_id)
        if event is None:
            return False
        event.set()
        return True

    def is_running(self, incident_id: str) -> bool:
        return incident_id in self._cancel

    async def cleanup_leftovers(self) -> list[str]:
        """Remove sandboxes an earlier backend process left behind (crash, kill). Only ``fpsim-*`` projects can ever match."""
        removed: list[str] = []
        try:
            for project in await self._runtime.leftovers():
                if project not in self._projects and await self._runtime.destroy(project):
                    removed.append(project)
        except (SandboxError, OSError) as exc:
            log.warning("could not look for leftover sandboxes: %s", exc)
        return removed

    async def aclose(self) -> None:
        await self._sandbox_http.aclose()

    # --- reading the real system (GET only) ----------------------------------------------------------------

    async def read_real_state(self, system: SystemConfig, config: SimulationConfig) -> RealState:
        probe = await probe_system(self._http, system)
        entries: list[dict[str, Any]] = []
        for sid in config.services:
            service = system.service(sid)
            if service is None:
                continue
            running: bool | None = None
            if self._executor is not None and service.container:
                try:
                    running = (await self._executor.container_info(service.container)).running
                except ExecutorUnavailable:
                    running = None
            health = next((h for h in probe.services if h.service_id == sid), None)
            if running is None and service.health_url is not None and health is not None:
                running = health.state != "unreachable"  # no executor answer: an unanswered health endpoint counts as stopped
            fault_config: dict[str, Any] | None = None
            if running is not False and service.base_url is not None and config.fault_state_path:
                try:
                    resp = await self._http.get(str(service.base_url).rstrip("/") + config.fault_state_path)
                    doc = resp.json() if resp.status_code == 200 else None
                    if isinstance(doc, dict):
                        fault_config = {f: doc[f] for f in config.fault_fields if f in doc}
                except (httpx.HTTPError, ValueError):
                    fault_config = None
            active = bool(fault_config) and any(bool(v) for v in fault_config.values())  # type: ignore[union-attr]
            deployed: str | None = None  # a release that was DEPLOYED (not the initial one, not a rollback) is state the sandbox can be given too
            if running is not False and service.release_url is not None:
                info = await read_release(self._http, service)
                latest = info.history[-1] if info is not None and info.history else None
                if info is not None and info.previous and latest is not None and latest.reason in (None, "deploy"):
                    deployed = info.current
            entries.append({
                "service": sid, "container": service.container, "running": running, "health": health.state if health else "unknown",
                "fault_config": fault_config if active else None, "release": deployed,
                "reproduce": "stop" if running is False else ("inject" if active else ("release" if deployed else None)),
            })
        unhealthy = [h.service_id for h in probe.services if h.state in ("unhealthy", "unreachable")]
        return RealState(
            bool(probe.verification_ok), probe.verification_status, probe.verification_latency_ms, unhealthy,
            Reproduction(supported=any(e["reproduce"] for e in entries), entries=entries, note="read from the real system with GET requests and the executor's read-only container query; nothing was changed"),
        )

    # --- one candidate plan, one sandbox --------------------------------------------------------------------

    async def _measure(self, sandbox_sys: SystemConfig, config: SimulationConfig) -> Metrics:
        cfg = sandbox_sys.verification
        latencies: list[float] = []
        errors = 0
        total = config.requests

        async def one() -> None:
            nonlocal errors
            started = time.perf_counter()
            try:
                resp = await self._sandbox_http.get(str(cfg.endpoint))
            except httpx.HTTPError:
                errors += 1
                return
            latencies.append(time.perf_counter() - started)
            if resp.status_code != cfg.expected_status:
                errors += 1

        for i in range(0, total, 5):
            await asyncio.gather(*(one() for _ in range(min(5, total - i))))
            if config.request_interval_s:
                await asyncio.sleep(config.request_interval_s)
        latencies.sort()
        p95 = latencies[min(len(latencies) - 1, math.ceil(0.95 * len(latencies)) - 1)] if latencies else None
        rate = errors / total
        health = await asyncio.gather(*(probe_service(self._sandbox_http, s) for s in sandbox_sys.services if s.health_url is not None))
        slow = cfg.max_latency_s is not None and (p95 is None or p95 > cfg.max_latency_s)
        return Metrics(
            requests=total, error_rate=round(rate, 4), p95_s=None if p95 is None else round(p95, 3), success=rate <= config.max_error_rate and not slow,
            unhealthy_services=[h.service_id for h in health if h.state in ("unhealthy", "unreachable")], taken_at=_now(),
            note=None if p95 is not None else "no request completed: p95 could not be measured",
        )

    async def _health(self, sandbox_sys: SystemConfig) -> dict[str, str]:
        results = await asyncio.gather(*(probe_service(self._sandbox_http, s) for s in sandbox_sys.services))
        return {r.service_id: r.state for r in results if r.state != "unknown"}

    async def _wait_healthy(self, sandbox_sys: SystemConfig, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while True:
            health = await self._health(sandbox_sys)
            if health and all(v == "healthy" for v in health.values()):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(POLL_S)

    async def _reproduce(self, sandbox: Sandbox, config: SimulationConfig, entries: list[dict[str, Any]], sandbox_sys: SystemConfig | None = None) -> list[str]:
        """Re-create what was read from the real system. Returns problems (a fault that could not be re-created)."""
        problems: list[str] = []
        for e in entries:
            if e.get("release") and sandbox_sys is not None:  # the active release of the real service: the sandbox image holds the same versions
                svc = sandbox_sys.service(e["service"])
                if svc is None or svc.release_url is None:
                    problems.append(f"{e['service']}: the release state could not be copied (no release endpoint in the sandbox)")
                    continue
                try:
                    resp = await self._sandbox_http.post(str(svc.release_url).rstrip("/"), json={"version": e["release"]})
                    resp.raise_for_status()
                except (httpx.HTTPError, TypeError) as exc:
                    problems.append(f"{e['service']}: release {e['release']} could not be activated in the sandbox ({type(exc).__name__})")
        for e in entries:
            if e["reproduce"] == "inject":
                url = sandbox.endpoints.get(e["service"])
                try:
                    resp = await self._sandbox_http.post(url + (config.fault_state_path or ""), json=e["fault_config"])
                    resp.raise_for_status()
                except (httpx.HTTPError, TypeError) as exc:
                    problems.append(f"{e['service']}: fault configuration could not be injected ({type(exc).__name__})")
        for e in entries:
            if e["reproduce"] == "stop":
                try:
                    await self._runtime.stop(sandbox, e["service"])
                except SandboxError as exc:
                    problems.append(f"{e['service']}: could not be stopped ({str(exc)[:80]})")
        return problems

    async def _apply(self, sandbox: Sandbox, sandbox_sys: SystemConfig, config: SimulationConfig, step: dict[str, Any]) -> tuple[bool, str]:
        action = ProposedAction.model_validate(step["action"])
        service = next((s for s in sandbox_sys.services if s.container == action.target), None)
        if service is None or service.id not in config.services:
            return False, f"'{action.target}' has no sandbox copy"
        if action.type == "restart":
            try:
                await self._runtime.restart(sandbox, service.id)
            except SandboxError as exc:
                return False, f"restart failed: {str(exc)[:120]}"
            if service.health_url is not None:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline and (await probe_service(self._sandbox_http, service)).state == "unreachable":
                    await asyncio.sleep(POLL_S)
            return True, f"restarted sandbox service '{service.id}'"
        if action.type == "rollback_deployment":
            if service.release_url is None:
                return False, f"'{service.id}' has no release endpoint in the sandbox: the rollback cannot be simulated"
            url = str(service.release_url).rstrip("/")
            try:
                before = (await self._sandbox_http.get(url)).json()
                (await self._sandbox_http.post(url + "/rollback")).raise_for_status()
                after = (await self._sandbox_http.get(url)).json()
            except (httpx.HTTPError, ValueError) as exc:
                return False, f"rollback failed: {type(exc).__name__}"
            if not before.get("previous") or after.get("current") != before.get("previous"):
                return False, f"the sandbox service '{service.id}' is on release {after.get('current')}, expected {before.get('previous')}"
            return True, f"rolled sandbox service '{service.id}' back from release {before.get('current')} to {after.get('current')}"
        if action.type == "rollback_config":
            if service.base_url is None or not config.fault_state_path:
                return False, f"'{service.id}' has no configuration to roll back"
            url = str(service.base_url).rstrip("/") + config.fault_state_path
            try:
                (await self._sandbox_http.delete(url)).raise_for_status()
                doc = (await self._sandbox_http.get(url)).json()
            except (httpx.HTTPError, ValueError) as exc:
                return False, f"rollback failed: {type(exc).__name__}"
            if any(doc.get(f) for f in config.fault_fields):
                return False, f"the configuration of '{service.id}' is still active: {doc}"
            return True, f"reset the fault configuration of sandbox service '{service.id}'"
        return False, f"action '{action.type}' cannot be simulated"

    async def simulate_plan(
        self, system: SystemConfig, config: SimulationConfig, plan: CandidatePlan, faults: list[FaultState], real: RealState,
        cancel: asyncio.Event, sim: PlanSimulation,
    ) -> PlanSimulation:
        """Fills and returns ``sim``. Always cleans its sandbox up, whatever happens."""
        project = new_project()
        sim.sandbox_project, sim.started_at, sim.status = project, _now(), "RUNNING"
        began = time.monotonic()
        lap = [began]

        def phase(name: str) -> None:  # the time since the previous phase ended
            now = time.monotonic()
            sim.phases[name] = round(now - lap[0], 2)
            lap[0] = now
        self._projects.add(project)
        sandbox: Sandbox | None = None
        try:
            for step in plan.steps:  # a rollback of a release is simulated only where the sandbox has the release endpoint to copy the state to
                act = ProposedAction.model_validate(step["action"])
                svc = next((s for s in system.services if s.container == act.target), None)
                if act.type == "rollback_deployment" and (svc is None or svc.release_url is None or svc.id not in config.services):
                    sim.status = "UNSUPPORTED"
                    sim.summary = f"the release state of '{svc.id if svc else act.target}' cannot be copied into the sandbox (no release endpoint / no sandbox copy): this plan is NOT simulated"
                    return sim
            # The transaction works but a fault state could be read from the real system: a DEGRADATION (slower, a few more errors), e.g. one the
            # learned anomaly detection found below the thresholds. It is judged by measurement against the sandbox's own healthy baseline.
            degraded = real.e2e_ok and real.reproduction.supported
            if real.e2e_ok and not degraded:  # nothing to reproduce: no sandbox is even started
                sim.status, sim.summary = "INCONCLUSIVE", "the real system answers correctly right now: there is nothing to reproduce or recover"
                return sim
            if not real.reproduction.supported:
                sim.status = "INCONCLUSIVE"
                sim.summary = "the fault could not be reproduced: the real system fails, but nothing that can be re-created in a sandbox (a stopped container, an injected fault configuration) could be read from it"
                return sim
            async with asyncio.timeout(config.plan_timeout_s):
                self._check(cancel)
                lap[0] = time.monotonic()
                sandbox = await self._runtime.create(project, config, http_services(system, config))
                phase("start")
                ssys = sandbox_system(system, config, sandbox)
                if not await self._wait_healthy(ssys, config.startup_timeout_s):
                    sim.status, sim.summary = "ERROR", "the sandbox did not become healthy before the fault was applied"
                    return sim
                phase("healthy")
                margin_s, margin_err = system.monitoring.anomaly.min_latency_change_s, system.monitoring.anomaly.min_error_ratio_change
                if degraded:
                    sim.baseline = await self._measure(ssys, config)
                    phase("measure_baseline")
                self._check(cancel)
                problems = await self._reproduce(sandbox, config, real.reproduction.entries, ssys)
                await asyncio.sleep(self._settle_s)
                phase("reproduce")
                sim.before = await self._measure(ssys, config)
                phase("measure_before")
                if degraded:
                    if not worse_than(sim.before, sim.baseline, margin_s, margin_err):
                        sim.status = "INCONCLUSIVE"
                        sim.summary = (
                            "the fault could not be reproduced: with the fault state read from the real system the sandbox was not measurably slower or "
                            f"more error-prone than its own healthy baseline ({describe_change(sim.baseline, sim.before)})" + (f" ({'; '.join(problems)})" if problems else "")
                        )
                        return sim
                elif sim.before.success:
                    sim.status = "INCONCLUSIVE"
                    sim.summary = "the fault could not be reproduced: the real system fails, the sandbox with everything that could be read from it does not" + (f" ({'; '.join(problems)})" if problems else "")
                    return sim
                sandbox_unhealthy = set(sim.before.unhealthy_services)
                unreproduced = [s for s in real.unhealthy if s not in sandbox_unhealthy]
                self._check(cancel)

                t0_wall = datetime.now(timezone.utc)
                health = await self._health(ssys)
                fault_by_root = {f.root_cause: f for f in faults}
                for step in plan.steps:
                    self._check(cancel)
                    ok, detail = await self._apply(sandbox, ssys, config, step)
                    await asyncio.sleep(self._settle_s)
                    after = await self._health(ssys)
                    disturbed = sorted(s for s, v in after.items() if health.get(s) == "healthy" and v != "healthy")
                    result = StepResult(
                        step_id=step["step_id"], action=ProposedAction.model_validate(step["action"]), fault_ids=list(step.get("fault_ids", [])),
                        status="executed" if ok else "failed", detail=detail, unhealthy_after=sorted(s for s, v in after.items() if v != "healthy"), disturbed=disturbed,
                    )
                    sim.step_results.append(result)
                    for d in disturbed:
                        sim.side_effects.append(f"{step['step_id']} ({result.action.type} {result.action.target}): '{d}' was healthy before and not right after it")
                    for other in faults:
                        if other.fault_id in step.get("fault_ids", []):
                            continue
                        was, now = health.get(other.root_cause), after.get(other.root_cause)
                        if was is not None and now is not None and was != now:
                            sim.side_effects.append(f"{step['step_id']} changed {other.fault_id} ('{other.root_cause}'): {was} -> {now}")
                    health = after
                phase("apply")

                # verdict: the Verification Agent's code on the sandbox, then a fresh measurement
                run = await VerificationAgent(ssys, self._sandbox_http, check_slo=False, check_async=False).run()
                sim.verification = {"verified": run.verified, "summary": run.summary, "checks": run.checks[-3:]}
                phase("verify")
                sim.after = await self._measure(ssys, config)
                back_to_normal = True
                if degraded:  # the transaction worked before the plan too: only the measurement against the baseline says whether it helped
                    back_to_normal = not worse_than(sim.after, sim.baseline, margin_s, margin_err)
                    if not back_to_normal:  # one noisy measurement must not turn a repair into a failure: measured once more
                        sim.after = await self._measure(ssys, config)
                        back_to_normal = not worse_than(sim.after, sim.baseline, margin_s, margin_err)
                phase("measure_after")
                if run.verified:
                    streak = []
                    for c in reversed(run.checks):
                        if not c["healthy"]:
                            break
                        streak.append(c)
                    first = streak[-1]["checked_at"] if streak else None
                    if first:
                        sim.recovery_time_s = max(0.0, round((datetime.fromisoformat(first) - t0_wall).total_seconds(), 1))
                final = await self._health(ssys)
                sim.fault_checks = await self._fault_checks(ssys, config, faults, final, sandbox_unhealthy, real)
                phase("fault_checks")
                if degraded and not back_to_normal:
                    for c in sim.fault_checks:
                        if c.reproduced:
                            c.repaired, c.detail = False, f"still degraded against the sandbox's own healthy baseline ({describe_change(sim.baseline, sim.after)})"
                repaired = [c for c in sim.fault_checks if c.repaired]
                all_repaired = bool(sim.fault_checks) and len(repaired) == len(sim.fault_checks)
                any_executed = any(r.status == "executed" for r in sim.step_results)
                if degraded:
                    change = describe_degradation(sim.baseline, sim.before, sim.after)
                    if all_repaired and back_to_normal and run.verified:
                        sim.status, sim.summary = "RECOVERED", f"the reproduced degradation is gone, back within the system's own margin of the sandbox's normal ({change})"
                    elif repaired:
                        sim.status, sim.summary = "PARTIALLY_RECOVERED", f"{len(repaired)} of {len(sim.fault_checks)} fault(s) repaired ({change})"
                    else:
                        sim.status = "FAILED"
                        sim.summary = ("the plan was carried out" if any_executed else "no step could be carried out") + f" and the sandbox stayed degraded ({change})"
                elif all_repaired and run.verified and bool(sim.after.success) and not unreproduced:
                    sim.status, sim.summary = "RECOVERED", "every reproduced fault was repaired and the sandbox transaction passed verification"
                elif repaired or (any_executed and run.verified and bool(sim.after.success)):
                    sim.status = "PARTIALLY_RECOVERED"
                    sim.summary = (
                        f"{len(repaired)} of {len(sim.fault_checks)} fault(s) repaired" + (f"; not reproducible in the sandbox: {unreproduced}" if unreproduced else "")
                        + ("" if run.verified else "; the sandbox transaction still fails")
                    )
                else:
                    sim.status = "FAILED"
                    sim.summary = ("the plan was carried out" if any_executed else "no step could be carried out") + " and repaired nothing: " + run.summary
                if unreproduced:
                    sim.not_measured.append(f"state of {unreproduced} (failing in the real system, not reproducible)")
                return sim
        except Cancelled:
            sim.status, sim.summary = "CANCELLED", "cancelled"
        except TimeoutError:
            sim.status, sim.summary = "TIMEOUT", f"the simulation of this plan took longer than {config.plan_timeout_s:g} s and was stopped"
        except asyncio.CancelledError:
            sim.status, sim.summary = "CANCELLED", "the backend is shutting down"
            raise
        except Exception as exc:  # noqa: BLE001 - a broken simulation is reported, never presented as a result
            log.exception("simulation of %s failed", plan.plan_id)
            sim.status, sim.summary = "ERROR", f"the simulation itself failed: {type(exc).__name__}: {str(exc)[:160]}"
        finally:
            lap[0] = time.monotonic()
            sim.cleaned_up = await asyncio.shield(self._destroy(project))
            phase("cleanup")
            self._projects.discard(project)
            sim.duration_s, sim.finished_at = round(time.monotonic() - began, 1), _now()
            if sim.after is None:
                sim.not_measured.append("metrics after the plan")
            if sim.recovery_time_s is None:
                sim.not_measured.append("recovery time")
        return sim

    async def _destroy(self, project: str) -> bool:
        try:
            return await self._runtime.destroy(project)
        except Exception:  # noqa: BLE001
            log.exception("could not remove sandbox %s", project)
            return False

    async def _fault_checks(
        self, ssys: SystemConfig, config: SimulationConfig, faults: list[FaultState], health: dict[str, str], sandbox_unhealthy: set[str], real: RealState
    ) -> list[FaultCheck]:
        checks: list[FaultCheck] = []
        unrepaired_roots = set()
        for f in faults:
            services = [s for s in f.affected_services if s in health] or [s for s in [f.root_cause] if s in health]
            reproduced = f.root_cause in sandbox_unhealthy or any(s in sandbox_unhealthy for s in f.affected_services) or any(
                e["service"] == f.root_cause and e["reproduce"] for e in real.reproduction.entries
            )
            bad = [s for s in services if health.get(s) != "healthy"]
            config_left = False
            service = ssys.service(f.root_cause)
            if service is not None and service.base_url is not None and config.fault_state_path:
                try:
                    doc = (await self._sandbox_http.get(str(service.base_url).rstrip("/") + config.fault_state_path)).json()
                    config_left = any(doc.get(x) for x in config.fault_fields)
                except (httpx.HTTPError, ValueError):
                    pass
            repaired = reproduced and not bad and not config_left
            checks.append(FaultCheck(
                fault_id=f.fault_id, root_cause=f.root_cause, reproduced=reproduced, repaired=repaired if reproduced else None,
                detail=("not reproduced in the sandbox: no claim about it" if not reproduced else "repaired" if repaired else f"still failing: {bad or 'fault configuration still active'}"),
            ))
            if reproduced and not repaired:
                unrepaired_roots.add(f.root_cause)
        return checks

    def _check(self, cancel: asyncio.Event) -> None:
        if cancel.is_set():
            raise Cancelled()

    # --- all candidates of one incident round --------------------------------------------------------------------

    async def run(
        self, system: SystemConfig, incident: IncidentRecord, candidates: list[CandidatePlan], faults: list[FaultState], reviews: dict[str, tuple[SafetyReview, SafetyReview]],
        report: SimulationReport, on_update: UpdateCallback,
    ) -> SimulationReport:
        """Simulate every candidate the Safety Agent allowed, one sandbox after the other, then rank and decide. Never raises (cancel excepted)."""
        config = system.simulation
        assert config is not None
        cancel = self._cancel.setdefault(incident.incident_id, asyncio.Event())
        try:
            for plan in candidates:
                level, points, affected = describe_plan(system, incident, plan.steps)
                sim = PlanSimulation(plan_id=plan.plan_id, label=plan.label, source=plan.source, steps=plan.steps, status="PENDING", risk_level=level, risk_points=points, affected_services=affected)
                sim_review, real_review = reviews[plan.plan_id]
                sim.safety = SafetyReview(
                    approved=sim_review.approved and real_review.approved,
                    reasons=[*(f"simulation: {r}" for r in sim_review.reasons), *(f"real system: {r}" for r in real_review.reasons)],
                    checks=[*({**c, "scope": "simulation"} for c in sim_review.checks), *({**c, "scope": "real"} for c in real_review.checks)],
                )
                if not sim.safety.approved:
                    sim.status, sim.summary = "REJECTED", "rejected by the Safety Agent: " + "; ".join(sim.safety.reasons)[:240]
                report.plans.append(sim)
            await on_update(report)
            ok, why = await self._runtime.available()
            real: RealState | None = None
            runnable = [p for p in report.plans if p.status == "PENDING"]
            if runnable and not ok:
                for p in runnable:
                    p.status, p.summary = "UNSUPPORTED", why
            elif runnable:
                try:
                    real = await self.read_real_state(system, config)
                    report.reproduction = real.reproduction
                except Exception as exc:  # noqa: BLE001
                    for p in runnable:
                        p.status, p.summary = "ERROR", f"the real system's state could not be read: {type(exc).__name__}"
                    runnable = []
            deadline = time.monotonic() + config.total_timeout_s
            by_id = {c.plan_id: c for c in candidates}

            async def one(sim: PlanSimulation) -> None:
                # Plans are independent (each has its own sandbox): up to ``max_parallel`` run at the same time, the rest wait for a slot.
                async with self._slots:
                    if time.monotonic() >= deadline:
                        sim.status, sim.summary = "TIMEOUT", f"the total simulation time of {config.total_timeout_s:g} s was used up before this plan"
                        return
                    if cancel.is_set():
                        sim.status, sim.summary = "CANCELLED", "cancelled"
                        return
                    await on_update(report)  # shows the plan as RUNNING
                    await self.simulate_plan(system, config, by_id[sim.plan_id], faults, real, cancel, sim)
                await on_update(report)

            await asyncio.gather(*(one(sim) for sim in (runnable if real is not None else [])))
            report.ranking = rank_plans(report.plans)
            decision, selected, why = decide(report.plans, config)
            report.decision, report.selected_plan_id, report.rationale = decision, selected, why
            report.status = "cancelled" if cancel.is_set() else "completed"
        except asyncio.CancelledError:
            report.status = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("simulation run failed")
            report.status, report.decision = "error", "proceed_unsimulated" if config.on_unsupported == "proceed" else "stop_automatic"
            report.rationale = f"the simulation run failed ({type(exc).__name__}); nothing was concluded from it"
        finally:
            self._cancel.pop(incident.incident_id, None)
            report.finished_at = _now()
        return report
