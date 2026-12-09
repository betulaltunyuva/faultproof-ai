"""Incident schemas. ``IncidentState`` is the shared state the agents pass to each other."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


ProposedActionType = Literal["restart", "rollback_config", "rollback_deployment", "no_action"]


class RootCauseCandidate(BaseModel):
    """A possible root cause and the evidence it rests on (log record ids, metric ids)."""

    service: str
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)


class ProposedAction(BaseModel):
    """A recovery proposal. ``target`` is a container name (None for ``no_action``)."""

    type: ProposedActionType
    target: str | None = Field(None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")  # a container name, nothing else (no paths, spaces, shell syntax)


FaultStatus = Literal["detected", "planned", "awaiting_approval", "recovering", "recovered", "failed", "needs_attention", "inconclusive"]
RecoveryState = Literal["FULLY_RECOVERED", "PARTIALLY_RECOVERED", "SLO_DEGRADED", "FAILED", "NEEDS_ATTENTION", "INCONCLUSIVE"]


class FaultState(BaseModel):
    """One independent root cause inside an incident, with its own evidence, action and verification.

    An incident is "everything wrong with one system right now"; a fault is one reason for it. A cascade (one root cause that makes
    other services fail) is ONE fault with several affected services; two unrelated causes are TWO faults.
    """

    fault_id: str = Field(pattern=r"^F\d+$")
    root_cause: str
    affected_services: list[str] = Field(default_factory=list, description="The root cause and the services failing because of it.")
    evidence_ids: list[str] = Field(default_factory=list)
    contradicting: list[str] = Field(default_factory=list)
    masked_by: list[str] = Field(default_factory=list, description="Failing dependencies that also hurt this service: it has its own cause as well.")
    model_named: bool = Field(True, description="False when the model did not name this cause and the evidence did.")
    first_seen_at: str | None = None
    status: FaultStatus = "detected"
    action: ProposedAction | None = None
    rationale: str = ""
    expected_impact: str = ""
    depends_on: list[str] = Field(default_factory=list, description="Fault ids that must be repaired first.")
    risk_level: str | None = None
    safety_decision: str = "pending"
    recovery_status: str = "not_started"
    verification_status: str = "not_started"
    verification_summary: str = ""
    attempts: int = 0
    notes: list[str] = Field(default_factory=list)


class IncidentState(BaseModel):
    """Shared agent state. Monitoring fills the first four fields; later phases fill the rest."""

    incident_id: str = Field(pattern=r"^INC-\d{3,}$")
    system_id: str
    affected_services: list[str] = Field(default_factory=list)
    symptoms: list[str] = Field(default_factory=list)
    root_cause_candidates: list[RootCauseCandidate] = Field(default_factory=list)
    proposed_action: ProposedAction | None = None
    safety_decision: str = "pending"
    recovery_status: str = "not_started"
    verification_status: str = "not_started"
    diagnosis_inconclusive: bool = False
    faults: list[FaultState] = Field(default_factory=list)  # only filled when several independent causes (or a multi-fault history) exist
    recovery_state: RecoveryState | None = None  # the honest overall state once faults are tracked
    state_reconciled: str | None = None  # set only on read: why the shown overall state differs from the stored one (older records)
    service_first_seen: dict[str, str] = Field(default_factory=dict)  # when Monitoring first saw each service failing
    async_state: dict[str, Any] | None = None  # the queue/worker assessment taken at diagnosis time (only systems with an `async:` section)
    rca_state: dict[str, Any] | None = None  # the reasoning record of the latest diagnosis: roles, time order, evidence quality, history of diagnoses (Feature 9)
    diagnosis_source: Literal["llm", "mock", "fallback"] = "llm"  # who produced the ranking: a live model, the mock, or the rule-based fallback


class IncidentRecord(IncidentState):
    """An incident as stored in the history: the agent state plus bookkeeping fields."""

    status: Literal["open", "resolved"] = "open"
    detected_at: str
    updated_at: str
    resolved_at: str | None = None
    first_bad_at: str | None = None  # Monitoring's first failing check of the streak that opened the incident
