"""Recovery feedback: what the Verification Agent measured after an action, as input for the NEXT diagnosis.

Two opposite mistakes are avoided on purpose:

* "The action did not help, so the diagnosis was wrong." Not proven: the action may have been too weak or too early, it may not have been
  applied at all, or a second fault is hiding behind the repaired one. The hypothesis is *questioned* (a small, capped penalty), never refuted.
* "The system recovered, so the diagnosis was right." Not proven either: it may have recovered on its own, or another change did it.
  A success is a *consistent* observation (a tiny, capped weight) and is labelled as such.

An action that was never carried out says nothing about the hypothesis.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from app.schemas.analysis import Evidence
from app.schemas.decision import AgentDecision
from app.schemas.system import SystemConfig

BAD_HEALTH = ("unhealthy", "unreachable", "degraded", "down")
Outcome = Literal["fixed", "not_fixed", "not_applied", "unknown"]


@dataclass
class RecoveryFeedback:
    round: int
    action_type: str
    target: str | None
    service: str | None  # the service the action touched (container -> service)
    applied: bool
    outcome: Outcome
    verification_state: str | None
    still_failing: list[str] = field(default_factory=list)
    cleared: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)

    @property
    def evidence_id(self) -> str:
        return f"feedback:{self.service or 'unknown'}:r{self.round}:{self.outcome}"

    def as_dict(self) -> dict[str, object]:
        return {**self.__dict__, "evidence_id": self.evidence_id}


def _service_of(system: SystemConfig, target: str | None) -> str | None:
    return next((s.id for s in system.services if target and s.container == target), None)


def extract_feedback(system: SystemConfig, decisions: list[AgentDecision]) -> list[RecoveryFeedback]:
    """One entry per executed or attempted action, joined with the newest end-to-end verification of the same round."""
    out: list[RecoveryFeedback] = []
    e2e: dict[int, AgentDecision] = {}
    for d in decisions:
        if d.agent == "verification" and d.status == "ok" and d.input_summary.get("scope", "end_to_end") == "end_to_end" and "state" in d.output:
            e2e[d.round] = d  # the last one of the round wins
    for d in decisions:
        if d.agent != "recovery":
            continue
        action = d.input_summary.get("action") or {}
        if not isinstance(action, dict) or action.get("type") in (None, "no_action"):
            continue
        target = action.get("target")
        applied = d.status == "ok" and d.output.get("status") == "executed"
        service = _service_of(system, target if isinstance(target, str) else None)
        verification = e2e.get(d.round)
        if not applied:
            out.append(RecoveryFeedback(d.round, str(action.get("type")), target, service, False, "not_applied", None, caveats=["the action was not carried out: it says nothing about the diagnosis"]))
            continue
        if verification is None:
            out.append(RecoveryFeedback(d.round, str(action.get("type")), target, service, True, "unknown", None, caveats=["no end-to-end verification followed"]))
            continue
        checks = verification.output.get("checks") or []
        last = checks[-1] if checks and isinstance(checks[-1], dict) else {}
        services = last.get("services") if isinstance(last.get("services"), dict) else {}
        failing = sorted(s for s, v in services.items() if v in BAD_HEALTH)
        cleared = sorted(s for s, v in services.items() if v == "healthy")
        fixed = bool(verification.output.get("verified"))
        caveats = ["a recovery does not prove this was the cause: the system may have recovered on its own, or another change may have done it"] if fixed else [
            "an action that did not help does not prove the diagnosis wrong: it may have been insufficient or too early, or another fault may be hiding behind this one"]
        out.append(RecoveryFeedback(d.round, str(action.get("type")), target, service, True, "fixed" if fixed else "not_fixed", str(verification.output.get("state")), failing, cleared, caveats))
    return out


def feedback_evidence(feedback: list[RecoveryFeedback], incident_id: str) -> list[Evidence]:
    out: list[Evidence] = []
    for f in feedback:
        if f.service is None or f.outcome == "unknown":
            continue
        verb = {"fixed": "verification passed", "not_fixed": f"verification did not pass ({f.verification_state})", "not_applied": "the action was not carried out"}[f.outcome]
        extra = f"; still failing: {f.still_failing}" if f.still_failing else ""
        out.append(Evidence(
            id=f.evidence_id, kind="feedback", service=f.service, summary=f"round {f.round}: {f.action_type} {f.target} - {verb}{extra}"[:240], refers_to=[f.service],
            trust="measured", origin="verification", incident_id=incident_id,
        ))
    return out
