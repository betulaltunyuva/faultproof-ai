"""The assessment as evidence for Diagnosis and as findings for Monitoring."""

from __future__ import annotations

from datetime import datetime, timedelta

from app.asyncwork.model import AsyncAssessment
from app.schemas.analysis import Evidence


def is_condition_evidence(evidence_id: str) -> bool:
    """``metric:<service>:async:<kind>`` is a conclusion drawn from measurements; ``...:async:signals`` is the raw numbers (context, not a cause)."""
    return ":async:" in evidence_id and not evidence_id.endswith(":signals")


def _onset(a: AsyncAssessment, kind: str) -> str | None:
    """When the condition began, if the measurements say so (heartbeat stopped / the oldest waiting job began to wait): lets Diagnosis order it in time."""
    age = {"worker_stopped": a.signals.heartbeat_age_s, "worker_stalled": a.signals.oldest_pending_age_s, "backlog_growing": a.signals.oldest_pending_age_s}.get(kind)
    try:
        now = datetime.fromisoformat(str(a.evaluated_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (now - timedelta(seconds=float(age))).isoformat(timespec="milliseconds") if age is not None and now.tzinfo is not None else None


def async_evidence(a: AsyncAssessment) -> list[Evidence]:
    out: list[Evidence] = []
    for c in a.conditions:
        out.append(Evidence(
            id=f"metric:{c.service}:async:{c.kind}", kind="metric", service=c.service, summary=c.summary, observed_at=_onset(a, c.kind),
            refers_to=list(dict.fromkeys([c.service, a.worker])), trust="measured", origin="prometheus:async",
        ))
    s = a.signals
    if a.conditions or s.queue_depth:
        parts = [f"worker {s.worker_state}"]
        for label, value, unit in (("queue depth", s.queue_depth, ""), ("oldest pending", s.oldest_pending_age_s, " s"), ("heartbeat age", s.heartbeat_age_s, " s"),
                                   ("last success", s.last_success_age_s, " s ago"), ("completed", s.completed, ""), ("failed", s.failed, ""), ("retried", s.retried, ""),
                                   ("p95 job duration", s.duration_p95_s, " s"), ("backlog growth", s.backlog_growth_per_min, "/min")):
            parts.append(f"{label} {'not measured' if value is None else f'{value:.2f}{unit}'}")
        out.append(Evidence(id=f"metric:{a.worker}:async:signals", kind="metric", service=a.worker, summary="async signals: " + "; ".join(parts), refers_to=[a.worker], trust="measured", origin="prometheus:async"))
    return out


def async_findings(a: AsyncAssessment, confirmed: set[str]) -> dict[str, list[str]]:
    """Confirmed conditions as monitoring symptoms ``{service: [text]}``."""
    findings: dict[str, list[str]] = {}
    for c in a.conditions:
        if c.kind in confirmed:
            findings.setdefault(c.service, []).append(f"async: {c.summary}")
    return findings


def should_store_async_state(stored: dict | None, new: AsyncAssessment) -> bool:
    """A re-analysis that sees a healthy queue must not overwrite the faulty picture stored when the cause was diagnosed."""
    return not (stored and stored.get("conditions") and not new.conditions)
