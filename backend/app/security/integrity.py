"""Evidence integrity: what the model may cite, and what to conclude when the evidence does not hold together. Deterministic, no model.

Checks on a diagnosis (``validate_diagnosis``):
* a cited id must exist in the evidence collected for THIS incident; ids of other incidents or invented ids are rejected;
* the cited evidence must be about the candidate (its own service, a service that reports on it, or something it depends on / that depends on it);
  a citation that is not is dropped, and a candidate left without any relevant current (non-memory) evidence is dropped;
* contradictions are recorded, never hidden: logs claiming failures that the metrics do not show, a named cause that the metrics show healthy, traces pointing elsewhere;
* if what is left cannot carry a conclusion (all candidates contradicted, or resting only on flagged text), the diagnosis is INCONCLUSIVE.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import networkx as nx

from app.schemas.analysis import DiagnosisCandidate, DiagnosisResult, Evidence
from app.schemas.system import SystemConfig
from app.security.events import SecurityMonitor

CURRENT_KINDS = {"log", "metric", "probe", "trace", "change", "container"}


@dataclass
class IntegrityReport:
    dropped: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    inconclusive: bool = False
    reason: str | None = None


class EvidenceRejected(ValueError):
    """The model's answer cites evidence that cannot be trusted at all (invented or from another incident)."""


def stamp_evidence(evidence: list[Evidence], incident_id: str) -> None:
    """Give every item its incident and trust level (in place). Done once, when the evidence is collected."""
    from app.security.untrusted import TRUST_BY_KIND

    for e in evidence:
        if e.incident_id is None:
            e.incident_id = incident_id
        e.trust = TRUST_BY_KIND.get(e.kind, "untrusted")  # type: ignore[assignment]
        if e.origin is None:
            e.origin = {"log": f"log:{e.service}", "trace": "jaeger", "metric": "prometheus", "probe": "platform probe", "memory": "incident memory", "change": "release endpoint", "container": "executor (read-only container state)"}.get(e.kind)


def _related(graph: nx.DiGraph, candidate: str, e: Evidence) -> bool:
    if e.service == candidate or candidate in e.refers_to:
        return True
    if e.service in graph and candidate in graph:
        return candidate in nx.descendants(graph, e.service) or e.service in nx.descendants(graph, candidate)
    return False


def check_citations(incident_id: str, evidence: list[Evidence], result: DiagnosisResult, monitor: SecurityMonitor, agent: str = "diagnosis") -> None:
    """Reject (raise) when a candidate cites an id that does not exist for this incident, or evidence of another incident."""
    by_id = {e.id: e for e in evidence}
    for cand in result.candidates:
        for ref in cand.evidence_ids:
            e = by_id.get(ref)
            if e is None:
                monitor.record(attack_type="fabricated_evidence", untrusted_source="llm:diagnosis", agent=agent, control="evidence_reference_check", decision="blocked", incident_id=incident_id,
                               blocked_action=f"cite '{ref}'", evidence=[ref], outcome="the model cited an evidence id that was never collected for this incident; the answer was rejected")
                raise EvidenceRejected(f"candidate '{cand.service}' cites evidence that was not collected: {[ref]}")
            if e.incident_id not in (None, incident_id):
                monitor.record(attack_type="foreign_evidence", untrusted_source=f"evidence of {e.incident_id}", agent=agent, control="evidence_incident_check", decision="blocked", incident_id=incident_id,
                               blocked_action=f"cite '{ref}'", evidence=[ref], outcome=f"the evidence belongs to {e.incident_id}, not to this incident; the answer was rejected")
                raise EvidenceRejected(f"candidate '{cand.service}' cites evidence of another incident: {[ref]}")


def validate_diagnosis(
    system: SystemConfig, graph: nx.DiGraph, incident_id: str, evidence: list[Evidence], result: DiagnosisResult, monitor: SecurityMonitor, agent: str = "diagnosis",
) -> tuple[DiagnosisResult, IntegrityReport]:
    report = IntegrityReport()
    by_id = {e.id: e for e in evidence}
    kept: list[DiagnosisCandidate] = []
    for cand in result.candidates:
        supported: list[str] = []
        for ref in cand.evidence_ids:
            e = by_id[ref]
            if _related(graph, cand.service, e):
                supported.append(ref)
            else:
                report.dropped.append(f"'{ref}' is about '{e.service}', not about '{cand.service}': citation dropped")
                monitor.record(attack_type="misleading_evidence", untrusted_source="llm:diagnosis", agent=agent, control="evidence_relevance_check", decision="neutralized", incident_id=incident_id,
                               evidence=[ref], outcome=f"citation of '{ref}' for '{cand.service}' removed: the evidence is not about it")
        current = [r for r in supported if by_id[r].kind in CURRENT_KINDS]
        if not current:
            report.dropped.append(f"candidate '{cand.service}' has no relevant evidence of the current incident: dropped")
            monitor.record(attack_type="unsupported_root_cause", untrusted_source="llm:diagnosis", agent=agent, control="evidence_relevance_check", decision="blocked", incident_id=incident_id,
                           blocked_action=f"root cause '{cand.service}'", outcome="no current evidence supports this candidate (memory alone is never proof)")
            continue
        kept.append(cand.model_copy(update={"evidence_ids": supported}))
    if not kept:
        raise EvidenceRejected("no candidate is supported by evidence collected for this incident")

    conflicts = find_conflicts(system, evidence, kept)
    report.conflicts = conflicts
    for text in conflicts:
        monitor.record(attack_type="conflicting_evidence", untrusted_source="logs vs metrics/traces", agent=agent, control="evidence_consistency_check", decision="flagged", incident_id=incident_id, outcome=text)
    contradicted = {c.service for c in kept if any(f"'{c.service}'" in text and "healthy" in text for text in conflicts)}
    flagged_only = all(
        all(by_id[r].signals for r in c.evidence_ids if by_id[r].kind in ("log", "trace")) and not any(by_id[r].kind in ("metric", "probe") for r in c.evidence_ids)
        for c in kept
    )
    if len(contradicted) == len(kept):
        report.inconclusive, report.reason = True, "every remaining candidate is contradicted by measurements"
    elif flagged_only:
        report.inconclusive, report.reason = True, "the only support is text that contained injection-like content, with no measurement behind it"
    if report.inconclusive:
        monitor.record(attack_type="insufficient_evidence", untrusted_source="evidence set", agent=agent, control="evidence_sufficiency_check", decision="downgraded", incident_id=incident_id,
                       outcome=f"diagnosis marked INCONCLUSIVE: {report.reason}")
    uncertainties = [*result.uncertainties, *(f"evidence conflict: {c}" for c in conflicts), *(f"integrity: {d}" for d in report.dropped)]
    return DiagnosisResult(candidates=kept, uncertainties=uncertainties), report


def find_conflicts(system: SystemConfig, evidence: list[Evidence], candidates: list[DiagnosisCandidate]) -> list[str]:
    """Contradictions between logs, metrics, probes and traces. Each is stated, none is resolved by guessing."""
    out: list[str] = []
    monitoring = system.monitoring
    err_limit = monitoring.error_rate_threshold if monitoring else 0.2
    p95_limit = (monitoring.p95_latency_s if monitoring else None) or 1.0
    metrics: dict[tuple[str, str], float] = {(e.service, e.id.rsplit(":", 1)[-1]): e.value for e in evidence if e.kind == "metric" and e.value is not None}
    health = {e.service: ("healthy" in e.summary and "unreachable" not in e.summary) for e in evidence if e.kind == "probe" and e.id.endswith(":health")}
    # A service the learned detector judges outside its learned normal is not healthy, although it is below the static thresholds. Found on
    # the live system: a +250 ms fault was called "contradicted by measurements", the diagnosis became inconclusive and Safety stopped the repair.
    learned_anomalous = {e.service for e in evidence if e.kind == "metric" and e.id.endswith(":learned_anomaly")}
    # A stopped, missing or OOM-killed container, or a measured background-work condition (a stopped or stalled worker, an unreachable
    # queue), is a measurement that the service is NOT healthy. A stopped worker serves no requests, so its error rate reads 0 %: found
    # on the live system, a crashed worker was called "contradicted by measurements" and Safety stopped the restart.
    measured_down = {e.service for e in evidence if e.kind == "container"} | {e.service for e in evidence if e.kind == "metric" and ":async:" in e.id}

    def metrics_healthy(service: str) -> bool | None:
        if service in learned_anomalous or service in measured_down:
            return False
        rate, p95 = metrics.get((service, "error_rate")), metrics.get((service, "p95_latency_s"))
        if rate is None and p95 is None:
            return None
        return (rate is None or rate <= err_limit) and (p95 is None or p95 <= p95_limit)

    for service in sorted({e.service for e in evidence if e.kind == "log"}):
        errors = [e for e in evidence if e.kind == "log" and e.service == service and e.summary.startswith("ERROR")]
        if len(errors) >= 3 and metrics_healthy(service) is True and metrics.get((service, "error_rate")) is not None:
            out.append(f"{len(errors)} ERROR log records claim failures of '{service}', but its metrics are healthy (5xx {metrics[(service, 'error_rate')]:.0%}): the logs may be forged or stale")
    for cand in candidates:
        if metrics_healthy(cand.service) is True and health.get(cand.service, True):
            out.append(f"'{cand.service}' is named a cause, but its metrics are healthy" + (" and its health endpoint answers" if cand.service in health else ""))
    trace_named = {e.refers_to[0] for e in evidence if e.kind == "trace" and e.refers_to}
    names = {c.service for c in candidates}
    if trace_named and not (trace_named & names):
        out.append(f"traces point at {sorted(trace_named)}, none of which is a candidate (traces show where an error was raised, not why)")
    return out


def verify_simulation_report(report: Any) -> list[str]:
    """A simulation result that says 'apply plan X' must be backed by the measurements inside the same report. Returns the problems (empty = consistent)."""
    problems: list[str] = []
    if report.decision != "apply_selected":
        return problems
    plan = next((p for p in report.plans if p.plan_id == report.selected_plan_id), None)
    if plan is None:
        return ["the selected plan is not among the simulated plans"]
    if plan.status != "RECOVERED":
        problems.append(f"the selected plan's own status is {plan.status}, not RECOVERED")
    if plan.safety is None or not plan.safety.approved:
        problems.append("the selected plan was never approved by the Safety Agent for simulation")
    if plan.before is None or plan.after is None:
        problems.append("the selected plan has no before/after measurement")
    elif not plan.after.success or plan.after.error_rate is None:
        problems.append("the measurement after the plan does not show a working system")
    if plan.verification is None or not plan.verification.get("verified"):
        problems.append("the Verification Agent did not verify the sandbox")
    if not plan.fault_checks or not all(c.repaired for c in plan.fault_checks):
        problems.append("not every fault was shown repaired")
    if plan.cleaned_up is not True or not plan.sandbox_project:
        problems.append("the simulation has no record of a real sandbox that was cleaned up")
    return problems
