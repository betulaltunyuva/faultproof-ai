"""The reasoning record of one diagnosis: roles, time, evidence quality, the first and the corrected diagnosis, recovery feedback, the verdict.

It is stored with the incident (``rca_state``) so the dashboard and later rounds can read it, and it keeps the history of earlier rounds:
the first diagnosis, a corrected one, and why it changed are separate entries, never overwritten.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from app.rca.causal import CausalAnalysis
from app.rca.feedback import RecoveryFeedback
from app.rca.quality import assess_quality
from app.rca.temporal import TemporalFindings
from app.schemas.analysis import DiagnosisResult, Evidence, HypothesisReport

MAX_HISTORY = 12
CAUSE_ROLES = ("root_cause", "independent_failure")


def evidence_fingerprint(evidence: list[Evidence]) -> str:
    """Identifies WHAT was known when the diagnosis was made: the same set of evidence items (ids are stable per item and per metric series)
    means the model would be asked the same question again. Numbers inside a metric's text are not part of it: they jitter between two reads."""
    rows = sorted((e.id, e.trust) for e in evidence)
    return hashlib.sha1(repr(rows).encode("utf-8")).hexdigest()[:16]  # noqa: S324 - an identifier, not a secret


def build_rca(
    *,
    system_cfg: Any,
    incident: Any,
    evidence: list[Evidence],
    result: DiagnosisResult,
    hypothesis: HypothesisReport | None,
    causal: CausalAnalysis,
    temporal: TemporalFindings,
    feedback: list[RecoveryFeedback],
    previous: dict[str, Any] | None,
    round_: int,
    reused: bool,
    direct_ids: set[str],
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    by_id = {e.id: e for e in evidence}
    if hypothesis is not None and hypothesis.hypotheses:
        quality = {h.service: h.quality for h in hypothesis.hypotheses if h.quality}
        initial_top = hypothesis.initial_top or result.candidates[0].service
        final_top = hypothesis.final_top or result.candidates[0].service
        revisions = hypothesis.revisions
        change_reason = hypothesis.change_reason
        supporting = {h.service: h.supporting for h in hypothesis.hypotheses}
        contradicting = {h.service: h.contradicting for h in hypothesis.hypotheses}
        missing = {h.service: h.missing_evidence for h in hypothesis.hypotheses}
    else:  # hypothesis testing is off for this system: the quality of what the model cited, assessed the same way
        ref = None
        quality = {c.service: assess_quality(c.service, c.evidence_ids, [], [], by_id, direct_ids, ref).as_dict() for c in result.candidates}
        initial_top = final_top = result.candidates[0].service
        revisions, change_reason = [], None
        supporting = {c.service: c.evidence_ids for c in result.candidates}
        contradicting, missing = {}, {}
    top = final_top
    top_quality = quality.get(top) or {}
    role = causal.role_of(top)
    reasons: list[str] = []
    state = "conclusive"
    if hypothesis is not None and hypothesis.inconclusive:
        state = "inconclusive"
        reasons.append(hypothesis.quality_gate or "the evidence does not separate the hypotheses well enough")
    if top_quality.get("verdict") == "insufficient":
        state = "inconclusive"
        reasons.append("the evidence behind the leading hypothesis is insufficient")
    elif top_quality.get("verdict") == "weak" and state == "conclusive":
        state = "weak"
        reasons.append("the leading hypothesis rests on weak evidence (few independent sources)")
    if role is not None and role.role not in CAUSE_ROLES:
        if state == "conclusive":
            state = "inconclusive"
        reasons.append(f"the causal analysis classifies '{top}' as {role.role.replace('_', ' ')}, not as a cause")
    if not reasons:
        reasons.append(f"'{top}': evidence quality {top_quality.get('score')} ({top_quality.get('verdict')}), {top_quality.get('independent_sources')} independent source(s)")
    all_missing = list(dict.fromkeys(m for ms in missing.values() for m in ms))[:10]

    history = list((previous or {}).get("history", []))
    last = history[-1] if history else None
    entry = {
        "round": round_, "at": now, "initial_top": initial_top, "final_top": final_top, "changed": initial_top != final_top, "reason": change_reason,
        "state": state, "evidence_fingerprint": evidence_fingerprint(evidence), "reused_previous_result": reused,
    }
    if last is not None and last.get("final_top") != final_top:
        entry["changed_from_previous_round"] = {"from": last.get("final_top"), "to": final_top}
        questioned = [f for f in feedback if f.service == last.get("final_top") and f.outcome == "not_fixed"]
        entry["previous_round_change_reason"] = (
            f"the action on '{last.get('final_top')}' was verified as not fixing the system and the evidence now favours '{final_top}' (the earlier hypothesis is questioned, not proven wrong)"
            if questioned else f"new evidence since round {last.get('round')} favours '{final_top}'"
        )
    history.append(entry)
    return {
        "version": 1, "analyzed_at": now, "round": round_,
        "causal": causal.as_dict(), "temporal": temporal.as_dict(), "quality": quality,
        "supporting": supporting, "contradicting": contradicting,
        "diagnosis": {"initial": {"top": initial_top, "ranking": [c.service for c in result.candidates]}, "final": {"top": final_top}, "changed": initial_top != final_top, "reason": change_reason, "revisions": revisions},
        "verdict": {"state": state, "top": top, "reasons": reasons, "model_confidence_used_as_probability": False},
        "missing_evidence": all_missing,
        "feedback": [f.as_dict() for f in feedback],
        "history": history[-MAX_HISTORY:],
        "evidence_fingerprint": entry["evidence_fingerprint"], "reused_previous_result": reused,
    }


def merge_rca(previous: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, Any]:
    """What to store. A later analysis that finds nothing failing (e.g. the re-check after a verified recovery) must not erase the reasoning that
    justified the action: the earlier detailed record stays, with the newer history, feedback and a note about the later check."""
    if previous and previous.get("causal", {}).get("roles") and not new.get("causal", {}).get("roles"):
        return {
            **previous,
            "history": new["history"],
            "feedback": new["feedback"] or previous.get("feedback", []),
            "later_check": {"round": new["round"], "at": new["analyzed_at"], "note": "a later analysis found no failing service (the system looked healthy); the diagnosis above is the one the recovery was based on"},
        }
    return new
