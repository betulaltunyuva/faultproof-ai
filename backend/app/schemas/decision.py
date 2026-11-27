"""Record of one agent run on one incident (input summary, output, outcome, time)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel

DecisionStatus = Literal["ok", "invalid_output", "error"]


class AgentDecision(BaseModel):
    id: int
    incident_id: str
    agent: str
    attempt: int
    round: int = 1
    status: DecisionStatus
    input_summary: dict[str, Any]
    output: dict[str, Any]
    created_at: str
