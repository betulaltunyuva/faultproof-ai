"""Risk classification of a proposed recovery action. Deterministic, rule-based, no LLM.

Risk is computed from facts in the system definition (service criticality, kind, who depends on it), the action type
and the state of the incident. A risk score or any other risk statement from the LLM is never read: the model cannot
lower the risk or approve anything. The result decides whether the action may run automatically (``risk.auto_approve_up_to``
in the YAML), needs a human approval, or must not run at all (``unacceptable``).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.incident import IncidentRecord
from app.schemas.system import ServiceConfig, SystemConfig
from app.tools.dependency_graph import build_dependency_graph, dependents_of

RiskLevel = Literal["low", "medium", "high", "unacceptable"]
LEVEL_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "unacceptable": 3}
ACTION_POINTS = {"restart": 1, "rollback_config": 0, "rollback_deployment": 1}  # reverting a test/fault configuration is reversible; switching the running release back changes live code (undone by deploying again)
CRITICALITY_POINTS = {"low": 0, "medium": 1, "high": 2}
UNACCEPTABLE_AT = 7


class RiskFactor(BaseModel):
    name: str
    points: int
    detail: str


class RiskAssessment(BaseModel):
    level: RiskLevel
    points: int
    factors: list[RiskFactor] = Field(default_factory=list)
    expected_impact: str = ""
    auto_approve_up_to: str = "high"
    decision: Literal["auto", "approval_required", "rejected"] = "auto"

    @property
    def needs_approval(self) -> bool:
        return self.decision == "approval_required"


def _async_factors(system: SystemConfig, incident: IncidentRecord, action_type: str, service: ServiceConfig) -> list[RiskFactor]:
    """Jobs are other people's work: an action that can lose or duplicate them is riskier. Only systems with an `async:` section and a recorded queue state."""
    cfg, st = system.async_work, incident.async_state
    if cfg is None or not st or action_type != "restart":
        return []
    signals = st.get("signals") or {}
    pending = float(signals.get("queue_depth") or 0)
    kinds = {c.get("kind") for c in st.get("conditions", [])}
    out: list[RiskFactor] = []
    if service.id == cfg.queue and pending > 0 and not cfg.queue_persistent:
        out.append(RiskFactor(name="queued_jobs_lost", points=3, detail=f"'{service.id}' keeps its jobs in memory: restarting it drops the {pending:.0f} job(s) waiting"))
    if service.id == cfg.worker and "worker_stalled" in kinds:
        out.append(RiskFactor(name="jobs_in_flight", points=2, detail=f"'{service.id}' is alive but takes no work: a job may be mid-processing and could be lost or run twice after a restart"))
    return out


def assess_risk(system: SystemConfig, incident: IncidentRecord, recovery_attempts_used: int = 0) -> RiskAssessment | None:
    """None when there is nothing to assess (no action, ``no_action`` or an unknown target)."""
    action = incident.proposed_action
    if action is None or action.type == "no_action":
        return None
    service = next((s for s in system.services if s.container == action.target), None)
    if service is None:
        return None
    policy = system.safety.risk
    graph = build_dependency_graph(system)
    dependents = sorted(dependents_of(graph, service.id))

    factors = [
        RiskFactor(name="action_type", points=ACTION_POINTS.get(action.type, 1), detail=f"'{action.type}' on '{service.id}'"),
        RiskFactor(name="service_criticality", points=CRITICALITY_POINTS[service.criticality], detail=f"'{service.id}' is {service.criticality}-criticality"),
        RiskFactor(
            name="blast_radius",
            points=0 if not dependents else 1 if len(dependents) <= 2 else 2,
            detail=f"{len(dependents)} service(s) depend on it: {dependents or 'none'}",
        ),
    ]
    if service.kind == "datastore":
        factors.append(RiskFactor(name="stateful_component", points=1, detail="a datastore: restarting it can drop in-flight data"))
    for other in incident.faults:
        if other.status != "recovered" and other.root_cause != (incident.root_cause_candidates[0].service if incident.root_cause_candidates else service.id) and other.root_cause in dependents:
            factors.append(RiskFactor(name="interrupts_other_fault", points=1, detail=f"it also interrupts {other.fault_id} ('{other.root_cause}'), a separate fault that is not repaired yet"))
    factors.extend(_async_factors(system, incident, action.type, service))
    if incident.diagnosis_source == "fallback":
        factors.append(RiskFactor(name="fallback_diagnosis", points=2, detail="the model was unavailable; the ranking is rule-based, not model-checked"))
    if incident.diagnosis_inconclusive:
        factors.append(RiskFactor(name="inconclusive_diagnosis", points=2, detail="the hypothesis tests did not separate the candidates"))
    top = incident.root_cause_candidates[0].service if incident.root_cause_candidates else None
    if top is not None and top != service.id:
        factors.append(RiskFactor(name="not_top_candidate", points=1, detail=f"the leading root-cause candidate is '{top}', not '{service.id}'"))
    if recovery_attempts_used > 0:
        factors.append(RiskFactor(name="previous_attempt_failed", points=1, detail=f"{recovery_attempts_used} earlier recovery attempt(s) did not fix it"))

    points = sum(f.points for f in factors)
    violations: list[str] = []
    if action.type not in system.safety.allowed_action_types:
        violations.append(f"'{action.type}' is not an allowed action type")
    if action.type not in service.allowed_actions:
        violations.append(f"'{action.type}' is not allowed for '{service.id}'")
    if service.id in system.safety.protected_services:
        violations.append(f"'{service.id}' is a protected service")
    if violations:
        factors.append(RiskFactor(name="policy_violation", points=UNACCEPTABLE_AT, detail="; ".join(violations)))
        points += UNACCEPTABLE_AT

    # "unacceptable" means a rule is broken, never just a pile of small risks (those end at "high", which can need a human)
    level: RiskLevel = "unacceptable" if violations else "high" if points >= 4 else "medium" if points >= 2 else "low"
    if level == "unacceptable":
        decision = "rejected"
    elif LEVEL_ORDER[level] <= LEVEL_ORDER[policy.auto_approve_up_to]:
        decision = "auto"
    else:
        decision = "approval_required"
    impact = (
        f"{action.type} of '{service.id}' interrupts it briefly; "
        + (f"{', '.join(dependents)} will see errors until it is back" if dependents else "no other service depends on it")
    )
    return RiskAssessment(
        level=level, points=points, factors=factors, expected_impact=impact, auto_approve_up_to=policy.auto_approve_up_to, decision=decision  # type: ignore[arg-type]
    )
