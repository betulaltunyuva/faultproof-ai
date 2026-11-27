"""Structured outputs of the Diagnosis and Planning agents (what the LLM must return)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.incident import ProposedActionType


class Evidence(BaseModel):
    """One piece of collected evidence: a log record or a metric reading, with a stable id."""

    id: str
    kind: Literal["log", "metric"]
    service: str
    summary: str
    refers_to: list[str] = Field(default_factory=list, description="Services this evidence is about.")


class DiagnosisCandidate(BaseModel):
    service: str
    reason: str = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


class DiagnosisResult(BaseModel):
    """Ranked root-cause candidates (most likely first) plus what the model is unsure about."""

    candidates: list[DiagnosisCandidate] = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)


class PlanOption(BaseModel):
    type: ProposedActionType
    target: str | None = None
    rationale: str = Field(min_length=1)


class PlanResult(BaseModel):
    """Recovery options, best first. The first option becomes the incident's proposed action."""

    options: list[PlanOption] = Field(min_length=1)
