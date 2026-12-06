"""Adaptive recovery optimization (Feature 10): learning from VERIFIED outcomes, failure analysis, safe abstention, explainable decisions.

Everything here is deterministic and works from records the platform made itself (agent decisions, strategy sets, the durable action
ledger, verification measurements). No model decides anything in this module and no model text is used as evidence.

What it adds on top of the strategy comparison (``strategy.py``, which stays the ranking mechanism):

* ``RecoveryOutcome``      one verified record per executed (or deliberately not executed) recovery step: what was chosen and what the
                           alternatives were, state before/after, the real verification, SLO change, time, side effects, safety and approval.
* ``learned_signal``       what comparable VERIFIED outcomes say about an action. Bounded, shrunk to neutral, only added to the score.
                           A past success is a hint: it never lifts a hard safety rule, never replaces Safety / approval / the executor.
* ``classify_failure``     why a recovery did not work (wrong diagnosis / ineffective / not applied / interrupted / a second fault / SLO still
                           violated / not enough verification data / UNKNOWN). A failed recovery is not automatically a wrong diagnosis.
* ``evaluate_abstention``  the cases in which the system chooses NOT to act, with recorded reasons (NEEDS_ATTENTION or INCONCLUSIVE).
* ``compare_sets``         what changed between the previous and the new strategy decision, and why.
* ``explain_incident``     the answers a person needs, each pointing at the stored records it comes from.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:  # the selector imports this module; only types are needed back
    from app.agents.strategy import FailedAction, Strategy, StrategySet
    from app.schemas.decision import AgentDecision
    from app.schemas.incident import IncidentRecord
    from app.schemas.system import AdaptiveConfig, SystemConfig

NOTE = "Learned signals and scores compare alternatives; they are not probabilities of success. Model text is never used as evidence."

FAILURE_CATEGORIES = (
    "WRONG_DIAGNOSIS", "INEFFECTIVE_ACTION", "NOT_APPLIED", "INTERRUPTED", "SECOND_FAULT_PERSISTS", "SLO_VIOLATION_PERSISTS", "INSUFFICIENT_VERIFICATION_DATA", "UNKNOWN",
)
# Only these say something about the ACTION under comparable conditions. A second fault, an interrupted run, a missing measurement or a
# failure to apply the action are not evidence against the action itself, so they never lower its learned signal.
COUNTS_AGAINST_ACTION = frozenset({"INEFFECTIVE_ACTION", "SLO_VIOLATION_PERSISTS", "WRONG_DIAGNOSIS"})
DATA_LOSS_FACTORS = ("queued_jobs_lost", "jobs_in_flight")  # work that exists only in memory or is mid-processing (a generic datastore restart is a normal, scored risk)

ActionKey = tuple[str, str | None]


# --- records -----------------------------------------------------------------------------------------------------------------


class FailureAnalysis(BaseModel):
    category: str = "UNKNOWN"
    certainty: str = Field("limited", description="evidence = a recorded fact separates this cause from the others; limited = the best reading of incomplete records.")
    facts: list[str] = Field(default_factory=list, description="The recorded facts the category rests on.")
    next_step: str = "escalate"  # try_alternative | rediagnose | reconcile | observe | escalate
    return_to_diagnosis: bool = Field(False, description="The self-correcting diagnosis (Feature 9) should look at this again.")
    wrong_diagnosis_proven: bool = False


class RecoveryOutcome(BaseModel):
    outcome_id: str
    incident_id: str
    system_id: str
    round: int
    step_id: str = "S1"
    scope: str = "incident"
    fault_ids: list[str] = Field(default_factory=list)
    recorded_at: str = ""
    cause_services: list[str] = Field(default_factory=list, description="Root-cause candidate(s) this decision was made on.")
    root_cause_candidates: list[dict[str, Any]] = Field(default_factory=list)
    actions: list[dict[str, Any]] = Field(default_factory=list, description="The recovery action(s) carried out (or proposed, when none ran).")
    selected_plan_id: str | None = None
    alternatives: list[dict[str, Any]] = Field(default_factory=list)
    state_before: dict[str, Any] = Field(default_factory=dict)
    state_after: dict[str, Any] = Field(default_factory=dict)
    verification: dict[str, Any] = Field(default_factory=dict)
    slo: dict[str, Any] = Field(default_factory=dict)
    recovery_time_s: float | None = Field(None, description="Seconds from the recovery action's record to the verification's record (measured, includes the stabilization wait).")
    side_effects: list[dict[str, str]] = Field(default_factory=list)
    safety: dict[str, Any] = Field(default_factory=dict)
    approval: dict[str, Any] = Field(default_factory=dict)
    result: str = "inconclusive"  # success | failure | inconclusive | not_executed
    trusted: bool = Field(False, description="Only trusted (verified, with data) outcomes feed the decision engine.")
    failure: FailureAnalysis | None = None
    reason: str = ""


class DecisionChange(BaseModel):
    at: str = ""
    round: int = 1
    kind: str = "unchanged"  # selection_changed | unchanged | first_decision | simulation_changed | abstained
    from_plan: str | None = None
    to_plan: str | None = None
    reasons: list[str] = Field(default_factory=list)
    new_evidence: list[str] = Field(default_factory=list)


class AbstentionReason(BaseModel):
    code: str
    detail: str


class Abstention(BaseModel):
    abstain: bool = False
    outcome: str = "needs_attention"  # needs_attention | inconclusive
    reasons: list[AbstentionReason] = Field(default_factory=list)
    note: str = "Not acting is a recorded, valid decision: nothing is executed, nothing is guessed."


class Learned(BaseModel):
    net: float = 0.0  # -1..1, shrunk to 0 by the prior
    used: int = 0
    successes: int = 0
    against: int = 0
    notes: list[str] = Field(default_factory=list)
    ignored: list[str] = Field(default_factory=list)


# --- learning from verified outcomes -------------------------------------------------------------------------------------------


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if (a | b) else 1.0


def outcome_actions(o: RecoveryOutcome) -> list[ActionKey]:
    return [(str(a.get("type")), a.get("target")) for a in o.actions]


def learned_signal(outcomes: list[RecoveryOutcome], steps: list[dict[str, Any]], cause_services: set[str], affected: set[str], min_similarity: float, prior: float) -> Learned:
    """What comparable, TRUSTED outcomes say about the actions of ``steps``. The result is only ever added to the comparison score.

    * Comparable = same system, the outcome shared a root-cause service with this diagnosis and the affected services overlap enough.
    * A success counts for the action; a failure counts against it only when its analysed cause points at the action (``COUNTS_AGAINST_ACTION``).
      Failures from a second fault, an interruption, a missing measurement or a failed application say nothing about the action and are listed as ignored.
    * Shrunk with a prior: net = (successes - against) / (used + prior), so a single past success can never dominate.
    """
    keys = {(s["action"]["type"], s["action"].get("target")) for s in steps}
    out = Learned()
    for o in outcomes:
        if not o.trusted or o.result not in ("success", "failure") or not set(outcome_actions(o)) & keys:
            continue
        shared = set(o.cause_services) & cause_services
        similarity = _jaccard(set(o.state_before.get("affected_services", [])), affected)
        where = f"{o.outcome_id} ({', '.join(f'{t} {g}' for t, g in outcome_actions(o))})"
        if not shared:
            out.ignored.append(f"{where}: another root cause ({', '.join(o.cause_services) or '?'}), not comparable")
            continue
        if similarity < min_similarity:
            out.ignored.append(f"{where}: the failing part of the system differed too much (similarity {similarity:.2f})")
            continue
        if o.result == "success":
            out.used += 1
            out.successes += 1
            out.notes.append(f"{where}: verified success" + (f" (SLO {o.slo.get('status')})" if o.slo.get("status") else "") + f", similarity {similarity:.2f}")
        else:
            category = o.failure.category if o.failure else "UNKNOWN"
            if category in COUNTS_AGAINST_ACTION:
                out.used += 1
                out.against += 1
                out.notes.append(f"{where}: verified failure ({category}), similarity {similarity:.2f}")
            else:
                out.ignored.append(f"{where}: failed for a reason that is not about the action ({category}): not held against it")
    out.net = max(-1.0, min(1.0, (out.successes - out.against) / (out.used + prior))) if out.used else 0.0
    if out.used:
        out.notes.append("a hint only, never a safety approval: the Safety Agent, human approval and the executor still decide")
    return out


# --- failure analysis ---------------------------------------------------------------------------------------------------------


def _failing_services(verification: dict[str, Any] | None) -> list[str]:
    checks = (verification or {}).get("checks") or []
    if not checks:
        return []
    last = checks[-1]
    services = last.get("services") or {}
    failing = [s for s, state in services.items() if state in ("unhealthy", "unreachable")]
    if not failing:  # fault-level checks list problems as text "service: ..."
        failing = sorted({str(p).split(":")[0] for p in last.get("problems", []) if ":" in str(p)})
    return failing


def classify_failure(
    *, recovery: dict[str, Any] | None, verification: dict[str, Any] | None, target_services: list[str], other_fault_services: list[str] | None = None,
    action_status: str | None = None, later_success_targets: list[str] | None = None, target_healthy_before: bool | None = None,
) -> FailureAnalysis:
    """Why did this recovery not verify? Conservative: a category needs a recorded fact, otherwise the answer is UNKNOWN / INSUFFICIENT_VERIFICATION_DATA.

    ``recovery`` is the recovery decision's output (status / error / reconciliation_required), ``verification`` the verification decision's output.
    A failed recovery is NOT assumed to be a wrong diagnosis: that needs positive evidence (a later verified recovery on another target, or a target that
    was healthy before the action while the symptoms stayed).
    """
    other = set(other_fault_services or [])
    targets = set(target_services)
    if recovery is None:
        return FailureAnalysis(category="UNKNOWN", facts=["no recovery record exists for this step"], next_step="escalate")
    if recovery.get("reconciliation_required") or action_status in ("executing", "unknown"):
        return FailureAnalysis(category="INTERRUPTED", certainty="evidence", facts=[f"the action's outcome is unknown (ledger status: {action_status or 'unknown'}); it is neither repeated nor assumed"],
                               next_step="reconcile")
    if recovery.get("error") or recovery.get("status") not in (None, "executed"):
        why = str(recovery.get("error") or recovery.get("detail") or recovery.get("status"))[:200]
        return FailureAnalysis(category="NOT_APPLIED", certainty="evidence", facts=[f"the action did not run: {why}"], next_step="try_alternative")
    v = verification or {}
    state = str(v.get("state") or "")
    if not v or state.upper() == "INCONCLUSIVE" or not v.get("checks") and not v.get("slo"):
        return FailureAnalysis(category="INSUFFICIENT_VERIFICATION_DATA", certainty="evidence", facts=[str(v.get("summary") or "the verification had too little data to say")[:200]], next_step="observe")
    if state.upper() == "SLO_DEGRADED":
        problems = list((v.get("slo") or {}).get("problems", []))[:3]
        return FailureAnalysis(category="SLO_VIOLATION_PERSISTS", certainty="evidence", facts=["the system answers but still misses its objectives"] + problems, next_step="try_alternative")
    failing = _failing_services(v)
    if later_success_targets and not targets & set(later_success_targets):
        return FailureAnalysis(category="WRONG_DIAGNOSIS", certainty="evidence", wrong_diagnosis_proven=True, return_to_diagnosis=True, next_step="rediagnose",
                               facts=[f"a later recovery on {', '.join(sorted(set(later_success_targets)))} was verified; this action targeted {', '.join(sorted(targets))}"])
    if failing and other and not set(failing) & targets and set(failing) <= other:
        return FailureAnalysis(category="SECOND_FAULT_PERSISTS", certainty="evidence", next_step="try_alternative",
                               facts=[f"still failing after the action: {', '.join(failing)}; those belong to another recorded fault, the target is healthy"])
    if target_healthy_before is True and failing:
        return FailureAnalysis(category="WRONG_DIAGNOSIS", certainty="evidence", wrong_diagnosis_proven=True, return_to_diagnosis=True, next_step="rediagnose",
                               facts=[f"the target was healthy before the action, yet {', '.join(failing)} kept failing"])
    if failing and targets & set(failing):
        return FailureAnalysis(category="INEFFECTIVE_ACTION", certainty="evidence", return_to_diagnosis=True, next_step="rediagnose",
                               facts=[f"the action ran, but {', '.join(sorted(targets & set(failing)))} still fails afterwards (the diagnosis may still be right; the action did not repair it)"])
    if failing:
        return FailureAnalysis(category="UNKNOWN", return_to_diagnosis=True, next_step="rediagnose",
                               facts=[f"{', '.join(failing)} still fail(s) but not the target, and no independent fault is recorded for them: cause not attributable"])
    return FailureAnalysis(category="UNKNOWN", return_to_diagnosis=True, next_step="rediagnose", facts=[str(v.get("summary") or "verification failed without a recorded reason")[:200]])


# --- decision basis and change tracking ---------------------------------------------------------------------------------------


def basis_of(incident: IncidentRecord) -> str:
    """Fingerprint of what a decision rested on: the root-cause candidates and the evidence they cite, the faults and whether the diagnosis was inconclusive.
    A plan made on one basis is not valid on another: it is checked again before anything is executed."""
    parts = {
        "candidates": sorted((c.service, sorted(c.evidence_ids)) for c in incident.root_cause_candidates),
        "faults": sorted((f.fault_id, f.root_cause) for f in incident.faults),
        "inconclusive": bool(incident.diagnosis_inconclusive),
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:16]


def _selected(sset: StrategySet | None) -> Strategy | None:
    return next((s for s in sset.strategies if s.plan_id == sset.selected_plan_id), None) if sset is not None else None


def compare_sets(prev: StrategySet | None, new: StrategySet, now: str) -> DecisionChange:
    """Record the difference between the previous and the new decision, with the reasons the stored records give."""
    if prev is None:
        sel = _selected(new)
        return DecisionChange(at=now, round=new.round, kind="first_decision", to_plan=sel.label if sel else None, reasons=["first decision for this incident"])
    before, after = _selected(prev), _selected(new)
    reasons: list[str] = []
    if prev.cause != new.cause:
        reasons.append(f"the diagnosis changed: {prev.cause or '?'} -> {new.cause or '?'}")
    if prev.cause == new.cause and prev.ranking != new.ranking:
        reasons.append(f"the diagnosis ranking changed: {' > '.join(prev.ranking) or '?'} -> {' > '.join(new.ranking) or '?'}")
    old_evidence = {e for s in prev.strategies for e in s.evidence_ids}
    new_evidence = sorted({e for s in new.strategies for e in s.evidence_ids} - old_evidence)
    if new_evidence:
        reasons.append(f"new evidence cited since the previous decision: {', '.join(new_evidence[:6])}")
    for s in new.strategies:
        if s.elimination_kind == "adaptive":
            reasons.append(f"{s.label} is not repeated: " + "; ".join(s.elimination_reasons)[:200])
        if s.learned_used:
            reasons.append(f"{s.label}: {s.learned_used} comparable verified outcome(s) were taken into account")
    if before is not None and after is not None and before.label != after.label and not reasons:
        reasons.append("the ranking changed (scores of the alternatives differ now; see their score parts)")
    if after is None:
        return DecisionChange(at=now, round=new.round, kind="abstained", from_plan=before.label if before else None, reasons=reasons or ["no strategy is left to run automatically"], new_evidence=new_evidence)
    if before is None or before.label != after.label:
        return DecisionChange(at=now, round=new.round, kind="selection_changed", from_plan=before.label if before else None, to_plan=after.label, reasons=reasons or ["the previous decision selected nothing"], new_evidence=new_evidence)
    return DecisionChange(at=now, round=new.round, kind="unchanged", from_plan=before.label, to_plan=after.label, reasons=reasons or ["the same plan is still the best one"], new_evidence=new_evidence)


# --- safe abstention ------------------------------------------------------------------------------------------------------------


def evaluate_abstention(
    cfg: AdaptiveConfig, incident: IncidentRecord, sset: StrategySet, failed: list[FailedAction], *, unresolved_actions: int = 0, approvals_available: bool = True,
) -> Abstention:
    """Should the system choose not to act? Every reason is recorded. Returns ``abstain=False`` (with no reasons) when automatic recovery may continue."""
    reasons: list[AbstentionReason] = []
    inconclusive_only = True
    best = _selected(sset)

    def add(code: str, detail: str, inconclusive: bool = False) -> None:
        nonlocal inconclusive_only
        reasons.append(AbstentionReason(code=code, detail=detail))
        inconclusive_only = inconclusive_only and inconclusive

    if sset.decision == "needs_attention":
        add("NO_SAFE_PLAN", "no strategy is left that is allowed, not already failed, and not failed in simulation: " + (sset.rationale[:240] or "nothing to run"))
    if unresolved_actions:
        add("STATE_UNCERTAIN", f"{unresolved_actions} recovery action(s) have no recorded outcome: the current state of the system is not known", True)
    if best is not None:
        keys = {(s["action"]["type"], s["action"].get("target")) for s in best.steps}
        repeats = max((sum(1 for f in failed if (f.type, f.target) == k) for k in keys), default=0)
        if repeats >= cfg.repeat_limit:
            add("REPEATED_FAILURES", f"'{best.label}' already failed {repeats} time(s) in this incident")
        if cfg.abstain_without_evidence and not best.evidence_ids:
            add("INSUFFICIENT_EVIDENCE", f"no evidence is cited for the target(s) of '{best.label}'", True)
        if incident.diagnosis_inconclusive and incident.rca_state and (incident.rca_state.get("verdict") or {}).get("state") == "inconclusive" and not best.learned_used and best.simulated != "RECOVERED":
            add("DIAGNOSIS_NOT_SUPPORTED", "the diagnosis is inconclusive, nothing independent (a successful simulation or comparable verified outcomes) supports this plan", True)
        if any(f.startswith(DATA_LOSS_FACTORS) for f in best.risk_factors) and best.risk_level == "high" and not approvals_available:
            add("DATA_LOSS_RISK", f"'{best.label}' risks losing queued or in-flight work and no human approval is available")
    alive = [s for s in sset.strategies if not s.eliminated]
    if alive and all(s.learned_used >= cfg.min_outcomes_to_abstain and s.learned_net < 0 for s in alive):
        add("REPEATED_FAILURES", f"every remaining alternative failed before under comparable conditions ({', '.join(s.label for s in alive)})")
    if sset.sim_mismatches >= cfg.max_simulation_mismatches:
        add("SIMULATION_MISMATCH", f"{sset.sim_mismatches} plan(s) that recovered the sandbox did not recover the real system: the simulation is not trusted for this incident", True)
    if not reasons:
        return Abstention()
    return Abstention(abstain=True, outcome="inconclusive" if inconclusive_only else "needs_attention", reasons=reasons)


# --- outcome records ---------------------------------------------------------------------------------------------------------


def _seconds(a: str, b: str) -> float | None:
    try:
        return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds(), 2)
    except (TypeError, ValueError):
        return None


def _slo_view(system: SystemConfig, evidence_before: list[dict[str, Any]], verification: dict[str, Any] | None) -> dict[str, Any]:
    """Before/after SLO comparison. Never invents a result: no data -> insufficient_data, no SLO defined -> not_defined."""
    if system.slo is None or not system.slo.enabled:
        return {"status": "not_defined", "note": "this system defines no SLOs"}
    after = (verification or {}).get("slo")
    before = [e.get("summary", "") for e in evidence_before if str(e.get("id", "")).endswith(":slo")]
    if not after:
        return {"status": "insufficient_data", "before": before, "note": "the verification produced no SLO measurement: no SLO conclusion is drawn"}
    state = str(after.get("state", ""))
    status = {"FULLY_RECOVERED": "met", "SLO_DEGRADED": "violated", "PARTIALLY_RECOVERED": "partially_met", "INCONCLUSIVE": "insufficient_data", "FAILED": "violated"}.get(state, "insufficient_data")
    keys = ("error_rate", "availability", "p95_s", "requests", "failures", "stabilization")
    return {"status": status, "before": before, "after": {k: after.get(k) for k in keys if k in after}, "targets": after.get("targets", {}), "state": state, "problems": list(after.get("problems", []))[:4]}


def build_outcomes(system: SystemConfig, incident: IncidentRecord, decisions: list[AgentDecision], sets: list[StrategySet], unresolved: dict[str, str], now: str) -> list[RecoveryOutcome]:
    """One outcome per executed recovery step (and per round that deliberately executed nothing), from the platform's own records.

    ``unresolved`` maps "type:target" to the durable ledger status for actions whose result nobody recorded.
    """
    rounds = sorted({d.round for d in decisions if d.agent in ("planning", "safety", "recovery", "approval", "verification")})
    out: list[RecoveryOutcome] = []
    to_service = {s.container: s.id for s in system.services if s.container}
    multi_faults = {f.fault_id: f for f in incident.faults}
    for r in rounds:
        cur = [d for d in decisions if d.round == r]
        sset = next((s for s in sorted(sets, key=lambda x: x.updated_at) if s.round == r and s.scope == ("plan" if any(d.agent == "planning" and d.output.get("multi_fault") for d in cur) else "incident")), None)
        if sset is None:
            sset = next((s for s in sets if s.round == r), None)
        sel = _selected(sset)
        diag = next((d for d in reversed(cur) if d.agent == "diagnosis" and d.status == "ok"), None)
        evidence_before = list((diag.input_summary.get("evidence") if diag else None) or [])
        affected_before = list((diag.input_summary.get("affected_services") if diag else None) or incident.affected_services)
        cause = list(sset.cause.split(",")) if sset and sset.cause else []
        candidates = [{"service": c["service"], "evidence_ids": list(c.get("evidence_ids", []))[:6]} for c in ((diag.output.get("candidates") if diag else None) or [])][:4]
        safety = next((d for d in reversed(cur) if d.agent == "safety" and "gate" not in d.input_summary), None)
        approval = next((d for d in reversed(cur) if d.agent == "approval"), None)
        recoveries = [d for d in cur if d.agent == "recovery"]
        alternatives = [{"plan_id": s.plan_id, "label": s.label, "status": s.status, "score": s.score.total if s.score else None, "risk": s.risk_level, "simulated": s.simulated,
                         "eliminated_because": s.elimination_reasons[:2]} for s in (sset.strategies if sset else [])]
        common: dict[str, Any] = dict(
            incident_id=incident.incident_id, system_id=incident.system_id, round=r, recorded_at=now, cause_services=cause, root_cause_candidates=candidates, selected_plan_id=sel.plan_id if sel else None,
            alternatives=alternatives, state_before={"affected_services": affected_before, "slo_breaches": [e.get("summary", "") for e in evidence_before if str(e.get("id", "")).endswith(":slo")][:4]},
            safety={"decision": safety.output.get("decision"), "reasons": list(safety.output.get("reasons", []))[:4]} if safety else {},
            approval={"decision": approval.output.get("decision"), "decided_by": approval.output.get("decided_by")} if approval else {},
            scope=sset.scope if sset else "incident",
        )
        if not recoveries:
            reason = "no action was executed"
            if sset is not None and sset.abstention and sset.abstention.get("abstain"):
                reason = "the system chose not to act: " + "; ".join(x["code"] for x in sset.abstention["reasons"])
            elif approval is not None and approval.output.get("decision") in ("rejected", "denied", "expired", "cancelled"):
                reason = f"human approval was not granted ({approval.output.get('decision')})"
            elif safety is not None and safety.output.get("decision") == "rejected":
                reason = "the Safety Agent refused the proposed action"
            if sset is None and safety is None and approval is None:
                continue
            out.append(RecoveryOutcome(outcome_id=f"OUT-{incident.incident_id[4:]}-R{r}-none", result="not_executed", trusted=False, reason=reason,
                                       actions=[a for a in ([sel.steps[0]["action"]] if sel and sel.steps else [])], **common))
            continue
        for rec in recoveries:
            step_id = str(rec.input_summary.get("step_id") or "S1")
            action = rec.input_summary.get("action") or {}
            key = f"{action.get('type')}:{action.get('target')}"
            has_step = "step_id" in rec.input_summary  # several faults: each step has its own verification; a single fault has one
            ver = next((d for d in cur if d.agent == "verification" and d.created_at >= rec.created_at
                        and ((d.input_summary.get("step_id") == step_id) if has_step else d.input_summary.get("scope") != "fault")), None)
            vout = ver.output if ver else None
            faults = list(rec.input_summary.get("fault_ids") or [])
            target_services = [to_service.get(str(action.get("target")), str(action.get("target")))]
            other_fault_services = sorted({s for f in multi_faults.values() if f.fault_id not in faults for s in f.affected_services})
            executed = rec.status == "ok" and (rec.output.get("status") in (None, "executed"))
            verified = bool(vout and vout.get("verified")) if executed else None
            verification = ({"verified": verified, "state": vout.get("state"), "summary": str(vout.get("summary", ""))[:240], "checks": len(vout.get("checks") or [])} if vout else {})
            slo = _slo_view(system, evidence_before, vout) if executed else {}
            failure = None
            if executed and verified:
                result, trusted = "success", True
                if slo.get("status") in ("violated",):  # defensive: verification and SLO must agree
                    result, failure = "failure", classify_failure(recovery=rec.output, verification={**(vout or {}), "state": "SLO_DEGRADED"}, target_services=target_services)
                reason = "verified healthy" + (f" and SLO {slo['status'].replace('_', ' ')}" if slo.get("status") not in (None, "not_defined") else "")
            elif executed and vout is None:
                result, trusted, reason = "inconclusive", False, "the action ran but no verification record exists"
                failure = classify_failure(recovery=rec.output, verification=None, target_services=target_services)
            else:
                failure = classify_failure(
                    recovery={**rec.output, **({"error": rec.output.get("error")} if rec.status != "ok" else {})}, verification=vout, target_services=target_services, other_fault_services=other_fault_services,
                    action_status=unresolved.get(key),
                )
                result = "inconclusive" if failure.category in ("INSUFFICIENT_VERIFICATION_DATA", "INTERRUPTED") else "failure"
                trusted = result == "failure"  # a recorded, analysed failure; whether it counts against the action is decided by its category
                reason = f"{failure.category}: " + "; ".join(failure.facts)[:200]
            before_ts, after_ts = rec.created_at, ver.created_at if ver else ""
            side: list[dict[str, str]] = []
            if sel is not None:
                if sel.expected_impact:
                    side.append({"kind": "expected", "detail": sel.expected_impact[:200]})
                for x in ((sel.simulation or {}).get("side_effects") or [])[:3]:
                    side.append({"kind": "simulated", "detail": str(x)[:160]})
            if vout and executed:
                new_bad = [s for s in _failing_services(vout) if s not in affected_before and s not in target_services]
                if new_bad:
                    side.append({"kind": "observed", "detail": f"a service that was not failing before is unhealthy after the action: {', '.join(new_bad)}"})
            out.append(RecoveryOutcome(
                outcome_id=f"OUT-{incident.incident_id[4:]}-R{r}-{step_id}", step_id=step_id, fault_ids=faults, actions=[action] if action else [], verification=verification, slo=slo,
                state_after={"verification_state": (vout or {}).get("state"), "unhealthy_after": _failing_services(vout), "summary": verification.get("summary", "")},
                recovery_time_s=_seconds(before_ts, after_ts) if after_ts else None, side_effects=side, result=result, trusted=bool(trusted), failure=failure, reason=reason, **common,
            ))
    # Second pass: a failed round followed by a verified recovery on ANOTHER target is positive evidence that the first target was the wrong one.
    wins = {r: {t for o in out if o.round == r and o.result == "success" for t in (a.get("target") for a in o.actions)} for r in rounds}
    for o in out:
        if o.result != "failure" or o.failure is None or o.failure.category in ("WRONG_DIAGNOSIS", "NOT_APPLIED"):
            continue
        later = {t for r, ts in wins.items() if r > o.round for t in ts if t}
        mine = {a.get("target") for a in o.actions}
        if later and not (later & mine) and not o.fault_ids:  # with several independent faults, another fault's success proves nothing about this one
            o.failure = classify_failure(recovery={"status": "executed"}, verification={"state": "FAILED", "checks": [{}]}, target_services=[to_service.get(str(t), str(t)) for t in mine],
                                         later_success_targets=[to_service.get(str(t), str(t)) for t in later])
            o.reason = f"{o.failure.category}: " + "; ".join(o.failure.facts)[:200]
    return out


# --- explanation ----------------------------------------------------------------------------------------------------------------


def explain_incident(incident: IncidentRecord, sets: list[StrategySet], outcomes: list[RecoveryOutcome], decisions: list[AgentDecision]) -> dict[str, Any]:
    """One explainable record per decision round. Every sentence is built from a stored record; planner (model) text is labelled unverified."""
    rounds: list[dict[str, Any]] = []
    ordered = sorted(sets, key=lambda s: (s.round, s.scope))
    for n, sset in enumerate(ordered):
        sel = _selected(sset)
        outs = [o for o in outcomes if o.round == sset.round and o.scope == sset.scope]
        cur = [d for d in decisions if d.round == sset.round]
        safety = next((d for d in reversed(cur) if d.agent == "safety" and "gate" not in d.input_summary), None)
        approval = next((d for d in reversed(cur) if d.agent == "approval"), None)
        nxt = next((s for s in ordered[n + 1:] if s.round > sset.round), None)
        sim = {"status": sel.simulated, "summary": (sel.simulation or {}).get("summary"), "recovery_time_s": (sel.simulation or {}).get("recovery_time_s"),
               "side_effects": (sel.simulation or {}).get("side_effects", []), "source": "simulation in a throw-away copy; separate from the real outcome"} if sel else None
        rounds.append({
            "round": sset.round, "scope": sset.scope, "set_id": sset.set_id, "basis": sset.basis, "cause": sset.cause,
            "decision": sset.decision, "selected": {"plan_id": sel.plan_id, "label": sel.label, "score": sel.score.total if sel.score else None, "score_parts": sel.score.parts if sel.score else {}, "risk": sel.risk_level,
                                                     "rationale": sset.rationale} if sel else None,
            "alternatives": [{"plan_id": s.plan_id, "label": s.label, "status": s.status, "rank": s.rank, "score": s.score.total if s.score else None, "risk": s.risk_level, "simulated": s.simulated,
                              "eliminated_because": s.elimination_reasons, "elimination_kind": s.elimination_kind, "learned": {"net": s.learned_net, "used": s.learned_used, "notes": s.learned_notes},
                              "memory_history": s.history} for s in sset.strategies],
            "changes": sset.changes[-4:], "abstention": sset.abstention,
            "simulation": sim,
            "safety": {"decision": safety.output.get("decision"), "reasons": safety.output.get("reasons", [])} if safety else None,
            "approval": {"decision": approval.output.get("decision"), "decided_by": approval.output.get("decided_by")} if approval else None,
            "outcomes": [o.model_dump() for o in outs],
            "next_decision": ({"round": nxt.round, "selected": (_selected(nxt).label if _selected(nxt) else None), "decision": nxt.decision, "changes": nxt.changes[-1:]} if nxt else None),
        })
    states = {f.fault_id: f.status for f in incident.faults}
    executed = [o for o in outcomes if o.result != "not_executed"]
    # FULLY_RECOVERED only when the last verified word on every step is a success AND (with several faults) every fault is recovered
    last_per_step: dict[str, RecoveryOutcome] = {}
    for o in executed:
        last_per_step["|".join(o.fault_ids) or o.step_id] = o
    all_ok = bool(executed) and all(o.result == "success" for o in last_per_step.values()) and (not states or all(v == "recovered" for v in states.values()))
    return {
        "incident_id": incident.incident_id, "rounds": rounds, "faults": states, "overall": "FULLY_RECOVERED" if all_ok else None,
        "disclaimers": [NOTE, "Planner rationale text comes from the model and is not verified technical evidence; decisions rest on the stored records shown here."],
    }
