"""Hypothesis validator: weighs rival root-cause hypotheses against the evidence and runs read-only tests.

The LLM proposes ranked candidates. This module does NOT trust that ranking: it builds a hypothesis for every
candidate plus the structurally plausible alternatives (the dependency-analysis origins and what the leading
candidates depend on), collects supporting and contradicting evidence for each with explicit rules, runs a bounded
number of allowed read-only tests (``tools/probes.py``) on the leaders, and re-ranks.

Scores are transparent heuristic weights, NOT probabilities. When the evidence stays insufficient the result is
``inconclusive`` and the Safety Agent will refuse an automatic action based on it. No LLM is used here, so
the result is deterministic and testable. Every evidence id it cites was collected (or produced by a test) in this run.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx
import networkx as nx

from app.schemas.analysis import DiagnosisCandidate, DiagnosisResult, Evidence, HypothesisAssessment, HypothesisReport, ProbeResult
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import build_dependency_graph, dependencies_of
from app.tools.probes import PROBES

log = logging.getLogger("faultproof.hypothesis")

# Heuristic weights (documented in README, "Hypothesis testing").
W_ORIGIN = 0.25  # deepest component that explains every affected service
W_DEPENDENCY_DOWN = 0.30  # a caller's dependency_up metric says this service is down
W_OWN_ERROR = 0.10  # per own error/metric evidence item (capped)
CAP_OWN_ERROR = 0.30
W_CALLER_LOG = 0.08  # per log of ANOTHER service that names this one as the failing dependency (capped)
CAP_CALLER_LOG = 0.24
W_LATENCY = 0.15
W_TRACE = 0.15  # a trace shows the first error was raised here (observation, not proof of cause)
W_TRACE_PEER = 0.10  # a trace shows a call TO this service failing
W_MEMORY = 0.10  # a similar earlier incident had this root cause: a prior, never proof
W_PROBE_FAILED = 0.35  # its own health endpoint does not answer healthy
C_VICTIM_EXPLICIT = 0.30  # a dependency_up metric says one of its own dependencies is down: a victim, not the origin
C_VICTIM = 0.30  # one of its dependencies is also affected (structural hint only)
C_PROBE_HEALTHY = 0.25  # health endpoint is fine and there are no own error signals
C_UNAFFECTED = 0.20  # not affected and no evidence at all
LLM_WEIGHT = 0.2  # share of the model's own confidence in the final ranking value
STRONG_SCORE = 0.7
MAX_HYPOTHESES = 5
MAX_PROBES_PER_ROUND = 4


@dataclass
class Validation:
    report: HypothesisReport
    evidence: list[Evidence]  # evidence produced by tests (to be added to the collected evidence)
    result: DiagnosisResult  # candidates re-ranked (and completed) by the validator


@dataclass
class _Scored:
    service: str
    score: float
    final: float
    llm: float | None
    supporting: list[str] = field(default_factory=list)
    contradicting: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


class HypothesisValidator:
    def __init__(self, system: SystemConfig, http: httpx.AsyncClient) -> None:
        self._system = system
        self._http = http
        self._graph: nx.DiGraph = build_dependency_graph(system)

    # --- scoring -----------------------------------------------------------------------------

    def _score(
        self,
        service: str,
        llm: float | None,
        evidence: list[Evidence],
        probes: list[ProbeResult],
        affected: set[str],
        origins: set[str],
    ) -> _Scored:
        support: list[tuple[float, str]] = []
        against: list[tuple[float, str]] = []
        cfg = self._system.service(service)
        deps = set(cfg.dependencies) if cfg else set()
        explicit = [d for d in deps if any(f":dependency_up:{d}" in e.id and e.service == service for e in evidence)]
        structural = [d for d in deps if d in affected and d not in explicit]

        def add(weight: float, reason: str, discountable: bool = True) -> None:
            """Symptoms of a service whose own dependency is reported down are largely explained by that dependency: they count half."""
            if explicit and discountable:
                support.append((weight * 0.5, reason + " (halved: explained by its failing dependency)"))
            else:
                support.append((weight, reason))

        if service in origins and not explicit:
            add(W_ORIGIN, f"{service} is the deepest component that explains every affected service")
        own = [e for e in evidence if e.service == service and e.kind in ("log", "metric") and "dependency_up" not in e.id and "p95" not in e.id]
        own_pts = min(CAP_OWN_ERROR, W_OWN_ERROR * len(own))
        own_ids = [e.id for e in own]
        caller_logs = [e for e in evidence if e.kind == "log" and e.service != service and service in e.refers_to]
        caller_pts = min(CAP_CALLER_LOG, W_CALLER_LOG * len(caller_logs))
        dep_down = [e for e in evidence if f":dependency_up:{service}" in e.id]
        latency = [e for e in evidence if e.id == f"metric:{service}:p95_latency_s"]
        sup_ids: list[str] = []
        if own_pts:
            add(own_pts, f"{len(own)} own error/metric evidence item(s)")
            sup_ids += own_ids
        if caller_pts:
            add(caller_pts, f"{len(caller_logs)} log record(s) of callers name it as the failing dependency")
            sup_ids += [e.id for e in caller_logs]
        if dep_down:
            add(W_DEPENDENCY_DOWN, "a caller's dependency_up metric reports it down", discountable=False)
            sup_ids += [e.id for e in dep_down]
        if latency:
            add(W_LATENCY, "its own p95 latency was measured")
            sup_ids += [e.id for e in latency]

        traces_here = [e for e in evidence if e.kind == "trace" and e.service == service and len(e.refers_to) > 1]
        traces_peer = [e for e in evidence if e.kind == "trace" and e.service != service and service in e.refers_to]
        if traces_here:
            add(W_TRACE, "traces show the first error was raised here")
            sup_ids += [e.id for e in traces_here]
        if traces_peer:
            add(W_TRACE_PEER, "traces show calls to it failing", discountable=False)
            sup_ids += [e.id for e in traces_peer]

        memory_here = [e for e in evidence if e.kind == "memory" and e.service == service]
        if memory_here:
            add(W_MEMORY, "a similar earlier incident had this root cause (prior, not proof)", discountable=False)
            sup_ids += [e.id for e in memory_here]

        probe_ev = {p.test: p for p in probes if p.service == service and p.ok}
        health = probe_ev.get("health_probe")
        missing: list[str] = []
        if health is not None:
            healthy = "HTTP 200" in health.finding
            if not healthy:
                add(W_PROBE_FAILED, f"health probe: {health.finding}")
                sup_ids.append(health.evidence_id or "")
            elif not own and not dep_down:
                against.append((C_PROBE_HEALTHY, f"health probe says healthy and no own error signals ({health.finding})"))
        elif cfg is None or cfg.health_url is None:
            missing.append(f"'{service}' has no health endpoint: it cannot be probed directly")
        else:
            missing.append(f"health of '{service}' not tested")
        failed_logs = [p for p in probes if p.service == service and p.test == "error_logs_probe" and not p.ok]
        if failed_logs:
            missing.append(f"error-log test of '{service}' could not run: {failed_logs[0].finding}")
        if cfg is not None and cfg.logs_url is None:
            missing.append(f"'{service}' exposes no logs: only indirect evidence")

        if explicit:
            against.append((C_VICTIM_EXPLICIT, f"dependency_up reports its own dependency {sorted(explicit)} down: a victim, not the origin"))
        elif structural:
            against.append((C_VICTIM, f"its own dependency {sorted(structural)} is failing too: probably a victim, not the origin"))
        if service not in affected and not support:
            against.append((C_UNAFFECTED, "not affected and no evidence names it"))

        score = max(0.0, min(1.0, sum(w for w, _ in support) - sum(w for w, _ in against)))
        final = (1 - LLM_WEIGHT) * score + LLM_WEIGHT * (llm if llm is not None else 0.0)
        return _Scored(
            service=service,
            score=round(score, 3),
            final=round(final, 3),
            llm=llm,
            supporting=list(dict.fromkeys(i for i in sup_ids if i)),
            contradicting=[reason for _, reason in against],
            missing=missing,
        )

    def _decisive(self, ranked: list[_Scored]) -> bool:
        cfg = self._system.analysis
        if not ranked or ranked[0].score < cfg.min_conclusive_score:
            return False
        if len(ranked) == 1 or ranked[0].score >= STRONG_SCORE:
            return True
        return ranked[0].final - ranked[1].final >= cfg.separation_margin

    # --- tests -------------------------------------------------------------------------------

    async def _run_tests(self, services: list[str], done: set[tuple[str, str]]) -> tuple[list[ProbeResult], list[Evidence]]:
        results: list[ProbeResult] = []
        evidence: list[Evidence] = []
        for service in services:
            for name, probe in PROBES.items():
                if len(results) >= MAX_PROBES_PER_ROUND or (service, name) in done:
                    continue
                done.add((service, name))
                try:
                    result, ev = await probe(self._http, self._system, service)
                except Exception as exc:  # noqa: BLE001 - a broken test is "no evidence", never a crash
                    result, ev = ProbeResult(test=name, service=service, ok=False, finding=f"test crashed ({type(exc).__name__})"), None  # type: ignore[arg-type]
                if result.finding.startswith("no ") and not result.ok:
                    continue  # the service has no such endpoint: not a test that ran
                results.append(result)
                if ev is not None:
                    evidence.append(ev)
        return results, evidence

    # --- main --------------------------------------------------------------------------------

    async def validate(
        self, incident: IncidentRecord, evidence: list[Evidence], result: DiagnosisResult, analysis: dict[str, Any]
    ) -> Validation:
        cfg = self._system.analysis
        affected = set(incident.affected_services)
        origins = set(analysis.get("origin_candidates", []))
        llm_conf = {c.service: c.confidence for c in result.candidates}
        llm_rank = {c.service: i + 1 for i, c in enumerate(result.candidates)}

        # hypotheses: the model's candidates, the structural origins, and what the leading candidates depend on
        names = [c.service for c in result.candidates] + sorted(origins)
        for c in result.candidates[:2]:
            names += sorted(dependencies_of(self._graph, c.service))
        names = list(dict.fromkeys(n for n in names if self._system.service(n) is not None))

        all_evidence = list(evidence)
        tests: list[ProbeResult] = []
        done: set[tuple[str, str]] = set()
        ranked = self._rank(names, llm_conf, all_evidence, tests, affected, origins)
        rounds = 1
        while rounds < cfg.max_hypothesis_rounds:
            targets = [s.service for s in ranked[: 2 * rounds]]  # round 1: the top two, later rounds: the next ones
            new_tests, new_ev = await self._run_tests(targets, done)
            rounds += 1
            if not new_tests:
                break
            tests += new_tests
            all_evidence += new_ev
            ranked = self._rank(names, llm_conf, all_evidence, tests, affected, origins)
            if self._decisive(ranked):
                break

        inconclusive = not self._decisive(ranked)
        new_order = [s.service for s in ranked]
        first_guess = result.candidates[0].service
        changed = bool(new_order) and new_order[0] != first_guess
        assessments = [
            HypothesisAssessment(
                service=s.service,
                llm_confidence=s.llm,
                score=s.score,
                ranking_value=s.final,
                rank_before=llm_rank.get(s.service),
                rank_after=i + 1,
                supporting=s.supporting,
                contradicting=s.contradicting,
                missing_evidence=s.missing,
            )
            for i, s in enumerate(ranked[:MAX_HYPOTHESES])
        ]
        verdict = self._verdict(ranked, first_guess, changed, inconclusive, tests)
        report = HypothesisReport(
            hypotheses=assessments, tests=tests, rounds=rounds, ranking_changed=changed, inconclusive=inconclusive, verdict=verdict
        )
        return Validation(report, all_evidence[len(evidence):], self._reranked(result, ranked, assessments))

    def _rank(self, names, llm_conf, evidence, tests, affected, origins) -> list[_Scored]:  # type: ignore[no-untyped-def]
        scored = [self._score(n, llm_conf.get(n), evidence, tests, affected, origins) for n in names]
        order = {n: i for i, n in enumerate(names)}  # ties keep the model's order
        return sorted(scored, key=lambda s: (-s.final, order[s.service]))

    @staticmethod
    def _verdict(ranked: list[_Scored], first: str, changed: bool, inconclusive: bool, tests: list[ProbeResult]) -> str:
        if not ranked:
            return "no hypothesis could be formed"
        top = ranked[0]
        parts = [f"leading hypothesis '{top.service}' (heuristic score {top.score:.2f})"]
        if changed:
            parts.append(f"the model's first guess '{first}' was demoted after weighing the evidence and {len(tests)} test(s)")
        if len(ranked) > 1:
            parts.append(f"runner-up '{ranked[1].service}' ({ranked[1].score:.2f})")
        if inconclusive:
            parts.append("INCONCLUSIVE: the evidence does not separate the hypotheses well enough for an automatic action")
        return "; ".join(parts)

    @staticmethod
    def _reranked(result: DiagnosisResult, ranked: list[_Scored], assessments: list[HypothesisAssessment]) -> DiagnosisResult:
        by_service = {c.service: c for c in result.candidates}
        candidates: list[DiagnosisCandidate] = []
        for s in ranked[:MAX_HYPOTHESES]:
            existing = by_service.get(s.service)
            if existing is not None:
                candidates.append(existing)
            elif s.supporting:  # an alternative the model did not name, but the evidence supports
                candidates.append(
                    DiagnosisCandidate(
                        service=s.service,
                        reason=f"Added by hypothesis testing: heuristic score {s.score:.2f} from {len(s.supporting)} evidence item(s).",
                        evidence_ids=s.supporting[:6],
                        confidence=min(1.0, s.score),
                    )
                )
        if not candidates:
            return result
        uncertainties = list(result.uncertainties)
        for a in assessments[:2]:
            uncertainties += [m for m in a.missing_evidence if m not in uncertainties]
        return DiagnosisResult(candidates=candidates, uncertainties=uncertainties)
