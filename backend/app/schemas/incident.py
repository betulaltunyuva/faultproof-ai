"""Incident schemas. ``IncidentState`` is the shared state the agents pass to each other."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class IncidentState(BaseModel):
    """Shared agent state. Monitoring fills the first four fields; later phases fill the rest."""

    incident_id: str = Field(pattern=r"^INC-\d{3,}$")
    system_id: str
    affected_services: list[str] = Field(default_factory=list)
    symptoms: list[str] = Field(default_factory=list)
    root_cause_candidates: list[str] = Field(default_factory=list)
    proposed_action: str | None = None
    safety_decision: str = "pending"
    recovery_status: str = "not_started"
    verification_status: str = "not_started"


class IncidentRecord(IncidentState):
    """An incident as stored in the history: the agent state plus bookkeeping fields."""

    status: Literal["open", "resolved"] = "open"
    detected_at: str
    updated_at: str
    resolved_at: str | None = None
