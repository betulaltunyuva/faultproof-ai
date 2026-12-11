"""Chaos Lab: starts an allowed fault, follows the agents' response and always cleans up.

One experiment runs at a time. The lab never runs anything that is not in the scenario catalogue and
validates every fault against the system definition (containers and service URLs must belong to the system).
Cleanup runs in ``finally`` whatever happened, and again for experiments that a crash left in ``running``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from app.agents.state_reconcile import apply_reconciliation
from app.adapters.system_registry import SystemRegistry
from app.chaos.driver import FaultDriver
from app.chaos.models import (
    STAGES,
    ExperimentDetail,
    ExperimentRecord,
    ExperimentReport,
    LabFault,
    LabScenario,
    StageState,
)
from app.chaos.store import ChaosStore
from app.database.incidents import IncidentRepository
from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig

log = logging.getLogger("faultproof.chaos")


class LabError(ValueError):
    """The request is not allowed (unknown scenario, fault outside the system definition...)."""


class LabBusy(RuntimeError):
    """Another experiment is running, or the system is not in a clean state."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _seconds(start: str, end: str) -> float:
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def stages_from_state(incident: IncidentRecord | None, decisions: list[AgentDecision]) -> list[StageState]:
    """Which agent is where, derived only from what the agents recorded (nothing is guessed)."""
    stages = {name: StageState(stage=name, state="pending") for name in STAGES}
    if incident is None:
        stages["monitoring"].state = "running"
        return [stages[n] for n in STAGES]
    stages["monitoring"] = StageState(stage="monitoring", state="ok", detail=f"incident {incident.incident_id} opened")
    latest = max((d.round for d in decisions), default=1)
    current = [d for d in decisions if d.round == latest]

    def last(agent: str) -> AgentDecision | None:
        runs = [d for d in current if d.agent == agent]
        return runs[-1] if runs else None

    done = any(d.agent == "orchestrator" for d in decisions)
    previous_ok = True
    for name in ("diagnosis", "planning"):
        d = last(name)
        if d is None:
            stages[name].state = "running" if previous_ok and not done else "pending"
            previous_ok = False
        elif d.status == "ok":
            stages[name] = StageState(stage=name, state="ok")
        else:
            stages[name] = StageState(stage=name, state="failed", detail=str(d.output.get("error", d.status))[:160])
            previous_ok = False
    if previous_ok:
        if incident.safety_decision == "approved":
            stages["safety"] = StageState(stage="safety", state="ok", detail="approved")
        elif incident.safety_decision == "rejected":
            stages["safety"] = StageState(stage="safety", state="rejected", detail="; ".join(_reasons(current)) or "rejected")
        elif incident.safety_decision == "awaiting_approval":
            stages["safety"] = StageState(stage="safety", state="running", detail="waiting for human approval")
        elif not done:
            stages["safety"].state = "running"
        if incident.safety_decision == "approved":
            recovery = {"executed": "ok", "failed": "failed", "in_progress": "running"}.get(incident.recovery_status)
            if recovery:
                stages["recovery"] = StageState(stage="recovery", state=recovery, detail=incident.recovery_status)  # type: ignore[arg-type]
            elif not done:
                stages["recovery"].state = "running"
            if incident.recovery_status == "executed":
                verification = {"passed": "ok", "failed": "failed"}.get(incident.verification_status)
                stages["verification"] = (
                    StageState(stage="verification", state=verification, detail=incident.verification_status)  # type: ignore[arg-type]
                    if verification
                    else StageState(stage="verification", state="running" if not done else "pending")
                )
    if incident.faults:  # several faults: the stages summarize them (details are in the fault list)
        total = len(incident.faults)
        recovered = sum(f.status == "recovered" for f in incident.faults)
        if any(f.status == "awaiting_approval" for f in incident.faults):
            stages["safety"] = StageState(stage="safety", state="running", detail="waiting for human approval")
        elif any(f.safety_decision == "approved" for f in incident.faults):
            stages["safety"] = StageState(stage="safety", state="ok", detail="per fault")
        if any(f.status == "recovering" for f in incident.faults):
            stages["recovery"] = StageState(stage="recovery", state="running", detail=f"{recovered}/{total} faults recovered")
        elif any(f.recovery_status == "executed" for f in incident.faults):
            stages["recovery"] = StageState(stage="recovery", state="ok", detail=f"{sum(f.recovery_status == 'executed' for f in incident.faults)} action(s) executed")
        elif any(f.recovery_status == "failed" for f in incident.faults):
            stages["recovery"] = StageState(stage="recovery", state="failed")
        if incident.recovery_state == "FULLY_RECOVERED":
            stages["verification"] = StageState(stage="verification", state="ok", detail=f"{recovered}/{total} faults verified")
        elif incident.recovery_state in ("PARTIALLY_RECOVERED", "FAILED"):
            stages["verification"] = StageState(stage="verification", state="failed", detail=f"{recovered}/{total} faults verified")
    # stages after a rejection or a failure were never reached
    order = list(STAGES)
    stop_at = next((i for i, n in enumerate(order) if stages[n].state in ("failed", "rejected")), None)
    if stop_at is not None:
        for name in order[stop_at + 1 :]:
            if stages[name].state in ("pending", "running"):
                stages[name].state = "skipped"
    return [stages[n] for n in STAGES]


def _reasons(decisions: list[AgentDecision]) -> list[str]:
    safety = [d for d in decisions if d.agent == "safety" and "reasons" in d.output]
    return [str(r) for r in safety[-1].output.get("reasons", [])][:3] if safety else []


class ChaosLab:
    def __init__(
        self,
        registry: SystemRegistry,
        incidents: IncidentRepository,
        store: ChaosStore,
        driver: FaultDriver,
        catalog: dict[str, LabScenario],
        *,
        toxiproxy_available: bool = False,
        poll_s: float = 2.0,
        detect_timeout_s: float = 120.0,
        analysis_timeout_s: float = 300.0,
        grace_s: float = 30.0,
        resolve_wait_s: float = 120.0,
        learned_detection: Callable[[str, list[str]], str | None] | None = None,
    ) -> None:
        self._registry, self._incidents, self._store, self._driver = registry, incidents, store, driver
        self._catalog = catalog
        self._toxiproxy = toxiproxy_available
        self._poll_s, self._detect_s, self._analysis_s, self._grace_s = poll_s, detect_timeout_s, analysis_timeout_s, grace_s
        self._resolve_wait_s = resolve_wait_s
        self._learned = learned_detection  # (system id, services) -> why the learned detector cannot find a fault there now (None: it can)
        self._task: asyncio.Task[None] | None = None
        self._active_id: str | None = None
        self._stop = asyncio.Event()

    # --- catalogue and validation ------------------------------------------------------------

    def scenarios(self) -> list[dict[str, Any]]:
        return [
            {**s.model_dump(), "available": self._available(s)[0], "unavailable_reason": self._available(s)[1]}
            for s in self._catalog.values()
        ]

    def _available(self, scenario: LabScenario) -> tuple[bool, str | None]:
        system = self._registry.get(scenario.system_id)
        if system is None:
            return False, f"system '{scenario.system_id}' is not loaded"
        if scenario.requires_toxiproxy and not self._toxiproxy:
            return False, "needs Toxiproxy (docker compose -f compose.yaml -f compose.chaos.yaml up -d, FAULTPROOF_TOXIPROXY_URL)"
        if scenario.requires_learned_detection:
            reason = self._learned(scenario.system_id, scenario.root_causes) if self._learned else "the learned anomaly detection is not running in this backend"
            if reason:
                return False, reason
        try:
            self._validate_faults(scenario, system)
        except LabError as exc:
            return False, str(exc)
        return True, None

    @staticmethod
    def _validate_faults(scenario: LabScenario, system: SystemConfig) -> None:
        containers = {s.container for s in system.services if s.container}
        bases = {str(s.base_url).rstrip("/") for s in system.services if s.base_url}
        known = {s.id for s in system.services}
        for fault in scenario.faults:
            if fault.type == "stop_container" and fault.container not in containers:
                raise LabError(f"container '{fault.container}' is not part of system '{system.system_id}'")
            if fault.type in ("chaos", "bad_deploy", "pool_leak", "memory_leak") and (fault.service_url or "").rstrip("/") not in bases:
                raise LabError(f"'{fault.service_url}' is not a service URL of system '{system.system_id}'")
            if fault.type in ("pool_leak", "memory_leak") and fault.container not in containers:
                raise LabError(f"container '{fault.container}' is not part of system '{system.system_id}'")
            if fault.type == "bad_deploy":
                service = next((s for s in system.services if s.base_url and str(s.base_url).rstrip("/") == (fault.service_url or "").rstrip("/")), None)
                if service is None or service.release_url is None:
                    raise LabError(f"'{fault.service_url}' has no release endpoint (release_url) in system '{system.system_id}'")
        unknown = [r for r in scenario.root_causes if r not in known]
        if unknown:
            raise LabError(f"ground-truth services {unknown} are not in system '{system.system_id}'")

    # --- lifecycle ---------------------------------------------------------------------------

    @property
    def active_id(self) -> str | None:
        return self._active_id

    async def start(self, scenario_id: str) -> ExperimentRecord:
        scenario = self._catalog.get(scenario_id)
        if scenario is None:
            raise LabError(f"unknown scenario '{scenario_id}'")
        ok, reason = self._available(scenario)
        if not ok:
            raise LabError(reason or "scenario is not available")
        system = self._registry.get(scenario.system_id)
        assert system is not None
        if self._active_id is not None or self._store.running():
            raise LabBusy("another experiment is running; stop it or wait for it to finish")
        if self._incidents.get_open(system.system_id) is not None:
            raise LabBusy(f"system '{system.system_id}' already has an open incident; resolve it first")
        if not await asyncio.to_thread(self._driver.system_healthy, system.system_id):
            raise LabBusy("the test system is not healthy; an experiment needs a clean starting state")

        experiment_id = f"EXP-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        record = self._store.create(experiment_id, scenario.id, scenario.title, system.system_id, _now())
        self._store.add_event(experiment_id, _now(), "started", {"scenario": scenario.id, "faults": [f.label() for f in scenario.faults]})
        self._active_id = experiment_id
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(experiment_id, scenario, system), name=experiment_id)
        return record

    def stop(self, experiment_id: str) -> bool:
        """Ask the running experiment to stop (cleanup follows). False if it is not the running one."""
        if experiment_id != self._active_id:
            return False
        self._stop.set()
        return True

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.shield(self._task)

    async def shutdown(self) -> None:
        if self._task is not None and not self._task.done():
            self._stop.set()
            await asyncio.gather(self._task, return_exceptions=True)

    async def recover_stale(self) -> None:
        """After a crash: experiments still marked running have no task. Undo their faults and close them."""
        for record in self._store.running():
            if record.experiment_id == self._active_id:
                continue
            scenario = self._catalog.get(record.scenario_id)
            ok = await self._cleanup(record.experiment_id, scenario.faults if scenario else [], record.system_id)
            self._store.add_event(record.experiment_id, _now(), "interrupted", {"cleanup_ok": ok})
            self._store.finish(
                record.experiment_id,
                "interrupted",
                _now(),
                ExperimentReport(outcome="unknown", cleanup_ok=ok, notes=["the backend stopped while this experiment was running"]),
            )

    # --- the experiment ----------------------------------------------------------------------

    async def _run(self, experiment_id: str, scenario: LabScenario, system: SystemConfig) -> None:
        store, applied = self._store, []
        injected_at = None
        last_injected_at = ""
        status, outcome = "failed", "unknown"
        incident: IncidentRecord | None = None
        notes: list[str] = []
        seen: set[int] = set()
        try:
            injected_at = _now()
            store.set_injected(experiment_id, injected_at)
            for fault in scenario.faults:
                if fault.delay_s:  # a staggered second fault: the stop button still works while waiting
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=fault.delay_s)
                        break
                    except asyncio.TimeoutError:
                        pass
                applied.append(fault)  # cleanup also covers a fault whose injection call failed half-way
                last_injected_at = _now()
                await asyncio.to_thread(self._driver.inject, fault)
                store.add_event(experiment_id, _now(), "fault_injected", {"fault": fault.label()})

            # With a staggered fault the agents may well finish an analysis BEFORE the second fault exists: only a verdict reached
            # after the last injection counts (Monitoring notices the new failing service and analyses again).
            staggered = any(f.delay_s for f in scenario.faults)
            outcome = await self._follow(experiment_id, system, injected_at, seen, last_injected_at if staggered else None)
            incident = self._find_incident(system.system_id, injected_at)
            status = "stopped" if outcome == "stopped" else "completed"
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        except Exception as exc:  # noqa: BLE001 - the experiment fails, the cleanup below still runs
            log.exception("%s failed", experiment_id)
            notes.append(f"experiment error: {type(exc).__name__}: {str(exc)[:160]}")
            store.add_event(experiment_id, _now(), "error", {"error": type(exc).__name__})
        finally:
            still_active = await asyncio.to_thread(self._still_active, applied)  # BEFORE the lab touches anything
            if still_active:
                store.add_event(experiment_id, _now(), "faults_active_at_cleanup", {"faults": still_active})
            cleanup_ok = await asyncio.shield(self._cleanup(experiment_id, applied, system.system_id))
            healthy = await asyncio.to_thread(self._driver.system_healthy, system.system_id)
            await self._await_resolution(experiment_id, system.system_id, notes)
            incident = incident or (self._find_incident(system.system_id, injected_at) if injected_at else None)
            executed = sum(d.agent == "recovery" and d.status == "ok" for d in self._incidents.list_decisions(incident.incident_id)) if incident else 0
            report = self._report(scenario, incident, outcome, injected_at, healthy, cleanup_ok, notes, executed, still_active)  # type: ignore[arg-type]
            store.add_event(experiment_id, _now(), "finished", {"status": status, "outcome": report.outcome})
            store.finish(experiment_id, status, _now(), report)
            self._active_id = None

    def _find_incident(self, system_id: str, since: str | None) -> IncidentRecord | None:
        if since is None:
            return None
        found = [i for i in self._incidents.list(system_id=system_id, limit=20) if i.detected_at >= since]
        return min(found, key=lambda i: i.detected_at) if found else None

    def _emit_decisions(self, experiment_id: str, incident_id: str, seen: set[int]) -> list[AgentDecision]:
        decisions = self._incidents.list_decisions(incident_id)
        for d in decisions:
            if d.id in seen:
                continue
            seen.add(d.id)
            self._store.add_event(
                experiment_id, d.created_at, f"agent:{d.agent}", {"status": d.status, "attempt": d.attempt, "round": d.round}
            )
        return decisions

    async def _follow(self, experiment_id: str, system: SystemConfig, injected_at: str, seen: set[int], final_after: str | None = None) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._detect_s
        incident: IncidentRecord | None = None
        while True:
            if self._stop.is_set():
                self._store.add_event(experiment_id, _now(), "stop_requested")
                return "stopped"
            if incident is None:
                incident = self._find_incident(system.system_id, injected_at)
                if incident is not None:
                    self._store.set_incident(experiment_id, incident.incident_id)
                    self._store.add_event(
                        experiment_id, incident.detected_at, "alarm", {"incident_id": incident.incident_id, "services": incident.affected_services}
                    )
                    deadline = loop.time() + self._analysis_s
            if incident is not None:
                decisions = self._emit_decisions(experiment_id, incident.incident_id, seen)
                final = next((d for d in reversed(decisions) if d.agent == "orchestrator" and (final_after is None or d.created_at >= final_after)), None)
                if final is not None:
                    return _outcome_from(str(final.output.get("result")))
            if loop.time() >= deadline:
                self._store.add_event(experiment_id, _now(), "timeout", {"waiting_for": "alarm" if incident is None else "agents"})
                return "not_detected" if incident is None else "timed_out"
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll_s)
            except asyncio.TimeoutError:
                pass

    def _still_active(self, faults: list[LabFault]) -> list[str] | None:
        """Labels of injected faults that are still in effect (None if the driver cannot tell)."""
        probe = getattr(self._driver, "fault_active", None)
        if probe is None or not faults:
            return None
        states = [(f, probe(f)) for f in faults]
        if any(s is None for _, s in states):
            return None
        return [f.label() for f, s in states if s]

    async def _await_resolution(self, experiment_id: str, system_id: str, notes: list[str]) -> None:
        """The system is healthy again; give Monitoring a bounded time to close the incident (it needs several clean checks)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._resolve_wait_s
        open_incident = self._incidents.get_open(system_id)
        while open_incident is not None and loop.time() < deadline:
            await asyncio.sleep(min(self._poll_s, 3.0))
            open_incident = self._incidents.get_open(system_id)
        if open_incident is None:
            self._store.add_event(experiment_id, _now(), "incident_resolved")
        else:
            self._store.add_event(experiment_id, _now(), "incident_still_open", {"incident_id": open_incident.incident_id})
            notes.append(f"{open_incident.incident_id} was still open when the experiment ended: Monitoring closes it after its clean checks, a new experiment can start then")

    async def _cleanup(self, experiment_id: str, faults: list[LabFault], system_id: str) -> bool:
        """Undo every fault (best effort, each one on its own) and wait until the system is healthy again."""
        ok = True
        for fault in reversed(faults):
            try:
                await asyncio.to_thread(self._driver.clear, fault)
                self._store.add_event(experiment_id, _now(), "fault_cleared", {"fault": fault.label()})
            except Exception as exc:  # noqa: BLE001
                ok = False
                self._store.add_event(experiment_id, _now(), "cleanup_error", {"fault": fault.label(), "error": type(exc).__name__})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._grace_s
        healthy = await asyncio.to_thread(self._driver.system_healthy, system_id)
        while not healthy and loop.time() < deadline:
            await asyncio.sleep(min(self._poll_s, 3.0))
            healthy = await asyncio.to_thread(self._driver.system_healthy, system_id)
        self._store.add_event(experiment_id, _now(), "system_healthy" if healthy else "system_not_healthy")
        return ok and healthy

    @staticmethod
    def _report(
        scenario: LabScenario,
        incident: IncidentRecord | None,
        outcome: str,
        injected_at: str | None,
        healthy: bool,
        cleanup_ok: bool,
        notes: list[str],
        executed: int = 0,
        still_active: list[str] | None = None,
    ) -> ExperimentReport:
        candidates = [c.service for c in incident.root_cause_candidates] if incident else []
        if outcome == "completed":
            outcome = "unknown"
            notes.append("the pipeline finished without executing a recovery (analysis only)")
        if candidates:
            notes.append(f"top-1 candidate: {candidates[0]}")
        if executed and outcome != "recovered":
            notes.append(f"{executed} recovery action(s) were executed in earlier rounds; the outcome is the final state of the last round")
        action = incident.proposed_action if incident else None
        agents_recovered: bool | None = None
        if still_active is not None:
            agents_recovered = outcome == "recovered" and not still_active
            if still_active:
                notes.append(f"still active when cleanup began and repaired by the LAB, not by the agents: {still_active}")
                if outcome == "recovered":
                    outcome = "partially_recovered"  # the agents said recovered, yet an injected fault was still there
        return ExperimentReport(
            outcome=outcome,  # type: ignore[arg-type]
            incident_id=incident.incident_id if incident else None,
            detected=incident is not None,
            mttd_s=round(_seconds(injected_at, incident.detected_at), 1) if incident and injected_at else None,
            rca_candidates=candidates,
            root_causes=scenario.root_causes,
            rca_hits=[r for r in scenario.root_causes if r in candidates],
            proposed_action=f"{action.type} {action.target or ''}".strip() if action else None,
            safety_decision=incident.safety_decision if incident else None,
            recovery_status=incident.recovery_status if incident else None,
            verification_status=incident.verification_status if incident else None,
            system_healthy_at_end=healthy,
            cleanup_ok=cleanup_ok,
            duration_s=None,
            recovery_state=incident.recovery_state if incident else None,
            faults=[
                {"fault_id": f.fault_id, "root_cause": f.root_cause, "affected_services": f.affected_services, "status": f.status, "action": f"{f.action.type} {f.action.target}" if f.action else None,
                 "verification_status": f.verification_status, "attempts": f.attempts}
                for f in (incident.faults if incident else [])
            ],
            agents_recovered=agents_recovered,
            cleanup_repaired=still_active or [],
            notes=notes,
        )

    # --- reading -----------------------------------------------------------------------------

    def detail(self, experiment_id: str) -> ExperimentDetail | None:
        record = self._store.get(experiment_id)
        if record is None:
            return None
        incident = self._incidents.get(record.incident_id) if record.incident_id else None
        decisions = self._incidents.list_decisions(record.incident_id) if record.incident_id else []
        if incident is not None and incident.faults:
            incident = apply_reconciliation(incident, decisions)  # the same overall state the incident page shows
        report = record.report
        if report is not None:
            report = report.model_copy(update={"duration_s": round(_seconds(record.started_at, record.finished_at), 1) if record.finished_at else None})
        return ExperimentDetail(
            **{**record.model_dump(), "report": report},
            stages=stages_from_state(incident, decisions),
            events=self._store.events(experiment_id),
        )


def _outcome_from(result: str) -> str:
    return {
        "recovered": "recovered",
        "stopped_by_safety": "blocked_by_safety",
        "approval_denied": "blocked_by_safety",
        "approval_expired": "blocked_by_safety",
        "partially_recovered": "partially_recovered",
        "needs_attention": "needs_attention",
        "inconclusive": "inconclusive",
        "recovery_failed": "recovery_failed",
        "verification_failed": "recovery_failed",
        "failed": "analysis_failed",
    }.get(result, "completed")
