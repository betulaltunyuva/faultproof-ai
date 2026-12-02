"""Incident schemas. ``IncidentState`` is the shared state the agents pass to each other."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


ProposedActionType = Literal["restart", "rollback_config", "no_action"]


class RootCauseCandidate(BaseModel):
    """A possible root cause and the evidence it rests on (log record ids, metric ids)."""

    service: str
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)


class ProposedAction(BaseModel):
    """A recovery proposal. ``target`` is a container name (None for ``no_action``)."""

    type: ProposedActionType
    target: str | None = None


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
    diagnosis_source: Literal["llm", "mock", "fallback"] = "llm"  # who produced the ranking: a live model, the mock, or the rule-based fallback


class IncidentRecord(IncidentState):
    """An incident as stored in the history: the agent state plus bookkeeping fields."""

    status: Literal["open", "resolved"] = "open"
    detected_at: str
    updated_at: str
    resolved_at: str | None = None
