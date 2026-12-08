"""Fault analysis: how many INDEPENDENT root causes does an incident have, and which services fail because of which?

Pure, deterministic and system-agnostic: it reads only the dependency graph in the system definition and the evidence that was
collected (logs, metrics, traces, read-only tests). Nothing here knows service names, and no scenario ground truth is ever
available to it.

Rules (also printed in the README):

1. A service is *anomalous* if Monitoring flagged it or a caller reports it down (``dependency_up = 0``).
2. A *root cause* is an anomalous service with no anomalous dependency below it (nothing deeper explains it), **or** an
   anomalous service that shows an **own-origin signal** even though something below it is failing: an error logged by the
   service itself that is not a reaction to a dependency (``injected_fault``, ``unhandled_exception``...: anything except plain
   request logs), or a health endpoint that does not answer at all. Victims of a failing dependency log the dependency and
   answer 5xx; they do not log a cause of their own. Such a masked cause is an independent fault *behind* the failing dependency.
3. Every other anomalous service is a *victim* and is attached to the root causes beneath it: a cascade is ONE fault, not many.
4. Two roots are never merged just because they fail at the same time; and unrelated symptoms are never forced onto one root.

The result is evidence for people and agents, not a proof: the heuristic can miss a fault that leaves no own-origin signal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

import networkx as nx

from app.asyncwork.evidence import is_condition_evidence
from app.schemas.analysis import Evidence
from app.schemas.incident import FaultState, IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import build_dependency_graph, dependents_of

PASSIVE_EVENTS = {"request_completed", "service_started", "chaos_cleared", "order_created"}
OWN_ORIGIN_WINDOW = timedelta(seconds=120)  # a log older than the incident (minus this) belongs to an earlier problem
MAX_EVIDENCE_PER_FAULT = 8


@dataclass
class FaultAnalysis:
    faults: list[FaultState]
    multi: bool
    notes: list[str] = field(default_factory=list)
    anomalous: set[str] = field(default_factory=set)  # what fails right now (the candidates for a read-only test)


def _event(e: Evidence) -> str:
    parts = e.summary.split()
    return parts[1].lower() if len(parts) > 1 else ""


def _recent(e: Evidence, since: datetime | None) -> bool:
    if since is None or not e.observed_at:
        return True  # unknown age: do not discard
    try:
        return datetime.fromisoformat(e.observed_at.replace("Z", "+00:00")) >= since
    except ValueError:
        return True


def own_origin(service: str, evidence: list[Evidence], since: datetime | None = None) -> list[str]:
    """Ids of evidence showing a cause that is the service's own, not a reaction to a failing dependency."""
    ids: list[str] = []
    for e in evidence:
        if e.service != service:
            continue
        if e.kind == "log" and len(e.refers_to) <= 1 and _event(e) not in PASSIVE_EVENTS and _recent(e, since):
            ids.append(e.id)
        elif e.kind == "probe" and e.id.endswith(":health") and "unreachable" in e.summary:
            ids.append(e.id)
        elif e.kind == "metric" and (is_condition_evidence(e.id) or ":resource:" in e.id):
            ids.append(e.id)  # a measured async condition (stalled worker, failing jobs, ...) or a saturated resource is a cause of the service's own
        elif e.kind == "container" or (e.kind == "change" and e.id.endswith(":deploy")):
            ids.append(e.id)  # killed by the kernel (OOM) / a release that preceded its first failure: causes of the service's own, whatever fails below it
    return ids


def analyze_faults(
    system: SystemConfig,
    incident: IncidentRecord,
    evidence: list[Evidence],
    model_services: set[str],
    existing: list[FaultState] | None = None,
    contradicting: dict[str, list[str]] | None = None,
    current: set[str] | None = None,
) -> FaultAnalysis:
    graph = build_dependency_graph(system)
    known = set(graph.nodes)
    # what fails NOW (Monitoring's thresholds, re-evaluated); an incident's affected list only ever grows, so it is the fallback
    anomalous = {s for s in (current if current is not None else incident.affected_services) if s in known}
    for e in evidence:
        if ":dependency_up:" in e.id:
            anomalous.add(e.id.rsplit(":", 1)[1])  # metric:<caller>:dependency_up:<dependency>
        elif is_condition_evidence(e.id):
            anomalous.add(e.service)  # metric:<service>:async:<kind>: measured trouble that no health check or error rate shows
    anomalous &= known

    try:
        since = datetime.fromisoformat(incident.detected_at.replace("Z", "+00:00")) - OWN_ORIGIN_WINDOW
    except ValueError:
        since = None

    def below(service: str) -> set[str]:
        return set(nx.descendants(graph, service))

    sinks = {s for s in anomalous if not (below(s) & anomalous)}
    masked = {s for s in anomalous - sinks if own_origin(s, evidence, since)}
    roots = sinks | masked
    order = sorted(roots, key=lambda s: (len(below(s)), s))  # deepest first: what others depend on comes first

    notes: list[str] = []
    if len(roots) >= 2:
        notes.append(f"{len(roots)} independent root causes: {order}")
    for m in sorted(masked):
        notes.append(f"'{m}' has a cause of its own although {sorted(below(m) & anomalous)} below it also fails")

    previous = {f.root_cause: f for f in (existing or [])}
    next_number = 1 + max([int(f.fault_id[1:]) for f in previous.values()] or [0])
    faults: list[FaultState] = []
    for root in order:
        victims = sorted(
            (v for v in anomalous - roots if root in below(v)),
            key=lambda s: (len(below(s)), s),
        )
        services = [root, *victims]
        own = [e for e in evidence if e.service == root and e.kind != "memory"]
        callers = [e for e in evidence if e.service != root and root in e.refers_to and e.kind in ("log", "metric", "trace")]
        decisive = [e.id for e in own if e.kind == "container" or (e.kind == "change" and e.id.endswith(":deploy")) or ":resource:" in e.id]  # first: a long log list must not push them out
        ids = list(dict.fromkeys(decisive + [e.id for e in own] + [e.id for e in callers]))[:MAX_EVIDENCE_PER_FAULT]
        first_seen = incident.service_first_seen.get(root)
        old = previous.get(root)
        if old is not None:
            fault = old.model_copy(update={"affected_services": services, "evidence_ids": ids or old.evidence_ids, "masked_by": sorted(below(root) & roots), "model_named": root in model_services or old.model_named})
            if old.status == "recovered":
                fault = fault.model_copy(update={"status": "detected", "verification_status": "not_started", "notes": [*old.notes, "failing again"]})
        else:
            fault = FaultState(
                fault_id=f"F{next_number}",
                root_cause=root,
                affected_services=services,
                evidence_ids=ids,
                masked_by=sorted(below(root) & roots),
                model_named=root in model_services,
                first_seen_at=first_seen,
                status="detected" if ids else "inconclusive",
            )
            next_number += 1
        fault = fault.model_copy(update={"contradicting": (contradicting or {}).get(root, fault.contradicting)})
        if not model_services & {root} and "the model did not name this cause; the evidence does" not in fault.notes:
            fault.notes.append("the model did not name this cause; the evidence does")
        faults.append(fault)

    # faults of earlier rounds whose root is no longer anomalous stay in the list as they were (recovered or not)
    for root, old in previous.items():
        if root not in roots:
            faults.append(old)
    faults.sort(key=lambda f: int(f.fault_id[1:]))
    # who must be repaired first: a fault whose root sits above (depends on) another fault's root waits for it
    by_root = {f.root_cause: f for f in faults}
    for f in faults:
        f.depends_on = sorted(by_root[r].fault_id for r in below(f.root_cause) if r in by_root and r in roots and f.root_cause in roots)
    multi = len(roots) >= 2 or bool(existing)
    return FaultAnalysis(faults, multi, notes, anomalous)


def blast_radius(system: SystemConfig, service: str) -> set[str]:
    """Services that feel an interruption of ``service``."""
    return dependents_of(build_dependency_graph(system), service)
