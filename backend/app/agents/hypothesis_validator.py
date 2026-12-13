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

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import networkx as nx

from app.schemas.analysis import DiagnosisCandidate, DiagnosisResult, Evidence, HypothesisAssessment, HypothesisReport, ProbeResult
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.asyncwork.evidence import is_condition_evidence
from app.agents.runtime_evidence import is_deploy_evidence, is_late_deploy_evidence
from app.rca.quality import assess_quality, direct_evidence_ids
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
W_ASYNC = 0.30  # a measured async condition (stalled worker, failing jobs, queue unreachable, ...) names this service as the culprit
W_PROBE_FAILED = 0.35  # its own health endpoint does not answer healthy
W_DEPLOY = 0.30  # a release became active shortly BEFORE it first failed ("the last deploy" hypothesis): a lead, never proof
C_DEPLOY_AFTER_ONSET = 0.10  # ... but the release came AFTER its first failure: that explanation is dismissed (a small weakening, not a refutation of other causes)
W_RESOURCE = 0.30  # a measured resource of its own (pool, memory...) is saturated
W_OOM = 0.45  # the kernel killed its container for exceeding the memory limit: a direct, measured fact about THIS service
VICTIM_DISCOUNT_WITH_OWN_SIGNAL = 0.5  # a failing dependency explains only part of the failure of a service that also has an own-origin signal (deploy, OOM, saturation)
W_FEEDBACK_OK = 0.05  # an action on it was followed by a verified recovery: consistent with the hypothesis, NOT proof (the system may have recovered by itself)
C_FEEDBACK_FAILED = 0.10  # an action on it was verified as not fixing the system: the hypothesis is questioned, NOT refuted (per attempt, capped)
CAP_FEEDBACK_FAILED = 0.20
C_VICTIM_EXPLICIT = 0.30  # a dependency_up metric says one of its own dependencies is down: a victim, not the origin
C_VICTIM = 0.30  # one of its dependencies is also affected (structural hint only)
C_PROBE_HEALTHY = 0.25  # health endpoint is fine and there are no own error signals
C_UNAFFECTED = 0.20  # not affected and no evidence at all
LLM_WEIGHT = 0.2  # share of the model's own confidence in the final ranking value
STRONG_SCORE = 0.7
MAX_HYPOTHESES = 5
MAX_PROBES_PER_ROUND = 4


DUMP_ENV = "FAULTPROOF_EVIDENCE_DUMP"  # experiments only: a directory; every validation writes the inputs of its final ranking there


def _dump_inputs(incident: IncidentRecord, names: list[str], llm_conf: dict[str, float], evidence: list[Evidence], tests: list[ProbeResult],
                 affected: set[str], origins: set[str], ranked: list["_Scored"]) -> None:
    """Write what the final ranking was computed from, so the weights above can be re-evaluated offline against known root causes
    (experiments/rca_calibration.py). Off unless the environment variable is set; a failure here never affects the diagnosis."""
    target = os.environ.get(DUMP_ENV)
    if not target:
        return
    try:
        folder = Path(target)
        folder.mkdir(parents=True, exist_ok=True)
        n = 1
        while (folder / f"{incident.incident_id}-{n}.json").exists():
            n += 1
        doc = {
            "incident_id": incident.incident_id, "system_id": incident.system_id, "detected_at": incident.detected_at, "validation": n,
            "names": names, "llm_conf": llm_conf, "affected": sorted(affected), "origins": sorted(origins),
            "evidence": [e.model_dump(mode="json") for e in evidence], "tests": [t.model_dump(mode="json") for t in tests],
            "ranking": [{"service": s.service, "score": s.score, "final": s.final} for s in ranked],
        }
        (folder / f"{incident.incident_id}-{n}.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001
        log.warning("evidence dump failed", exc_info=True)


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
        own = [e for e in evidence if e.service == service and e.kind in ("log", "metric") and "dependency_up" not in e.id and "p95" not in e.id and ":async:" not in e.id and ":resource:" not in e.id]
        deploy = [e for e in evidence if e.service == service and e.kind == "change" and is_deploy_evidence(e.id)]
        late_deploy = [e for e in evidence if e.service == service and e.kind == "change" and is_late_deploy_evidence(e.id)]
        saturated = [e for e in evidence if e.service == service and e.kind == "metric" and ":resource:" in e.id]
        oom = [e for e in evidence if e.service == service and e.kind == "container" and e.id.endswith(":oom_killed")]
        own_signal = bool(deploy or saturated or oom)
        async_ev = [e for e in evidence if e.service == service and e.kind == "metric" and is_condition_evidence(e.id)]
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
        if async_ev:
            add(W_ASYNC, f"measured async condition(s): {', '.join(e.id.rsplit(':', 1)[1] for e in async_ev)}", discountable=False)
            sup_ids += [e.id for e in async_ev]
        if latency:
            add(W_LATENCY, "its own p95 latency was measured")
            sup_ids += [e.id for e in latency]
        if deploy:
            add(W_DEPLOY, f"a release became active shortly before it first failed ({deploy[0].summary})", discountable=False)
            sup_ids += [e.id for e in deploy]
        if saturated:
            add(W_RESOURCE, f"a measured resource of its own is saturated ({saturated[0].summary})", discountable=False)
            sup_ids += [e.id for e in saturated]
        if oom:
            add(W_OOM, "the kernel killed its container for exceeding its memory limit", discountable=False)
            sup_ids += [e.id for e in oom]
        if late_deploy:
            against.append((C_DEPLOY_AFTER_ONSET, f"the 'last deploy' explanation is dismissed: {late_deploy[0].summary}"))
            sup_ids += [e.id for e in late_deploy]

        traces_here = [e for e in evidence if e.kind == "trace" and e.service == service and len(e.refers_to) > 1]
        traces_peer = [e for e in evidence if e.kind == "trace" and e.service != service and service in e.refers_to]
        if traces_here:
            add(W_TRACE, "traces show the first error was raised here")
            sup_ids += [e.id for e in traces_here]
        if traces_peer:
            add(W_TRACE_PEER, "traces show calls to it failing", discountable=False)
            sup_ids += [e.id for e in traces_peer]

        feedback_here = [e for e in evidence if e.kind == "feedback" and e.service == service]
        not_fixed = [e for e in feedback_here if e.id.endswith(":not_fixed")]
        fixed = [e for e in feedback_here if e.id.endswith(":fixed")]
        if fixed:
            add(W_FEEDBACK_OK, "an action on it was followed by a verified recovery (consistent with the hypothesis, not proof: the system may have recovered by itself)", discountable=False)
            sup_ids += [e.id for e in fixed]
        if not_fixed:
            against.append((min(CAP_FEEDBACK_FAILED, C_FEEDBACK_FAILED * len(not_fixed)),
                            f"{len(not_fixed)} action(s) on it were verified as NOT fixing the system: the hypothesis is questioned, not refuted (the action may have been insufficient, or another fault hides behind it)"))
            sup_ids += [e.id for e in not_fixed]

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
            elif not own and not dep_down and not async_ev and not own_signal:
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

        share = VICTIM_DISCOUNT_WITH_OWN_SIGNAL if own_signal else 1.0
        note = " (halved: it also has a signal of its own)" if own_signal else ""
        if explicit:
            against.append((C_VICTIM_EXPLICIT * share, f"dependency_up reports its own dependency {sorted(explicit)} down: a victim, not the origin{note}"))
        elif structural:
            against.append((C_VICTIM * share, f"its own dependency {sorted(structural)} is failing too: probably a victim, not the origin{note}"))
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

    async def test_services(self, services: list[str]) -> tuple[list[ProbeResult], list[Evidence]]:
        """Run the allowed read-only tests on exactly these services (each service at most once)."""
        done: set[tuple[str, str]] = set()
        tests: list[ProbeResult] = []
        evidence: list[Evidence] = []
        for service in services:
            t, e = await self._run_tests([service], done)
            tests += t
            evidence += e
        return tests, evidence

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
        first_guess = result.candidates[0].service
        revisions: list[dict[str, Any]] = [
            {"round": 0, "step": "the model's first ranking", "top": first_guess, "ranking": [c.service for c in result.candidates], "evidence_added": [], "tests": [], "changed": False},
            {"round": 1, "step": "the evidence collected so far, weighed by explicit rules", "top": ranked[0].service if ranked else None, "ranking": [s.service for s in ranked[:MAX_HYPOTHESES]],
             "scores": {s.service: s.score for s in ranked[:MAX_HYPOTHESES]}, "evidence_added": [], "tests": [], "changed": bool(ranked) and ranked[0].service != first_guess,
             "reason": self._why(next((x for x in ranked if x.service == first_guess), None), ranked[0], []) if ranked and ranked[0].service != first_guess else None},
        ]
        while rounds < cfg.max_hypothesis_rounds:
            targets = [s.service for s in ranked[: 2 * rounds]]  # round 1: the top two, later rounds: the next ones
            before = ranked[0] if ranked else None
            new_tests, new_ev = await self._run_tests(targets, done)
            rounds += 1
            if not new_tests:  # nothing new could be learned: asking again would only repeat the same question
                revisions.append({"round": rounds, "step": "no further allowed test could add evidence", "top": before.service if before else None, "ranking": [s.service for s in ranked[:MAX_HYPOTHESES]], "evidence_added": [], "tests": [], "changed": False})
                break
            tests += new_tests
            all_evidence += new_ev
            ranked = self._rank(names, llm_conf, all_evidence, tests, affected, origins)
            moved = bool(before and ranked and ranked[0].service != before.service)
            revisions.append({
                "round": rounds, "step": "read-only tests, then re-weighing", "top": ranked[0].service if ranked else None, "ranking": [s.service for s in ranked[:MAX_HYPOTHESES]],
                "scores": {s.service: s.score for s in ranked[:MAX_HYPOTHESES]}, "evidence_added": [e.id for e in new_ev], "tests": [f"{t.test}:{t.service}" for t in new_tests],
                "changed": moved, "reason": self._why(before, ranked[0], [e.id for e in new_ev]) if moved and ranked else None,
            })
            if self._decisive(ranked):
                break

        inconclusive = not self._decisive(ranked)
        new_order = [s.service for s in ranked]
        changed = bool(new_order) and new_order[0] != first_guess
        # evidence quality of every hypothesis (independent sources, trust, freshness, contradictions); the model's confidence is not an input
        by_id = {e.id: e for e in all_evidence}
        direct_ids = direct_evidence_ids(all_evidence)
        reference = self._reference(incident)
        quality = {
            s.service: assess_quality(s.service, s.supporting, s.contradicting, s.missing, by_id, direct_ids, reference, cfg.quality_sufficient, cfg.quality_weak)
            for s in ranked[:MAX_HYPOTHESES]
        }
        gate: str | None = None
        if ranked and quality[ranked[0].service].verdict == "insufficient":
            gate = f"the evidence behind '{ranked[0].service}' is insufficient (quality {quality[ranked[0].service].score:.2f} < {cfg.quality_weak:.2f}; {quality[ranked[0].service].independent_sources} independent source(s))"
            inconclusive = True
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
                quality=quality[s.service].as_dict(),
            )
            for i, s in enumerate(ranked[:MAX_HYPOTHESES])
        ]
        verdict = self._verdict(ranked, first_guess, changed, inconclusive, tests)
        if gate:
            verdict += f"; INCONCLUSIVE by evidence quality: {gate}"
        report = HypothesisReport(
            hypotheses=assessments, tests=tests, rounds=rounds, ranking_changed=changed, inconclusive=inconclusive, verdict=verdict,
            initial_top=first_guess, final_top=new_order[0] if new_order else None, revisions=revisions, quality_gate=gate,
            change_reason=next((r.get("reason") for r in reversed(revisions) if r.get("changed") and r.get("reason")), None) if changed else None,
        )
        _dump_inputs(incident, names, llm_conf, all_evidence, tests, affected, origins, ranked)
        return Validation(report, all_evidence[len(evidence):], self._reranked(result, ranked, assessments))

    @staticmethod
    def _reference(incident: IncidentRecord):  # type: ignore[no-untyped-def]
        from datetime import datetime, timezone  # noqa: PLC0415

        try:
            return datetime.fromisoformat(incident.detected_at.replace("Z", "+00:00"))
        except ValueError:
            return datetime.now(timezone.utc)

    @staticmethod
    def _why(before: "_Scored | None", now: "_Scored", added: list[str]) -> str:
        """The reason a different hypothesis leads now, from the evidence itself."""
        parts = [f"'{now.service}' now leads with {len(now.supporting)} supporting evidence item(s)"]
        if added:
            parts.append(f"after new evidence {added[:4]}")
        if before is not None:
            parts.append(f"'{before.service}' was demoted ({len(before.contradicting)} contradicting finding(s)" + (f": {before.contradicting[0]}" if before.contradicting else "") + ")")
        return "; ".join(parts)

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
