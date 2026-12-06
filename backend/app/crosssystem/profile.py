"""A system-independent description of a failure and the recovery action taken for it.

Only abstract features are kept: kinds, roles, buckets and booleans derived from the system's own YAML and from the collected evidence. No service
name, container name, URL, log line or other free text enters a profile, so nothing system-specific (or sensitive) can travel with it.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.adaptive import DATA_LOSS_FACTORS
from app.memory.signature import extract_signature
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import dependents_of

GENERIC_SYMPTOMS = ("http_5xx", "high_latency", "dependency_down", "trace_error")  # a whitelist: log-derived tokens are free-form and never travel
SCOPE_BUCKETS = ("none", "few", "many", "most")  # how much of the system depends on the service (relative to the system's own size)
LEVELS = ("low", "medium", "high")
QUALITY = ("weak", "limited", "strong")


class FailureProfile(BaseModel):
    action_type: str
    cause_kind: str = Field(description="Role of the service acted on: http | datastore | worker.")
    cause_criticality: str = "medium"
    cause_dependents: str = "none"
    cause_leaf: bool = Field(False, description="The service depends on nothing else.")
    cause_async_role: str | None = Field(None, description="queue | worker when the system declares asynchronous processing and the service is one of them.")
    queue_persistent: bool | None = Field(None, description="Does the system's queue keep its jobs over a restart (None = the system has no declared queue).")
    symptoms: list[str] = Field(default_factory=list)
    affected_kinds: list[str] = Field(default_factory=list)
    evidence_kinds: list[str] = Field(default_factory=list)
    evidence_quality: str | None = None
    inconclusive: bool = False
    slo_breached: bool | None = None
    data_loss_risk: bool | None = Field(None, description="Does the action risk work that exists only in memory / mid-processing (None = not assessed).")
    risk_level: str | None = None


def _bucket(share: float) -> str:
    return "none" if share <= 0 else "few" if share <= 0.34 else "many" if share <= 0.67 else "most"


def build_profile(system: SystemConfig, graph: Any, *, action_type: str, service_id: str, affected: list[str], evidence: list[dict[str, Any]],
                  risk_factors: list[str] | None, risk_level: str | None, inconclusive: bool = False) -> FailureProfile | None:
    """None when the service is not part of the system (a profile is never invented)."""
    by_id = {s.id: s for s in system.services}
    svc = by_id.get(service_id)
    if svc is None:
        return None
    others = max(1, len(by_id) - 1)
    ev = [e for e in evidence if e.get("kind") not in ("memory", "probe")]
    sig = extract_signature(affected, ev)
    relevant = [e for e in ev if service_id in [str(r) for r in e.get("refers_to", [])] or str(e.get("id", "")).split(":")[1:2] == [service_id]]
    kinds = sorted({str(e.get("kind")) for e in relevant})
    quality = None
    if ev:
        quality = "strong" if len(kinds) >= 3 else "limited" if len(kinds) == 2 else "weak"
        if inconclusive:
            quality = "weak"
    asyn = system.async_work
    role = None
    if asyn is not None:
        role = "queue" if service_id == asyn.queue else "worker" if service_id == asyn.worker else None
    slo = None
    if system.slo is not None and getattr(system.slo, "enabled", True):
        slo = any(str(e.get("id", "")).endswith(":slo") for e in ev)
    loss = None if risk_factors is None else any(f.split(" ")[0] in DATA_LOSS_FACTORS for f in risk_factors)
    return FailureProfile(
        action_type=action_type, cause_kind=svc.kind, cause_criticality=svc.criticality, cause_dependents=_bucket(len(dependents_of(graph, service_id)) / others),
        cause_leaf=not svc.dependencies, cause_async_role=role, queue_persistent=(asyn.queue_persistent if asyn is not None else None),
        symptoms=[k for k in sig.error_kinds if k in GENERIC_SYMPTOMS], affected_kinds=sorted({by_id[a].kind for a in affected if a in by_id}),
        evidence_kinds=kinds, evidence_quality=quality, inconclusive=inconclusive, slo_breached=slo, data_loss_risk=loss, risk_level=risk_level,
    )
