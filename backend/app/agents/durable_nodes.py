"""Crash-proof orchestration, mixed into the Orchestrator (the agents themselves are untouched).

Every analysis of an incident is a *run* with an owner (the worker's id) and a lease that a heartbeat keeps alive. Before and after every
LangGraph node the full graph state is written to SQLite (a checkpoint with a checksum). If the backend stops, the lease runs out and the
run is *interrupted*; the next start (or another worker) takes it over exactly once and continues at the right place.

Where a run continues (``plan_resume``):

    stage that was in flight        what happens after a restart
    ------------------------------  ---------------------------------------------------------------------------------------------
    monitoring (incident opened)    the incident has no decisions yet: it is analysed from the beginning
    diagnosis / planning / safety   read-only stages: re-entered (the checkpoint says which one was next; finished ones are not repeated)
    simulation                      the sandbox is disposable (leftovers are cleaned at start); the stage is re-entered
    approval (waiting for a person) the old request was cancelled at start; it is NEVER reused: Safety runs again and asks again
    recovery (action in flight)     the action ledger and the executor's own audit log are asked what happened. The action is only
                                    carried out again if the executor PROVES it never received it. Otherwise: executed -> verification;
                                    failed -> reported; unknown -> RECONCILIATION REQUIRED (read-only verification, no second action)
    verification                    read-only: re-entered
    multi-fault execution           finished faults are skipped, steps already carried out go straight to their fault verification

Nothing here claims exactly-once execution of a Docker action (impossible from outside Docker): an action id is written BEFORE the call,
the executor refuses a repeated id, and a result nobody saw is reconciled before anything else is allowed to touch that service.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from langgraph.graph import END

from app.agents.verification_agent import VerificationAgent
from app.durability import ActionRecord, DurabilityStore, RunRecord
from app.reliability.runtime import PROGRESS
from app.tools.executor_client import ExecutorUnavailable

log = logging.getLogger("faultproof.orchestrator")

# outcome of an analysis -> final status of its run
RUN_STATUS_FOR_OUTCOME = {
    "recovered": "recovered",
    "completed": "completed",
    "stopped_by_safety": "needs_attention",
    "approval_denied": "needs_attention",
    "approval_expired": "needs_attention",
    "needs_attention": "needs_attention",
    "partially_recovered": "needs_attention",
    "inconclusive": "needs_attention",
}
READ_ONLY_STAGES = ("diagnosis", "planning", "multi_planning", "simulation", "safety", "verification", "multi_verify", "retry_gate")


@dataclass
class RunStart:
    """What ``open_run`` decided: run the graph (``state``), or do not (``skip`` / ``final`` / ``hold``)."""

    run: RunRecord | None = None
    state: dict[str, Any] = field(default_factory=dict)
    skip: str | None = None  # another worker owns the run / the resume limit was reached
    final: bool = False  # the interrupted run had in fact reached its end: only the finishing steps are missing
    hold: str | None = None  # reconciliation needs a person
    notes: list[str] = field(default_factory=list)
    resumed: bool = False


class DurabilityMixin:
    # provided by the Orchestrator: _repo, _dur, _worker_id, _executor, _http, _approvals, _runs, _routes, _nodes, _system, _record
    _dur: DurabilityStore
    _worker_id: str
    _runs: dict[str, RunRecord]
    _routes: dict[str, Callable[[dict[str, Any]], str]]
    _nodes: set[str]

    # --- checkpoints around every node ---------------------------------------------------------

    def _guard(self, what: str, call: Callable[[], Any]) -> Any:
        """Durability bookkeeping must never be the reason an analysis fails; a failed write is logged (the run just resumes from an older point)."""
        try:
            return call()
        except Exception:  # noqa: BLE001
            log.exception("durability: %s failed", what)
            return None

    def _durable_node(self, name: str, fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
        async def node(state: dict[str, Any]) -> dict[str, Any]:
            incident_id = state["incident_id"]
            run = self._runs.get(incident_id)
            if run is not None:
                self._guard("progress", lambda: self._dur.set_progress(run.run_id, self._worker_id, stage=name, status="awaiting_approval" if name == "approval" else "running", round_=state.get("round", 1)))
                self._guard("checkpoint", lambda: self._dur.save_checkpoint(run.run_id, incident_id, name, "enter", state))
            PROGRESS.enter(incident_id, name)  # what the watchdog watches: the stage, and the last sign of life inside it
            try:
                result = await fn(state)
            finally:
                PROGRESS.leave(incident_id)
            if run is not None:
                merged = {**state, **result}
                self._guard("checkpoint", lambda: self._dur.save_checkpoint(run.run_id, incident_id, name, "exit", merged))
            return result

        node.__name__ = f"durable_{name}"
        return node

    def set_run_status(self, incident_id: str, status: str, note: str | None = None) -> None:
        run = self._runs.get(incident_id)
        if run is not None:
            self._guard("status", lambda: self._dur.set_progress(run.run_id, self._worker_id, status=status, note=note))

    async def _heartbeat(self, run: RunRecord, lease_s: float) -> None:
        while True:
            await asyncio.sleep(max(0.05, lease_s / 3))
            if not self._guard("heartbeat", lambda: self._dur.heartbeat(run.run_id, self._worker_id, lease_s)):
                log.warning("%s: lost the lease of %s (another worker took the run over)", run.incident_id, run.run_id)

    # --- starting / resuming a run -------------------------------------------------------------

    async def open_run(self, incident_id: str, system: Any) -> RunStart:
        cfg = system.durability
        first_round = self._repo.max_round(incident_id) + 1  # type: ignore[attr-defined]
        run = self._dur.start_run(incident_id, self._worker_id, cfg.lease_s, first_round)
        if run is not None:
            return RunStart(run=run, state={"incident_id": incident_id, "round": first_round})
        verdict, existing = self._dur.claim_resume(incident_id, self._worker_id, cfg.lease_s, cfg.max_resumes)
        if verdict == "none":  # the other run finished between the two statements
            run = self._dur.start_run(incident_id, self._worker_id, cfg.lease_s, first_round)
            if run is None:
                return RunStart(skip="busy")
            return RunStart(run=run, state={"incident_id": incident_id, "round": first_round})
        if verdict == "busy":
            log.info("%s: run %s belongs to another worker (%s); not starting a second one", incident_id, existing.run_id if existing else "?", existing.owner_id if existing else "?")  # type: ignore[union-attr]
            return RunStart(skip="busy")
        if verdict == "exhausted":
            log.warning("%s: resume limit reached; a person has to look at this incident", incident_id)
            return RunStart(run=existing, skip="resume_exhausted")
        assert existing is not None
        start = await self.plan_resume(incident_id, system, existing)
        rel = getattr(self, "_rel", None)
        if rel is not None:
            rel.store.event("run_resumed" if not start.hold else "run_held_for_reconciliation", existing.stage or "", "; ".join(start.notes)[:300], incident_id, existing.run_id)
        return start

    async def plan_resume(self, incident_id: str, system: Any, run: RunRecord) -> RunStart:
        """Decide, from the checkpoint and the action ledger, where a taken-over run continues. Never guesses about a real action."""
        cfg = system.durability
        notes: list[str] = [f"resumed (take-over {run.resume_count}) from stage '{run.stage}'"]
        checkpoint, damaged = self._dur.latest_checkpoint(run.run_id)
        if damaged:
            notes.append(f"{damaged} damaged checkpoint(s) were ignored")
        if checkpoint is None:
            state: dict[str, Any] = {"incident_id": incident_id, "round": run.round}
            nxt, final = "diagnosis", False
            notes.append("no usable checkpoint: the run starts again from diagnosis")
            if self._dur.unresolved_actions(incident_id) or self._dur.list_actions(incident_id):
                notes.append("but the incident has recovery actions on record and no checkpoint says where it stopped")
                return await self._reconcile_or_hold(incident_id, system, run, state, notes, force_hold=True)
        else:
            state = dict(checkpoint.state)
            if checkpoint.phase == "exit":
                router = self._routes.get(checkpoint.stage)
                nxt = router(state) if router else checkpoint.stage
                final = nxt == END
            else:
                nxt, final = checkpoint.stage, False
            notes.append(f"checkpoint {checkpoint.seq}: {checkpoint.phase} of '{checkpoint.stage}' -> continue at '{END if final else nxt}'")
        round_ = int(state.get("round", run.round) or 1)

        # the real world first: whatever happened to an action that was in flight decides everything else
        if self._dur.unresolved_actions(incident_id):
            settled = await self._settle_unresolved(incident_id, round_, notes)
            if settled:
                return await self._reconcile_or_hold(incident_id, system, run, state, notes)
        if checkpoint is not None and checkpoint.stage == "recovery" and state.get("reconcile"):
            # The run stopped on an action with an unknown outcome and nothing is unresolved any more: a person (or the executor's own
            # audit log) has said what happened. Go on from THAT, not from the stale "reconciliation required" of the checkpoint (found
            # on the live system: after a person's reconciliation the resumed run ended at once and asked the person again).
            last = next((a for a in self._dur.list_actions(incident_id) if a.round == round_), None)  # newest first
            if last is not None and last.status in ("executed", "not_applied"):
                for key in ("reconcile", "outcome"):
                    state.pop(key, None)
                final, nxt = False, "recovery"  # "executed" goes straight to verification below; "not_applied" back to Safety
                notes.append(f"action {last.action_id} is settled as '{last.status}' (by a person or the executor's audit log): the run goes on from that")
        live = self._live_action_of_incident(incident_id, round_)
        if not final and nxt in ("approval", "recovery"):
            if live is not None and live.status == "executed":
                nxt, state["recovery_ok"] = "verification", True
                notes.append(f"action {live.action_id} was carried out before the interruption: straight to verification, nothing is executed again")
            else:
                if self._approvals is not None:
                    self._approvals.cancel_for_incident(incident_id, "the run that asked was interrupted; a resumed run asks again")
                nxt = "safety"  # tickets and human approvals of the dead process are gone and are never reused: ask again
                notes.append("the approval/ticket of the interrupted run is void: Safety re-evaluates and, if needed, asks a person again")
        if not final and nxt not in self._nodes:
            notes.append(f"stage '{nxt}' does not exist in this graph: starting from diagnosis")
            nxt = "diagnosis"
        state["resume_at"] = "" if final else nxt
        self._guard("progress", lambda: self._dur.set_progress(run.run_id, self._worker_id, stage=nxt if not final else "finishing", status="resuming", round_=round_, note="; ".join(notes)[:400]))
        log.info("%s: %s", incident_id, "; ".join(notes))
        return RunStart(run=self._dur.get_run(run.run_id) or run, state=state, final=final, notes=notes, resumed=True)

    def _live_action_of_incident(self, incident_id: str, round_: int) -> ActionRecord | None:
        for rec in self._dur.list_actions(incident_id):
            if rec.round == round_ and rec.status in ("executing", "executed", "unknown"):
                return rec
        return None

    async def _settle_unresolved(self, incident_id: str, round_: int, notes: list[str]) -> bool:
        """Ask the executor what became of every action whose result was never recorded. True if some stay unknown."""
        still_unknown = False
        for rec in self._dur.unresolved_actions(incident_id):
            status = await self.settle_action(rec)
            notes.append(f"action {rec.action_id} ({rec.action_type} {rec.target}): {status}")
            still_unknown = still_unknown or status == "unknown"
        return still_unknown

    async def settle_action(self, rec: ActionRecord) -> str:
        """executed | failed | not_applied | unknown: what the executor's own audit log says about this action id."""
        if self._executor is None:
            self._dur.finish_action(rec.action_id, "unknown", "no executor to ask")
            return "unknown"
        try:
            found = await self._executor.action_status(rec.action_id)
        except (ExecutorUnavailable, AttributeError):  # executors of older tests/labs cannot answer: that is "unknown", never "not applied"
            self._dur.finish_action(rec.action_id, "unknown", "the executor could not be asked")
            return "unknown"
        if not found.found:
            self._dur.finish_action(rec.action_id, "not_applied", "the executor never received this action id")
            if self._approvals is not None and rec.target is not None:
                self._approvals.unclaim_execution(rec.incident_id, rec.round, f"{rec.action_type}:{rec.target}")  # a proven non-event may be tried again
            return "not_applied"
        if found.status == "executed":
            self._dur.finish_action(rec.action_id, "executed", found.detail or "confirmed by the executor audit log")
            return "executed"
        if found.status in ("failed", "rejected"):
            self._dur.finish_action(rec.action_id, "failed", found.detail)
            return "failed"
        self._dur.finish_action(rec.action_id, "unknown", f"the executor's last word was '{found.status}'")
        return "unknown"

    async def _reconcile_or_hold(self, incident_id: str, system: Any, run: RunRecord, state: dict[str, Any], notes: list[str], force_hold: bool = False) -> RunStart:
        """An action's outcome is unknown. Never run it again. Check the system read-only; a healthy system closes the run, otherwise it waits for a person."""
        round_ = int(state.get("round", run.round) or 1)
        unresolved = self._dur.unresolved_actions(incident_id)
        self._guard("status", lambda: self._dur.set_progress(run.run_id, self._worker_id, status="reconciliation_required", note="a recovery action has an unknown outcome"))
        verified, summary = None, "not checked"
        if system.durability.reconcile_unknown == "verify" and self._executor is not None:
            try:
                check = await VerificationAgent(system, self._http, anomaly=self._anomaly_for(self._repo.get(incident_id))).run()  # type: ignore[attr-defined]
                verified, summary = check.verified, check.summary
            except Exception as exc:  # noqa: BLE001
                summary = f"verification crashed: {exc!r}"[:200]
        self._record({"incident_id": incident_id, "round": round_}, "verification", 1, "ok" if verified is not None else "error",  # type: ignore[attr-defined]
                     {"reconciliation": True, "unresolved_actions": [a.action_id for a in unresolved]},
                     {"verified": bool(verified), "summary": summary, "reconciliation": True})
        if verified and not force_hold:
            for rec in unresolved:
                self._dur.finish_action(rec.action_id, "reconciled", "outcome unconfirmed, but the system was verified healthy afterwards")
            self._repo.set_stage_status(incident_id, _stamp(), verification_status="passed")  # type: ignore[attr-defined]
            notes.append("outcome of the interrupted action is unconfirmed, but verification shows the system healthy: the run is closed as recovered (flagged)")
            state["outcome"] = "recovered"
            state["reconciled"] = True
            return RunStart(run=self._dur.get_run(run.run_id) or run, state=state, final=True, notes=notes, resumed=True)
        notes.append(f"the outcome of {len(unresolved)} action(s) is unknown and the system is not verified healthy ({summary}): nothing is executed again; a person must reconcile")
        self._dur.hold_run(run.run_id, "reconciliation_required", "; ".join(notes)[:400])
        state["outcome"] = "reconciliation_required"
        return RunStart(run=self._dur.get_run(run.run_id) or run, state=state, hold="reconciliation_required", notes=notes, resumed=True)

    # --- watcher -------------------------------------------------------------------------------

    def resume_interrupted(self) -> int:
        """Schedule every unfinished run whose owner stopped refreshing its lease (also those of other, dead workers)."""
        count = 0
        for run in self._dur.stale_runs():
            if run.status == "reconciliation_required":
                continue  # waits for a person
            if run.incident_id in self._active:  # type: ignore[attr-defined]
                continue
            self.schedule(run.incident_id)  # type: ignore[attr-defined]
            count += 1
        return count

    async def run_resume_watcher(self, interval_s: float = 5.0) -> None:
        while True:
            try:
                PROGRESS.watcher_beat = PROGRESS._clock()
                self.resume_interrupted()
                self.drain_deferred()  # room may have been made for analyses that had to wait
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("resume watcher failed")
            await asyncio.sleep(interval_s)

    # --- finishing -----------------------------------------------------------------------------

    def finish_durable_run(self, start: RunStart, outcome: str, final: dict[str, Any]) -> None:
        run = start.run
        if run is None:
            return
        if outcome == "reconciliation_required" or start.hold:
            self._dur.hold_run(run.run_id, "reconciliation_required", "; ".join(start.notes)[:400] or "an action's outcome is unknown")
            return
        status = RUN_STATUS_FOR_OUTCOME.get(outcome, "failed")
        note = "; ".join(start.notes)[:400] if start.notes else ""
        if final.get("reconciled"):
            note = (note + "; " if note else "") + "closed by reconciliation"
        self._dur.finish_run(run.run_id, status, outcome, note)
        self._dur.release_incident_locks(run.incident_id)

    # --- actions: one id, one lock, one ledger row ----------------------------------------------

    def begin_real_action(self, system: Any, incident_id: str, round_: int, action_type: str, target: str | None) -> tuple[ActionRecord | None, str | None]:
        """Lock the service and write the intent. Returns (record, None) or (None, why not)."""
        resource = target or ""
        ok, why = self._dur.acquire_lock(resource, incident_id, self._worker_id, system.durability.lock_ttl_s)
        if not ok:
            return None, f"another recovery holds the service: {why}"
        rec, blocking = self._dur.begin_action(incident_id, round_, action_type, target, self._worker_id)
        if rec is None:
            self._dur.release_lock(resource, incident_id, self._worker_id)
            return None, f"the same action is already on record as '{blocking.status if blocking else '?'}' ({blocking.action_id if blocking else '?'}): it is never started twice"
        return rec, None

    def end_real_action(self, rec: ActionRecord, status: str, detail: str) -> None:
        self._dur.finish_action(rec.action_id, status, detail)
        self._dur.release_lock(rec.target or "", rec.incident_id, self._worker_id)

    async def classify_execution_error(self, rec: ActionRecord, exc: Exception) -> str:
        """The call raised: if it never left (not authorised) the action was not applied; if the answer was lost, ask the executor."""
        from app.agents.recovery_agent import RecoveryNotAuthorized

        if isinstance(exc, RecoveryNotAuthorized):
            self._dur.finish_action(rec.action_id, "not_applied", str(exc)[:300])
            return "not_applied"
        return await self.settle_action(rec)


def _stamp() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
