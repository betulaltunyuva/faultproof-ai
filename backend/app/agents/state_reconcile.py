"""One place that decides what the incident's overall recovery / verification state IS.

Why it exists (real run, Feature 8 follow-up): after a verified recovery the monitor saw a new symptom and the incident was analysed
again. That second round executed nothing, so no end-to-end check ran, and "no check" was written as PARTIALLY_RECOVERED over the
FULLY_RECOVERED the first round had really measured; the top-level verification stayed ``not_started``.

The rule: the overall state follows the *latest real end-to-end verification* and the fault list. "No check was made" is never a
failure and never a success. The function is pure, so it also repairs records written before the fix when they are read.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.schemas.decision import AgentDecision
from app.schemas.incident import IncidentRecord

BAD_STATES = ("PARTIALLY_RECOVERED", "FAILED", "SLO_DEGRADED")


@dataclass
class Reconciled:
    recovery_state: str | None
    verification_status: str
    reasons: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.reasons)


def last_end_to_end(decisions: list[AgentDecision]) -> AgentDecision | None:
    """The newest verification that looked at the whole system (not at one fault's services)."""
    ok = [d for d in decisions if d.agent == "verification" and d.status == "ok" and d.input_summary.get("scope", "end_to_end") == "end_to_end" and "state" in d.output]
    return max(ok, key=lambda d: (d.created_at, d.id)) if ok else None


def reconcile_state(incident: IncidentRecord, decisions: list[AgentDecision]) -> Reconciled:
    """Make the overall recovery state and the incident-level verification status agree with the fault list and the newest end-to-end check."""
    recovery, verification = incident.recovery_state, incident.verification_status
    out = Reconciled(recovery, verification)
    if not incident.faults:  # the single-fault path sets both itself
        return out
    all_recovered = all(f.status == "recovered" for f in incident.faults)
    latest = last_end_to_end(decisions)
    if all_recovered and latest is not None and latest.output.get("verified") is True and latest.output.get("state") == "FULLY_RECOVERED" and recovery != "FULLY_RECOVERED":
        out.recovery_state = "FULLY_RECOVERED"
        out.reasons.append(f"every fault is recovered and the newest end-to-end verification ({latest.created_at}) was FULLY_RECOVERED; the state '{recovery}' came from a round that made no check")
    if out.recovery_state == "FULLY_RECOVERED" and verification != "passed":
        out.verification_status = "passed"
        out.reasons.append(f"verification status '{verification}' -> 'passed' (the overall state is FULLY_RECOVERED)")
    elif out.recovery_state in BAD_STATES and verification in ("not_started", "passed") and latest is not None:
        out.verification_status = "failed"
        out.reasons.append(f"verification status '{verification}' -> 'failed' (the overall state is {out.recovery_state})")
    return out


def apply_reconciliation(incident: IncidentRecord, decisions: list[AgentDecision]) -> IncidentRecord:
    """The incident as it should be shown (old records included). Never writes; says why when it changed something."""
    r = reconcile_state(incident, decisions)
    if not r.changed:
        return incident
    return incident.model_copy(update={"recovery_state": r.recovery_state, "verification_status": r.verification_status, "state_reconciled": "; ".join(r.reasons)})
