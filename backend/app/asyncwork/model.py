"""What is measured about a queue + worker, and what the analysis concludes from it."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# The kinds of async trouble the platform tells apart. Several can hold at once (two independent problems).
ConditionKind = Literal["queue_unreachable", "worker_stopped", "worker_stalled", "retry_loop", "jobs_failing", "backlog_growing", "slow_processing"]
AsyncState = Literal["healthy", "idle", "busy", "degraded", "failed", "no_data"]


class AsyncSignals(BaseModel):
    """Raw measurements over the evaluation window. ``None`` = not measured (not exported / no sample): never a made-up zero."""

    window_s: float
    worker_state: Literal["healthy", "unhealthy", "unreachable", "unknown"] = "unknown"  # the worker's own health endpoint
    queue_unreachable: bool = False  # a caller / the worker reports the queue as unreachable (dependency_up = 0)
    queue_depth: float | None = None
    oldest_pending_age_s: float | None = None
    heartbeat_age_s: float | None = None
    last_success_age_s: float | None = None
    completed: float | None = None  # jobs finished OK in the window
    failed: float | None = None  # jobs finished with an error in the window
    retried: float | None = None  # failed jobs put back on the queue in the window
    duration_p95_s: float | None = None
    backlog_growth_per_min: float | None = None  # slope of the queue depth
    throughput_per_s: float | None = None  # completed jobs per second
    notes: list[str] = Field(default_factory=list)  # what could not be measured, and why

    def measured(self) -> list[str]:
        names = ["queue_depth", "oldest_pending_age_s", "heartbeat_age_s", "last_success_age_s", "completed", "failed", "retried", "duration_p95_s", "backlog_growth_per_min"]
        return [n for n in names if getattr(self, n) is not None]


class AsyncCondition(BaseModel):
    kind: ConditionKind
    service: str  # the component the evidence points at (the worker, or the queue)
    summary: str
    facts: dict[str, Any] = Field(default_factory=dict)
    confidence: Literal["measured", "inferred"] = "measured"  # "inferred": derived from several signals, not read off one metric


class AsyncAssessment(BaseModel):
    system_id: str
    worker: str
    queue: str | None = None
    state: AsyncState
    conditions: list[AsyncCondition] = Field(default_factory=list)
    signals: AsyncSignals
    notes: list[str] = Field(default_factory=list)  # e.g. "queue is filling but jobs complete: a burst, not a fault"
    suggested_recovery: list[str] = Field(default_factory=list)
    queue_persistent: bool = False
    evaluated_at: str = ""

    @property
    def faulty(self) -> bool:
        return bool(self.conditions)

    @property
    def pending(self) -> float:
        return self.signals.queue_depth or 0.0

    def condition(self, kind: str) -> AsyncCondition | None:
        return next((c for c in self.conditions if c.kind == kind), None)
