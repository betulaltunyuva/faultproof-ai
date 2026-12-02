"""Structured outputs of the Diagnosis and Planning agents (what the LLM must return)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.incident import ProposedActionType


class Evidence(BaseModel):
    """One piece of collected evidence: a log record or a metric reading, with a stable id."""

    id: str
    kind: Literal["log", "metric", "probe", "trace", "memory"]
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


class ProbeResult(BaseModel):
    """One read-only verification test the Diagnosis Agent ran to separate rival hypotheses."""

    test: Literal["health_probe", "error_logs_probe"]
    service: str
    ok: bool = Field(description="False when the test itself could not run (the result is then 'no evidence').")
    finding: str
    evidence_id: str | None = None


class HypothesisAssessment(BaseModel):
    """A root-cause hypothesis weighed against the evidence.

    ``score`` is a transparent heuristic (see hypothesis_validator.py), NOT a statistical probability.
    """

    service: str
    llm_confidence: float | None = Field(None, description="What the model claimed (unverified).")
    score: float = Field(ge=0, le=1)
    ranking_value: float | None = Field(None, description="0.8 x score + 0.2 x the model's confidence: what the ranking is sorted by.")
    rank_before: int | None = None
    rank_after: int
    supporting: list[str] = Field(default_factory=list, description="Evidence ids for the hypothesis.")
    contradicting: list[str] = Field(default_factory=list, description="Evidence ids or reasons against it.")
    missing_evidence: list[str] = Field(default_factory=list)


class HypothesisReport(BaseModel):
    hypotheses: list[HypothesisAssessment]
    tests: list[ProbeResult] = Field(default_factory=list)
    rounds: int = 1
    ranking_changed: bool = False
    inconclusive: bool = False
    verdict: str = ""
    score_note: str = "Scores are heuristic weights over the collected evidence, not statistical probabilities."
