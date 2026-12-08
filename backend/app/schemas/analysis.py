"""Structured outputs of the Diagnosis and Planning agents (what the LLM must return)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.incident import ProposedAction, ProposedActionType


class Evidence(BaseModel):
    """One piece of collected evidence: a log record or a metric reading, with a stable id."""

    id: str
    kind: Literal["log", "metric", "probe", "trace", "memory", "feedback", "change", "container"]
    service: str
    summary: str
    refers_to: list[str] = Field(default_factory=list, description="Services this evidence is about.")
    observed_at: str | None = Field(None, description="When the source recorded it (logs): old records must not count as current causes.")
    trust: Literal["untrusted", "measured", "prior_unverified"] = Field(
        "untrusted", description="untrusted: text written by a service (logs, trace names); measured: a number or a probe the platform took itself; prior_unverified: remembered from another incident."
    )
    origin: str | None = Field(None, description="Where it was read from, e.g. 'log:order' or 'prometheus'.")
    incident_id: str | None = Field(None, description="The incident this evidence was collected for. Evidence of another incident is never used.")
    signals: list[str] = Field(default_factory=list, description="Injection-like features found in the original text (it is flagged, never obeyed).")
    value: float | None = Field(None, description="For metrics: the measured number (error_rate as a fraction, p95 in seconds).")


class DiagnosisCandidate(BaseModel):
    service: str
    reason: str = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


class DiagnosisResult(BaseModel):
    """Ranked root-cause candidates (most likely first) plus what the model is unsure about."""

    candidates: list[DiagnosisCandidate] = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)


class PlanStep(BaseModel):
    """One recovery action of a multi-fault plan."""

    step_id: str
    fault_ids: list[str]
    action: ProposedAction
    rationale: str
    expected_impact: str = ""
    depends_on: list[str] = Field(default_factory=list, description="step ids that must have succeeded first")
    also_affects: list[str] = Field(default_factory=list, description="Other faults whose services this action touches")
    alternatives: list[dict] = Field(default_factory=list)


class MultiPlan(BaseModel):
    steps: list[PlanStep] = Field(default_factory=list)
    unplanned: dict[str, str] = Field(default_factory=dict, description="fault id -> why no automatic action was planned")
    notes: list[str] = Field(default_factory=list)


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
    quality: dict | None = Field(None, description="Measured evidence quality (independent sources, trust, freshness, contradictions); see rca/quality.py. Never derived from the model's confidence.")


class HypothesisReport(BaseModel):
    hypotheses: list[HypothesisAssessment]
    tests: list[ProbeResult] = Field(default_factory=list)
    rounds: int = 1
    ranking_changed: bool = False
    inconclusive: bool = False
    verdict: str = ""
    score_note: str = "Scores are heuristic weights over the collected evidence, not statistical probabilities."
    initial_top: str | None = Field(None, description="The model's first-ranked service, before the evidence was weighed.")
    final_top: str | None = None
    revisions: list[dict] = Field(default_factory=list, description="Each re-ranking step: what was added, what changed and why (bounded by max_hypothesis_rounds).")
    change_reason: str | None = Field(None, description="Why the final leader differs from the first guess (None: it does not).")
    quality_gate: str | None = Field(None, description="Set when the evidence of the leading hypothesis is too poor to call the diagnosis conclusive.")
