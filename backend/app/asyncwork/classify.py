"""Pure analysis: from measured signals to the kind of async trouble. No I/O, no system names: every number comes from the ``async:`` config."""

from __future__ import annotations

from datetime import datetime, timezone

from app.asyncwork.model import AsyncAssessment, AsyncCondition, AsyncSignals
from app.schemas.system import AsyncConfig, SystemConfig

RECOVERY_HINTS = {
    "queue_unreachable": "Restore the queue first (its restart is high risk and needs approval when jobs are waiting and the queue is not persistent); workers recover on their own afterwards.",
    "worker_stopped": "Restart the worker: waiting jobs stay in the queue and are processed afterwards.",
    "worker_stalled": "The worker is alive but takes no work: restart it only after checking that no job is mid-processing (risk-rated, may need approval). Never purge the queue.",
    "retry_loop": "Jobs fail and are retried: find the failure first (logs, injected configuration); restarting does not fix the cause. Roll back the faulty configuration if one is known.",
    "jobs_failing": "The worker runs but its jobs fail: roll back the faulty configuration; do not re-queue failed jobs automatically (they could run twice).",
    "backlog_growing": "The queue grows faster than it is worked off: more capacity or a fix for the slow stage is needed; a restart alone does not help. Needs a person if it persists.",
    "slow_processing": "Jobs complete but far too slowly: remove the injected delay / roll back configuration; a restart rarely helps.",
}


def _f(v: float | None, unit: str = "") -> str:
    return "not measured" if v is None else f"{v:.0f}{unit}" if abs(v) >= 10 else f"{v:.2f}{unit}"


def assess_async(system: SystemConfig, signals: AsyncSignals, cfg: AsyncConfig | None = None, now: str | None = None) -> AsyncAssessment:
    cfg = cfg or system.async_work
    if cfg is None:
        raise ValueError(f"system '{system.system_id}' has no 'async' section")
    t, s = cfg.thresholds, signals
    conditions: list[AsyncCondition] = []
    notes: list[str] = []
    depth = s.queue_depth or 0.0
    oldest = s.oldest_pending_age_s or 0.0
    done, failed, retried = s.completed or 0.0, s.failed or 0.0, s.retried or 0.0
    finished = done + failed
    workload = depth > 0 or oldest > 0 or finished > 0 or retried > 0
    queue_id = cfg.queue or cfg.worker
    have_signal = bool(s.measured()) or s.worker_state != "unknown" or s.queue_unreachable
    if not have_signal:
        return AsyncAssessment(system_id=system.system_id, worker=cfg.worker, queue=cfg.queue, state="no_data", signals=s, notes=["no async signal could be read"] + s.notes,
                               queue_persistent=cfg.queue_persistent, evaluated_at=now or datetime.now(timezone.utc).isoformat(timespec="seconds"))

    if s.queue_unreachable:
        conditions.append(AsyncCondition(kind="queue_unreachable", service=queue_id, summary=f"'{queue_id}' is reported unreachable (dependency_up = 0); jobs cannot be queued or taken", facts={"queue_depth": s.queue_depth}))

    # the heartbeat is written TO the queue: a missing heartbeat while the queue is unreachable says nothing about the worker
    hb_old = s.heartbeat_age_s is not None and s.heartbeat_age_s > t.heartbeat_max_age_s
    stopped = s.worker_state == "unreachable" or (hb_old and not s.queue_unreachable)
    if stopped and not (s.queue_unreachable and s.worker_state != "unreachable"):
        why = "its health endpoint does not answer" if s.worker_state == "unreachable" else f"its last heartbeat is {_f(s.heartbeat_age_s, ' s')} old (limit {t.heartbeat_max_age_s:g} s)"
        conditions.append(AsyncCondition(kind="worker_stopped", service=cfg.worker, summary=f"worker '{cfg.worker}' is not running: {why}", facts={"heartbeat_age_s": s.heartbeat_age_s, "worker_state": s.worker_state, "pending": depth}))

    alive = not stopped
    # alive but taking (almost) nothing: jobs wait, the oldest has waited long, and fewer than min_jobs finished (done, failed or retried) in the window.
    # A worker that finishes one job per half minute while twelve wait is stuck for every practical purpose.
    no_progress = finished + retried < t.min_jobs
    if alive and not s.queue_unreachable and depth > 0 and oldest > t.stuck_after_s and no_progress:
        conditions.append(AsyncCondition(
            kind="worker_stalled", service=cfg.worker, confidence="inferred",
            summary=(f"worker '{cfg.worker}' is alive but takes {'no' if finished + retried == 0 else 'almost no'} work: {depth:.0f} job(s) waiting, the oldest for {_f(oldest, ' s')}, "
                     f"{finished + retried:.0f} finished in {s.window_s:g} s"
                     + (f", last success {_f(s.last_success_age_s, ' s')} ago" if s.last_success_age_s is not None else "")),
            facts={"pending": depth, "oldest_pending_age_s": oldest, "completed": done, "finished": finished + retried, "last_success_age_s": s.last_success_age_s}))

    attempts = finished + retried
    if retried >= 2 and attempts >= t.min_jobs and retried / attempts >= t.retry_ratio:
        conditions.append(AsyncCondition(kind="retry_loop", service=cfg.worker, summary=f"{retried:.0f} of {attempts:.0f} job attempts in {s.window_s:g} s were retries: jobs fail and are put back", facts={"retried": retried, "attempts": attempts, "failed": failed}))
    elif finished >= t.min_jobs and failed / finished >= t.failure_ratio:
        conditions.append(AsyncCondition(kind="jobs_failing", service=cfg.worker, summary=f"{failed:.0f} of {finished:.0f} finished jobs failed ({failed / finished:.0%}); the worker itself is up", facts={"failed": failed, "finished": finished}))

    stalled_or_stopped = any(c.kind in ("worker_stalled", "worker_stopped", "queue_unreachable") for c in conditions)
    growth = s.backlog_growth_per_min
    if depth >= t.min_backlog and (growth or 0) > 0 and not stalled_or_stopped:
        if oldest > t.stuck_after_s:  # the queue grows AND the oldest job has waited long: work arrives faster than it is done
            conditions.append(AsyncCondition(kind="backlog_growing", service=cfg.worker, confidence="inferred", summary=f"queue depth {depth:.0f} and growing {_f(growth)}/min; the oldest job waits {_f(oldest, ' s')}; completed {done:.0f} in {s.window_s:g} s", facts={"queue_depth": depth, "growth_per_min": growth, "oldest_pending_age_s": oldest}))
        else:
            notes.append(f"{depth:.0f} jobs waiting and the queue is growing, but the oldest waits only {_f(oldest, ' s')} and jobs complete: a burst of load, not a fault")
    elif depth >= t.min_backlog and not stalled_or_stopped and oldest <= t.stuck_after_s and done > 0:
        notes.append(f"{depth:.0f} jobs waiting, completed {done:.0f} in {s.window_s:g} s, queue not growing: normal busy period")

    if t.slow_p95_s is not None and s.duration_p95_s is not None and done >= 2 and s.duration_p95_s > t.slow_p95_s:
        conditions.append(AsyncCondition(kind="slow_processing", service=cfg.worker, summary=f"job processing p95 is {_f(s.duration_p95_s, ' s')} (limit {t.slow_p95_s:g} s); jobs complete, but slowly", facts={"duration_p95_s": s.duration_p95_s}))

    if not workload and not conditions:
        state = "idle"
        notes.append("no jobs queued, none processed in the window: nothing to judge (an idle system is not a faulty one)")
    elif not conditions:
        state = "busy" if notes else "healthy"
    else:
        state = "failed" if any(c.kind in ("queue_unreachable", "worker_stopped", "worker_stalled") for c in conditions) else "degraded"
    if s.heartbeat_age_s is None and system.async_work and cfg.metrics.heartbeat_ts and s.worker_state == "healthy":
        notes.append("no heartbeat sample although the worker answers: heartbeat is not judged")
    hints = list(dict.fromkeys(RECOVERY_HINTS[c.kind] for c in conditions))
    if len(conditions) > 1:
        hints.insert(0, f"{len(conditions)} problems at once ({', '.join(c.kind for c in conditions)}): handle them one by one, deepest dependency first.")
    return AsyncAssessment(
        system_id=system.system_id, worker=cfg.worker, queue=cfg.queue, state=state, conditions=conditions, signals=s, notes=notes + s.notes, suggested_recovery=hints,
        queue_persistent=cfg.queue_persistent, evaluated_at=now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
