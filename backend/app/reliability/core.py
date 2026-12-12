"""Admission control (backpressure), the progress-based watchdog and the object that ties the reliability pieces to one database."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.reliability.config import ReliabilityConfig
from app.reliability.runtime import DEPS, PROGRESS, scrub
from app.reliability.store import ReliabilityStore

log = logging.getLogger("faultproof.reliability")


class Admission:
    """How many analyses run at once, in total and per system. What does not fit is DEFERRED (kept, with its reason, and started when room is made);
    what does not even fit the waiting list is REJECTED for now and stays an open incident in the database, which is swept again later. Nothing is dropped silently."""

    def __init__(self, cfg: ReliabilityConfig, store: ReliabilityStore) -> None:
        self.cfg, self.store = cfg, store
        self.running: dict[str, str] = {}
        self.deferred: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.rejected_total = 0
        self.deferred_total = 0
        self.sweep_needed = False

    def _per_system(self, system_id: str) -> int:
        return sum(1 for s in self.running.values() if s == system_id)

    def _fits(self, system_id: str) -> str | None:
        if len(self.running) >= self.cfg.max_concurrent_analyses:
            return f"all {self.cfg.max_concurrent_analyses} analysis slots are busy"
        if self._per_system(system_id) >= self.cfg.max_per_system:
            return f"system '{system_id}' already uses its {self.cfg.max_per_system} slot(s); the others stay available to other systems"
        return None

    def admit(self, incident_id: str, system_id: str) -> tuple[bool, str | None]:
        if incident_id in self.running:
            return False, "already running"
        why = self._fits(system_id)
        if why is None:
            self.running[incident_id] = system_id
            self.deferred.pop(incident_id, None)
            return True, None
        if incident_id in self.deferred:
            return False, self.deferred[incident_id]["reason"]
        if len(self.deferred) >= self.cfg.max_queue:
            self.rejected_total += 1
            self.sweep_needed = True
            self.store.event("analysis_rejected", system_id, f"waiting list full ({self.cfg.max_queue}); the incident stays open and is retried later: {why}", incident_id)
            return False, "rejected: waiting list full"
        self.deferred[incident_id] = {"system_id": system_id, "reason": why, "since": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        self.deferred_total += 1
        self.store.event("analysis_deferred", system_id, why, incident_id)
        return False, why

    def release(self, incident_id: str) -> None:
        self.running.pop(incident_id, None)

    def next_ready(self) -> tuple[str, str] | None:
        """The deferred analysis to start now: among those that fit, the one of the system with the fewest running analyses (fair), then the oldest."""
        best: tuple[int, int, str, str] | None = None
        for order, (incident_id, info) in enumerate(self.deferred.items()):
            if self._fits(info["system_id"]) is None:
                key = (self._per_system(info["system_id"]), order, incident_id, info["system_id"])
                if best is None or key < best:
                    best = key
        return (best[2], best[3]) if best else None

    def snapshot(self) -> dict[str, Any]:
        return {
            "running": len(self.running), "max_concurrent": self.cfg.max_concurrent_analyses, "max_per_system": self.cfg.max_per_system,
            "per_system": {s: self._per_system(s) for s in sorted(set(self.running.values()))},
            "deferred": [{"incident_id": i, **info} for i, info in self.deferred.items()], "max_queue": self.cfg.max_queue,
            "deferred_total": self.deferred_total, "rejected_total": self.rejected_total,
        }


class Reliability:
    """One per backend process: configuration, event store, admission control, recovery slots; shares the process-wide progress and breaker trackers."""

    def __init__(self, db_path: Path | str, config: ReliabilityConfig | None = None) -> None:
        self.config = config or ReliabilityConfig()
        self.store = ReliabilityStore(db_path)
        self.admission = Admission(self.config, self.store)
        self.recovery_slots = asyncio.Semaphore(self.config.max_concurrent_recoveries)
        self.started_at = time.time()
        DEPS.configure(self.config.breaker_failures, self.config.breaker_cooldown_s, self.config.breaker_max_cooldown_s)
        DEPS.on_event = lambda kind, comp, detail: self.store.event(kind, comp, detail)
        DEPS.restore(self.store.breakers())  # a restart does not forget a dependency that was failing
        DEPS.on_change = self.store.save_breaker

    def persistence_ok(self) -> tuple[bool, str]:
        """Can the platform write its critical records right now? A real write, read back."""
        try:
            took = self.store.probe_write()
            return True, f"database write ok in {took * 1000:.0f} ms"
        except Exception as exc:  # noqa: BLE001
            return False, f"the database cannot be written ({type(exc).__name__})"


class Watchdog:
    """Finds runs that make NO progress and acts on them safely.

    Progress is any sign of life inside a stage: a checkpoint, a model / Prometheus / executor call, a verification probe. A stage that is merely LONG but still
    shows signs of life is never flagged; waiting for a person is not watched (it has its own approval timeout). A flagged run of THIS worker is cancelled cleanly:
    the existing crash-proof path then marks it interrupted and resumes it, asking the action ledger and the executor about any action in flight before anything is
    repeated. After ``max_stuck_cancels`` the run is finished as needs_attention instead of being cancelled again, so there is no endless loop.
    """

    def __init__(self, rel: Reliability, durability: Any, worker_id: str, cancel: Callable[[str], bool], approvals: Any = None, now: Callable[[], float] = time.time) -> None:
        self.rel, self.dur, self.worker_id, self._cancel, self.approvals, self._now = rel, durability, worker_id, cancel, approvals, now
        self.false_alarms_avoided = 0
        self._long_seen: set[tuple[str, str, float]] = set()
        self.last_scan_wall: float | None = None

    @staticmethod
    def _wall(stamp: str | None) -> float | None:
        try:
            return datetime.fromisoformat(stamp).timestamp() if stamp else None
        except ValueError:
            return None

    def _idle_s(self, run: Any, own: bool) -> tuple[float, float]:
        """(seconds since the last sign of life, seconds in this stage). Own runs use the live tracker; foreign runs only the persisted checkpoints."""
        info = PROGRESS.info(run.incident_id) if own else None
        if info is not None:
            return (PROGRESS.idle_s(run.incident_id) or 0.0), max(0.0, PROGRESS._clock() - info.since)
        last = max(filter(None, [self._wall(self.rel.store.last_checkpoint_at(run.run_id)), self._wall(run.started_at)]), default=self._now())
        return max(0.0, self._now() - last), max(0.0, self._now() - last)

    def scan(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cfg = self.rel.config
        self.last_scan_wall = self._now()
        for run in self.dur.list_runs(300):
            if run.finished_at is not None:
                continue
            open_flag = next((f for f in self.rel.store.flags(open_only=True) if f["run_id"] == run.run_id), None)
            timeout = cfg.stage_timeout_s.get(run.stage or "")
            watched = run.status == "running" and timeout is not None and self.dur.lease_live(run)
            if not watched:
                if open_flag is not None and run.status in ("awaiting_approval", "interrupted", "resuming") and run.stage != open_flag["stage"]:
                    self.rel.store.resolve_flag(run.run_id)
                continue
            own = run.owner_id == self.worker_id
            idle, in_stage = self._idle_s(run, own)
            if idle <= timeout:
                if in_stage > timeout:  # long but alive: the case a naive timeout would get wrong
                    key = (run.run_id, run.stage or "", round(PROGRESS.info(run.incident_id).since, 1) if PROGRESS.info(run.incident_id) else 0.0)
                    if key not in self._long_seen:
                        self._long_seen.add(key)
                        self.false_alarms_avoided += 1
                        self.rel.store.event("watchdog_long_but_alive", run.stage or "", f"stage '{run.stage}' has run {in_stage:.0f}s (> {timeout:.0f}s) but showed life {idle:.1f}s ago: not stuck", run.incident_id, run.run_id)
                if open_flag is not None and run.stage != open_flag["stage"]:
                    self.rel.store.resolve_flag(run.run_id)
                continue
            found.append(self._handle(run, own, idle, timeout, open_flag))
        self._orphan_approvals()
        return found

    def _handle(self, run: Any, own: bool, idle: float, timeout: float, flag: dict[str, Any] | None) -> dict[str, Any]:
        cancels = flag["cancels"] if flag else 0
        stage = run.stage or ""
        if not own:
            action = "recorded_only"
            detail = f"stage '{stage}' shows no progress for {idle:.0f}s (limit {timeout:.0f}s); the run belongs to worker {run.owner_id}, which handles it"
            cancelled = False
        elif cancels >= self.rel.config.max_stuck_cancels:
            self.dur.finish_run(run.run_id, "needs_attention", "stuck", f"watchdog: stage '{stage}' stopped making progress {cancels + 1} times; not cancelled again, a person should look")
            self.dur.release_incident_locks(run.incident_id)
            self._cancel(run.incident_id)
            action, cancelled = "finished_needs_attention", False
            detail = f"stage '{stage}' stuck again after {cancels} cancel(s): the run is finished as needs_attention (no automatic retry loop)"
        else:
            cancelled = self._cancel(run.incident_id)
            action = "cancelled_for_resume" if cancelled else "recorded_only"
            detail = (f"stage '{stage}' shows no progress for {idle:.0f}s (limit {timeout:.0f}s): the task is cancelled; the crash-proof resume continues it from its checkpoint and "
                      "asks the action ledger/executor about any action in flight before anything is repeated") if cancelled else f"stage '{stage}' stuck for {idle:.0f}s but no task of this worker could be cancelled"
        row = self.rel.store.flag(run.run_id, run.incident_id, stage, idle, timeout, action, cancelled)
        if flag is None or action != flag.get("action") or row["detections"] <= 1:
            self.rel.store.event("watchdog_stuck", stage, detail, run.incident_id, run.run_id)
        return {"run_id": run.run_id, "incident_id": run.incident_id, "stage": stage, "idle_s": round(idle, 1), "timeout_s": timeout, "action": action}

    def _orphan_approvals(self) -> None:
        """A pending approval whose run no longer exists (or no longer lives) is not trustworthy: nobody is waiting for it, so it is cancelled and can never be used."""
        if self.approvals is None:
            return
        try:
            live = {r.incident_id for r in self.dur.list_runs(300) if r.finished_at is None and self.dur.lease_live(r)}
            for a in self.approvals.list("pending", 200):
                if a.incident_id not in live:
                    self.approvals.cancel(a.approval_id, "watchdog: the run that asked is gone; this request can no longer be used")
                    self.rel.store.event("approval_invalidated", "approval", f"approval {a.approval_id} had no live run behind it", a.incident_id)
        except Exception:  # noqa: BLE001
            log.exception("orphan approval check failed")

    async def run_forever(self) -> None:
        while True:
            try:
                PROGRESS.watcher_beat = PROGRESS._clock()
                self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the watchdog itself must never die
                log.exception("watchdog scan failed")
            await asyncio.sleep(self.rel.config.watch_interval_s)


__all__ = ["Admission", "Reliability", "Watchdog", "scrub"]
