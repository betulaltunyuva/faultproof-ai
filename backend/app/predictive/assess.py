"""Service-level risk, SLO risk and multi-service (dependency graph) reasoning on top of the per-metric signals."""

from __future__ import annotations

import networkx as nx

from app.predictive.metrics import MetricSpec, build_catalog
from app.predictive.model import LEVEL_ORDER, Assessment, ReasoningGroup, RiskFactor, ServiceRisk, Series, Signal
from app.predictive.signals import analyze_series
from app.schemas.system import PredictiveConfig, SystemConfig
from app.tools.dependency_graph import build_dependency_graph, dependents_of, origin_candidates

# Metrics that are views of the SAME evidence are one family: two of them are not independent confirmations.
FAMILY = {
    "error_rate": "errors", "slo_burn": "errors", "retry_rate": "errors", "completion_rate": "errors",
    "p95_latency": "latency", "job_duration_p95": "latency",
    "queue_depth": "saturation", "backlog_growth": "saturation", "memory": "saturation", "cpu": "saturation", "heartbeat_age": "liveness",
    "throughput": "throughput", "job_throughput": "throughput",
}
SLO_METRICS = {"error_rate", "p95_latency", "slo_burn", "completion_rate", "job_duration_p95"}
QUEUE_KINDS = {"queue_depth", "backlog_growth"}
THROUGHPUT_KINDS = {"job_throughput", "completion_rate", "throughput"}

SUGGESTIONS = {
    "rising_latency": "Read-only: compare recent traces of {s} (slow spans, slowest dependency) and its dependency health.",
    "rising_error_rate": "Read-only: read the newest WARNING/ERROR logs of {s} and the error codes of its callers.",
    "queue_growth": "Read-only: compare the arrival rate with the worker's completed-jobs rate and check the worker heartbeat.",
    "throughput_drop": "Read-only: check whether the drop is upstream (fewer requests) or local (slower processing).",
    "completion_drop": "Read-only: sample the failed-job reasons in the worker logs.",
    "memory_growth": "Read-only: watch whether memory keeps growing after load stays constant; compare with the restart history of {s}.",
    "heartbeat_aging": "Read-only: re-check the worker's health endpoint and its queue connection.",
    "slo_budget_burn": "Read-only: compare the error-budget burn of {s} with its dependencies; plan the review before the budget is spent.",
    "retry_growth": "Read-only: check what makes jobs fail and be retried before the queue fills with retries.",
    "intermittent_degradation": "Read-only: look for what repeats (periodic job, garbage collection, a flapping dependency) in the logs of {s}.",
}


def _meta(catalog: list[MetricSpec]) -> dict[str, MetricSpec]:
    return {s.name: s for s in catalog}


REQUEST_RATE = "throughput"
SERVICE_HEALTH = ("error_rate", "p95_latency")
DEMAND_NOTE = "fewer requests while this service's errors and latency stay normal: a change in demand, not a precursor of a failure"


def _demand_change_only(sigs: list[Signal]) -> None:
    """A falling request rate of a service whose own error rate and latency are measured and normal is a change in demand (a load peak
    ending, fewer users), not a sign that the service is failing: on its own it raises no warning. Together with another degrading signal
    of the same service it still counts. Only the request rate: a worker's job rate is judged with its queue (``_group``)."""
    drops = [s for s in sigs if s.metric == REQUEST_RATE and s.degrading]
    if not drops or any(s.degrading for s in sigs if s.metric != REQUEST_RATE):
        return
    if not any(s.metric in SERVICE_HEALTH and s.quality.usable for s in sigs):
        return  # errors and latency not measurable: a drop cannot be called harmless
    for s in drops:
        s.degrading, s.risk = False, "LOW"
        s.reasons = [DEMAND_NOTE, *s.reasons]


def _service_level(system: SystemConfig, service: str, sigs: list[Signal], cfg: PredictiveConfig, dependents: int) -> ServiceRisk:
    crit = system.service(service).criticality if system.service(service) else "medium"
    sr = ServiceRisk(service=service, criticality=crit, signals=sigs)
    usable = [s for s in sigs if s.quality.usable]
    if not usable:
        states = sorted({s.quality.state for s in sigs}) or ["missing"]
        sr.level, sr.data_quality = "UNKNOWN", ("missing" if not sigs else states[0])
        sr.summary = "Insufficient data" + (f" ({'; '.join(sorted({s.quality.detail for s in sigs if s.quality.detail})[:2])})" if sigs else " (no metrics measured for this service)")
        return sr
    sr.data_quality = "ok" if len(usable) == len(sigs) else "partial"
    deg = [s for s in usable if s.degrading]
    if not deg:
        sr.level, sr.risk_index = "LOW", max((s.risk_index or 0.0) for s in usable)
        sr.summary = "No degradation visible in the measured metrics" + ("" if sr.data_quality == "ok" else " (some metrics are not measurable)")
        return sr
    top = max(deg, key=lambda s: (LEVEL_ORDER[s.risk], s.risk_index or 0))
    families = {FAMILY.get(s.metric, s.metric) for s in deg}
    idx = top.risk_index or 0.0
    notes: list[str] = []
    if len(families) >= 2:
        idx += 0.12
        notes.append(f"independent evidence: {', '.join(sorted(families))}")
    if crit == "high":
        idx += 0.08
        notes.append("critical service")
    elif crit == "low":
        idx -= 0.05
    if dependents:
        idx += min(0.06, 0.03 * dependents)
        notes.append(f"{dependents} service(s) depend on it")
    idx = round(min(1.0, max(0.0, idx)), 2)
    level = top.risk
    if level != "HIGH" and idx >= 0.4:
        level = "MEDIUM"
    if level == "MEDIUM" and idx >= 0.7 and len(families) >= 2:
        level = "HIGH"
    if level == "LOW" and idx < 0.4:
        level = "LOW"
    sr.level, sr.risk_index, sr.kind = level, idx, top.kind
    sr.summary = f"{top.label}: {top.reasons[0] if top.reasons else top.kind}" + (f" ({'; '.join(notes)})" if notes else "")
    sr.signals = sorted(sigs, key=lambda s: (-LEVEL_ORDER[s.risk], -(s.risk_index or 0)))
    # SLO risk: a limit the SLO defines is approaching
    items = []
    for s in deg:
        if s.metric in SLO_METRICS and s.threshold is not None:
            soon = None
            if s.forecast:
                soon = next((p.horizon_min for p in s.forecast.projections if p.supported and p.may_reach_threshold), None)
            if s.observed_breach or (s.proximity or 0) >= cfg.warn_proximity or soon is not None:
                items.append({"metric": s.metric, "proximity": s.proximity, "limit": s.threshold, "already_over": s.observed_breach,
                              "may_reach_within_min": soon, "note": "SLO limit approaching - an expectation from the trend, not a recorded breach"})
    if items:
        sr.slo_risk = {"approaching": True, "items": items}
    return sr


def _group(system: SystemConfig, graph: nx.DiGraph, risks: dict[str, ServiceRisk], cfg: PredictiveConfig) -> list[ReasoningGroup]:
    flagged = [s for s, r in risks.items() if r.level in ("MEDIUM", "HIGH") or any(x.degrading for x in r.signals)]
    if not flagged:
        return []
    onset = {s: min((x.onset_t for x in risks[s].signals if x.degrading and x.onset_t), default=None) for s in flagged}
    sub = nx.Graph()
    sub.add_nodes_from(flagged)
    for a in flagged:
        for b in flagged:
            if a != b and nx.has_path(graph, a, b):
                sub.add_edge(a, b)
    groups: list[ReasoningGroup] = []
    comps = [sorted(c, key=[s.id for s in system.services].index) for c in nx.connected_components(sub)]
    for comp in comps:
        metrics = sorted({x.metric for s in comp for x in risks[s].signals if x.degrading})
        impact = sorted({d for s in comp for d in dependents_of(graph, s)} - set(comp))
        if len(comp) == 1:
            s = comp[0]
            groups.append(ReasoningGroup(kind="single_service", services=comp, metrics=metrics, origin_candidates=comp, possible_impact=impact,
                                         corroborated=len({FAMILY.get(m, m) for m in metrics}) >= 2,
                                         summary=f"Early degradation in {s} only; no dependency of it shows a warning." + (f" It could reach {', '.join(impact)} if it continues (prediction)." if impact else "")))
            continue
        origins = [o for o in origin_candidates(graph, comp) if o in comp] or comp
        # a dependency chain is a plausible propagation only when the dependency deviated first (or together)
        step = cfg.step_s
        times = {s: onset.get(s) for s in comp}
        known = [t for t in times.values() if t is not None]
        ordered = all(times[o] is not None and all(times[o] <= t + step for t in known) for o in origins) if len(known) == len(comp) else None
        if ordered:
            groups.append(ReasoningGroup(kind="dependency_propagation", services=comp, metrics=metrics, origin_candidates=origins, possible_impact=impact, corroborated=True,
                                         summary=f"{', '.join(origins)} deviated first and {', '.join(s for s in comp if s not in origins)} depend(s) on it: consistent with a possible propagation. Not confirmed, not a recorded failure."))
        else:
            why = "the dependent deviated first or the onset order is unknown" if ordered is False else "onset times are not all known"
            groups.append(ReasoningGroup(kind="correlation_only", services=comp, metrics=metrics, origin_candidates=origins, possible_impact=impact,
                                         summary=f"{', '.join(comp)} deviate and are linked by dependencies, but {why}: only a correlation, no propagation claim."))
    if len(comps) >= 2:
        groups.append(ReasoningGroup(kind="multiple_independent", services=[s for c in comps for s in c], metrics=sorted({m for g in groups for m in g.metrics}), corroborated=True,
                                     origin_candidates=[g.origin_candidates[0] for g in groups if g.origin_candidates][:4],
                                     summary=f"{len(comps)} early warnings without a dependency between them: independent evidence of more than one developing problem."))
    by_metric: dict[str, list[str]] = {}
    for s in flagged:
        for x in risks[s].signals:
            if x.degrading:
                by_metric.setdefault(x.metric, []).append(s)
    for m, svcs in by_metric.items():
        if len(svcs) >= 2:
            groups.append(ReasoningGroup(kind="same_metric_multiple_services", services=sorted(set(svcs)), metrics=[m],
                                         summary=f"'{m}' degrades in {', '.join(sorted(set(svcs)))}: a shared cause (load, a common dependency) is possible; this alone does not say which."))
    a = system.async_work
    if a is not None and a.worker in risks:
        w = risks[a.worker]
        q = [x for x in w.signals if x.metric in QUEUE_KINDS and x.degrading]
        t = [x for x in w.signals if x.metric in THROUGHPUT_KINDS and x.degrading]
        if q and t:
            groups.append(ReasoningGroup(kind="queue_worker", services=[a.worker] + ([a.queue] if a.queue else []), metrics=sorted({x.metric for x in q + t}), corroborated=True,
                                         origin_candidates=[a.worker], possible_impact=sorted(dependents_of(graph, a.worker)),
                                         summary="The queue grows while the worker's processing falls: the backlog is explained by slower consumption, not by a burst of arrivals."))
        elif q:
            groups.append(ReasoningGroup(kind="queue_worker", services=[a.worker], metrics=sorted({x.metric for x in q}), corroborated=False,
                                         summary="The queue grows but the worker's processing has not dropped: consistent with a burst or a rising arrival rate; not corroborated as a worker problem."))
    return groups


def assess_system(system: SystemConfig, series: list[Series], cfg: PredictiveConfig, now: float, open_services: set[str] | None = None,
                  unavailable: str | None = None, catalog: list[MetricSpec] | None = None) -> Assessment:
    from datetime import datetime, timezone

    catalog = catalog if catalog is not None else build_catalog(system, cfg)
    meta = _meta(catalog)
    graph = build_dependency_graph(system)
    by_service: dict[str, list[Signal]] = {}
    for s in series:
        m = meta.get(s.metric)
        sig = analyze_series(s, cfg, now, m.label if m else s.metric, m.kind if m else "custom_trend", m.floor if m else 0.0, m.min_level if m else 0.0)
        by_service.setdefault(s.service, []).append(sig)
    for sigs in by_service.values():
        _demand_change_only(sigs)
    risks: dict[str, ServiceRisk] = {}
    for svc in system.services:
        sr = _service_level(system, svc.id, by_service.get(svc.id, []), cfg, len(dependents_of(graph, svc.id)))
        sr.in_open_incident = svc.id in (open_services or set())
        risks[svc.id] = sr
    groups = _group(system, graph, risks, cfg)
    for g in groups:
        for s in g.services:
            if s in risks and g.possible_impact:
                risks[s].possible_dependency_impact = sorted(set(risks[s].possible_dependency_impact) | set(g.possible_impact))
    suggestions: list[str] = []
    for r in risks.values():
        if r.level in ("MEDIUM", "HIGH"):
            for sg in r.signals:
                tmpl = SUGGESTIONS.get(sg.kind)
                if sg.degrading and tmpl and tmpl.format(s=r.service) not in suggestions:
                    suggestions.append(tmpl.format(s=r.service))
    if suggestions:
        suggestions.append("No automatic action is taken on a prediction. If a failure is confirmed, the normal Diagnosis -> Planning -> Safety -> Approval -> Recovery -> Verification chain applies.")
    return Assessment(system_id=system.system_id, at=now, as_of=datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
                      services=list(risks.values()), groups=groups, unavailable=unavailable, suggestions=suggestions)
