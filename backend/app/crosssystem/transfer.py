"""Negative-transfer protection: should a verified experience of ANOTHER system be allowed to shape a decision here?

A high similarity never overrides a check. Every record ends up as
  accepted : may shape the comparison score (a small, capped hint);
  warning  : shown to the person, not counted (a negative-transfer risk, or too little support);
  rejected : not used at all, with the reason recorded.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from app.crosssystem.profile import LEVELS, FailureProfile
from app.crosssystem.similarity import Similarity
from app.crosssystem.store import TransferRecord
from app.schemas.system import CrossSystemConfig


class Verdict(BaseModel):
    record_id: str
    source_incident: str
    source_system: str
    source_result: str
    status: str = "rejected"  # accepted | warning | rejected
    similarity: float | None = None
    known_dimensions: int = 0
    similar: list[str] = Field(default_factory=list)
    different: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list, description="Negative-transfer risks found.")
    counts: str = "none"  # success | against | none


def sharing_problem(target_cfg: CrossSystemConfig, source_id: str, source_cfg: CrossSystemConfig | None) -> str | None:
    """Why this source may NOT be learned from (None = allowed). Closed by default on both sides; the current policy of both systems is read every time."""
    if not target_cfg.enabled or not target_cfg.learn_from_others:
        return "this system does not learn from other systems"
    if source_cfg is None:
        return "the source system is not known (any more)"
    if not source_cfg.enabled or not source_cfg.share_outcomes:
        return "the source system does not share its outcomes"
    if source_cfg.organization != target_cfg.organization:
        return "the source belongs to another organization (tenant boundary)"
    if target_cfg.allowed_sources and source_id not in target_cfg.allowed_sources:
        return "the source is not in this system's allowed sources"
    return None


def _age_days(recorded_at: str, now: datetime) -> float | None:
    try:
        t = datetime.fromisoformat(recorded_at)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now - t).total_seconds() / 86400


def assess(rec: TransferRecord, target: FailureProfile, sim: Similarity, cfg: CrossSystemConfig, *, action_allowed: bool, now: datetime,
           provenance_problem: str | None = None) -> Verdict:
    v = Verdict(record_id=rec.record_id, source_incident=rec.source_incident, source_system=rec.source_system, source_result=rec.result, similarity=sim.score,
                known_dimensions=sim.known, similar=sim.similar, different=sim.different, missing=sim.missing)
    src = rec.profile

    def reject(why: str) -> Verdict:
        v.status, v.counts = "rejected", "none"
        v.reasons.append(why)
        return v

    if provenance_problem:
        return reject(f"provenance: {provenance_problem}")
    if not action_allowed:
        return reject(f"'{rec.action_type}' is not an allowed action for the service concerned in this system (its own policy decides, not the source's)")
    if target.evidence_quality is None:
        return reject("this system has no evidence of its own for the failure: another system's experience cannot stand in for it")
    age = _age_days(rec.recorded_at, now)
    if age is None or age > cfg.max_age_days:
        return reject(f"stale or undated experience ({'unknown age' if age is None else f'{age:.0f} days old, limit {cfg.max_age_days:.0f}'})")
    if sim.known < cfg.min_dimensions:
        return reject(f"only {sim.known} comparable feature(s) known, {cfg.min_dimensions} needed: no match is invented from sparse data")
    if sim.score < cfg.min_similarity:
        return reject(f"similarity {sim.score:.2f} is below the minimum {cfg.min_similarity:.2f}")
    if src.symptoms and target.symptoms and not set(src.symptoms) & set(target.symptoms):
        return reject("the observed symptoms share nothing: the evidence does not support the same situation")
    if rec.result == "failure":
        # a verified failure of the same kind of action in a comparable situation is a caution: it needs no further protection (it only makes the choice more careful)
        if rec.failure_category not in ("INEFFECTIVE_ACTION", "SLO_VIOLATION_PERSISTS", "WRONG_DIAGNOSIS"):
            return reject(f"failed for a reason that is not about the action ({rec.failure_category or 'unknown'}): not held against it")
        v.status, v.counts = "accepted", "against"
        v.reasons.append("a verified failure of this kind of action in a comparable situation elsewhere")
        return v

    # a verified SUCCESS elsewhere: check everything that could make it wrong here
    if target.data_loss_risk and not src.data_loss_risk:
        v.flags.append("data_loss_mismatch: the action risks losing in-flight / in-memory work here, which it did not at the source")
    if target.queue_persistent is not None and src.queue_persistent is not None and target.queue_persistent != src.queue_persistent:
        v.flags.append("persistence_mismatch: the queue keeps its jobs at one system and not at the other")
    if (target.queue_persistent is None) != (src.queue_persistent is None):
        v.flags.append("architecture_mismatch: only one of the two systems has a queue / worker pipeline")
    if target.risk_level in LEVELS and src.risk_level in LEVELS and LEVELS.index(target.risk_level) > LEVELS.index(src.risk_level):
        v.flags.append(f"risk_mismatch: the action is {target.risk_level} risk here, it was {src.risk_level} at the source")
    if target.cause_criticality in LEVELS and src.cause_criticality in LEVELS and LEVELS.index(target.cause_criticality) > LEVELS.index(src.cause_criticality):
        v.flags.append("criticality_mismatch: the service is more critical here than at the source")
    if target.cause_kind != src.cause_kind:
        v.flags.append("role_mismatch: the service has another role here")
    if rec.slo_status in (None, "not_defined") and target.slo_breached:
        v.flags.append("slo_mismatch: the source had no SLO verification of its recovery, this system's objectives are breached")
    if target.inconclusive or target.evidence_quality == "weak":
        v.flags.append("weak_current_evidence: this system's own evidence for the cause is weak")
    if v.flags:
        v.status = "warning"
        v.reasons.append("negative-transfer risk: shown as a warning, not counted")
        return v
    v.status, v.counts = "accepted", "success"
    v.reasons.append("verified success in a comparable situation elsewhere, no negative-transfer risk found")
    return v
