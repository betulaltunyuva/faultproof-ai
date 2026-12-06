"""Causal roles: for every failing service - is it a cause, a symptom, a cascade victim, a second independent fault, a coincidence, or unknown?

The dependency graph and the evidence decide; time only supports or contradicts. A service that failed first is NOT thereby the cause
(``temporal.py`` reports order, nothing more), and two services failing together are NOT thereby related.

Roles
  root_cause           the one cause with evidence of its own; the others below it fail because of it
  independent_failure  one of SEVERAL causes that have evidence of their own and no cause-effect path between them
  cascading_failure    fails because a dependency fails, and evidence of its own links it to that dependency
  symptom              fails, and the dependency graph says a failing dependency explains it, but no evidence ties the two together
  correlated_event     fails at the same time as a cause but has no evidence of its own and no dependency path to it: causality is not shown
  unknown              not enough evidence for any of the above (INCONCLUSIVE for this service)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

import networkx as nx

from app.agents.fault_analysis import OWN_ORIGIN_WINDOW, analyze_faults, own_origin
from app.rca.temporal import TemporalFindings, parse_timestamp
from app.rca.feedback import RecoveryFeedback
from app.schemas.analysis import Evidence
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import build_dependency_graph

Role = Literal["root_cause", "independent_failure", "cascading_failure", "symptom", "correlated_event", "unknown"]
Basis = Literal["evidence", "structure", "coincidence", "none"]


@dataclass
class ServiceRole:
    service: str
    role: Role
    basis: Basis
    caused_by: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    temporal: str | None = None  # how the onset compares with the cause (a hint, never the basis)
    temporal_contradicts: bool = False

    def as_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


@dataclass
class CausalAnalysis:
    roles: list[ServiceRole] = field(default_factory=list)
    cascades: list[dict[str, object]] = field(default_factory=list)  # {"root": s, "victims": [..]}
    independent: list[str] = field(default_factory=list)
    correlated: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def role_of(self, service: str) -> ServiceRole | None:
        return next((r for r in self.roles if r.service == service), None)

    def as_dict(self) -> dict[str, object]:
        return {"roles": [r.as_dict() for r in self.roles], "cascades": self.cascades, "independent": self.independent, "correlated": self.correlated, "unknown": self.unknown, "notes": self.notes}


_FAR = datetime(3000, 1, 1, tzinfo=timezone.utc)


def _since(incident: IncidentRecord) -> datetime | None:
    at, _ = parse_timestamp(incident.detected_at, _FAR)
    return at - OWN_ORIGIN_WINDOW if at else None


def classify_causes(
    system: SystemConfig,
    incident: IncidentRecord,
    evidence: list[Evidence],
    temporal: TemporalFindings,
    model_services: set[str] | None = None,
    current: set[str] | None = None,
    feedback: list[RecoveryFeedback] | None = None,
) -> CausalAnalysis:
    graph = build_dependency_graph(system)
    found = analyze_faults(system, incident, evidence, model_services or set(), None, current=current)
    since = _since(incident)
    out = CausalAnalysis(notes=list(found.notes))
    roots = [f.root_cause for f in found.faults]
    victims_of = {f.root_cause: [v for v in f.affected_services if v != f.root_cause] for f in found.faults}

    def evidence_of_cause(service: str) -> list[str]:
        ids = own_origin(service, evidence, since)
        ids += [e.id for e in evidence if f":dependency_up:{service}" in e.id]  # a caller reports it down
        return list(dict.fromkeys(ids))

    strong = {r: evidence_of_cause(r) for r in roots}
    strong_roots = [r for r in roots if strong[r]]
    cleared_by_fix = {(f.service, s) for f in (feedback or []) if f.outcome == "fixed" for s in f.cleared}
    persisted_after_fix = {s for f in (feedback or []) if f.outcome == "fixed" for s in f.still_failing}

    for root in roots:
        reasons: list[str] = []
        others = [r for r in roots if r != root]
        related = [o for o in others if nx.has_path(graph, root, o) or nx.has_path(graph, o, root)]
        if strong[root]:
            if len(strong_roots) >= 2:
                role: Role = "independent_failure"
                independent_of = [o for o in strong_roots if o != root and o not in related]
                reasons.append(f"evidence of its own ({len(strong[root])} item(s)) and no cause-effect path to the other cause(s) {sorted(independent_of)}" if independent_of else "evidence of its own, hidden behind a failing dependency")
                out.independent.append(root)
            else:
                role = "root_cause"
                reasons.append(f"evidence of its own ({len(strong[root])} item(s)); nothing deeper explains it")
            by_id = {e.id: e for e in evidence}
            if all(by_id[i].trust == "untrusted" for i in strong[root] if i in by_id):
                reasons.append("its own evidence is log text written by the service itself (untrusted): weaker than a measurement")
            out.roles.append(ServiceRole(root, role, "evidence", [], reasons, strong[root][:6]))
        elif strong_roots and not related:
            out.roles.append(ServiceRole(root, "correlated_event", "coincidence", [], [
                "fails at the same time as a cause, but has no evidence of its own and no dependency path to it: causality is not shown (it may be coincidence or a cause nothing here measures)"]))
            out.correlated.append(root)
        else:
            out.roles.append(ServiceRole(root, "unknown", "none", [], ["no evidence of its own names it as a cause: not enough to call it a root cause (INCONCLUSIVE)"]))
            out.unknown.append(root)

    for root in roots:
        victims = victims_of.get(root, [])
        if victims:
            out.cascades.append({"root": root, "victims": victims})
        path_nodes = lambda v: (set(nx.descendants(graph, v)) & (set(nx.ancestors(graph, root)) | {root})) | {root}  # noqa: E731
        for v in victims:
            nodes = path_nodes(v)
            links = [e.id for e in evidence if e.service == v and e.kind in ("log", "metric", "trace") and (set(e.refers_to) & nodes) and e.id not in strong.get(v, [])]
            links += [e.id for e in evidence if e.kind == "trace" and v in e.refers_to and root in e.refers_to and e.id not in links]
            rel = temporal.relation(root, v)
            gap = temporal.gap_s(root, v)
            hint, contradicts = None, False
            if rel == "before":
                hint = f"'{root}' showed its anomaly {gap:.0f} s before '{v}' (supports the cascade; order alone is not proof)"
            elif rel == "simultaneous":
                hint = f"'{root}' and '{v}' started within {temporal.tolerance_s:.0f} s of each other (consistent, not decisive)"
            elif rel == "after":
                hint, contradicts = f"'{v}' showed its anomaly {abs(gap or 0):.0f} s BEFORE '{root}': the order does not fit a cascade from '{root}'", True
            if v in persisted_after_fix:
                role, basis = "unknown", "none"
                reasons = [f"it still fails after its supposed cause '{root}' was repaired and verified: a cause of its own is not excluded"]
                out.unknown.append(v)
            elif links:
                role, basis = "cascading_failure", "evidence"
                reasons = [f"depends on '{root}' (dependency path in the system definition) and {len(links)} evidence item(s) of its own tie its failure to it"]
                if contradicts:
                    reasons.append("the temporal order contradicts this: treat it as less certain")
            else:
                role, basis = "symptom", "structure"
                reasons = [f"a failing dependency ('{root}') explains it according to the dependency graph, but no evidence ties the two together"]
            if (root, v) in cleared_by_fix or any(s == v for (_svc, s) in cleared_by_fix):
                reasons.append("it recovered after its cause was repaired: consistent with the cascade (not proof)")
            out.roles.append(ServiceRole(v, role, basis, [root], reasons, links[:6], hint, contradicts))  # type: ignore[arg-type]

    if len(strong_roots) >= 2:
        out.notes.append(f"{len(strong_roots)} independent causes with evidence of their own: {sorted(strong_roots)}")
    for r in out.roles:
        if r.temporal_contradicts:
            out.notes.append(f"temporal order contradicts the cascade '{r.caused_by[0] if r.caused_by else '?'}' -> '{r.service}'")
    for n in temporal.notes[:6]:
        out.notes.append(f"time: {n}")
    return out
