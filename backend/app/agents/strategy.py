"""Intelligent recovery strategy selection. Deterministic and explainable: no model decides here.

A *strategy* is one complete candidate recovery plan (one or more steps). The Planning Agent's options become strategies; then

1. HARD ELIMINATION first. A strategy that breaks a policy can never win, however good its score:
   * ``policy``     : action/target not allowed, protected service, unknown container, target not among the root-cause candidates,
                      unacceptable risk, another recovery is working on the target, overlapping steps;
   * ``adaptive``   : the same action already failed verification on this incident and the diagnosis has not changed since;
   * ``simulation`` : the counterfactual simulation FAILED or the Safety Agent refused it for simulation.
2. A comparison SCORE (0-100) for the survivors from configurable weights (``systems/*.yaml: strategy:``). It is not a probability of success.
   Simulation outcome is the heaviest part; a plan that could not be simulated is neutral (neither rewarded nor punished) and says so.
3. The best survivor is selected. The selection is a proposal: the Safety Agent, human approval, ActionGate and the executor still decide,
   unchanged, and a simulation success never replaces them. If nothing survives, nothing runs automatically.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.agents.adaptive import RecoveryOutcome, learned_signal
from app.agents.risk import UNACCEPTABLE_AT, assess_risk
from app.agents.safety_agent import SafetyAgent
from app.memory.signature import extract_signature
from app.memory.store import MemoryStore
from app.schemas.incident import IncidentRecord, ProposedAction
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import build_dependency_graph, dependents_of

NOTE = "Scores compare alternatives that passed every hard safety rule. They are not probabilities of success."


REVERSIBILITY = {"rollback_config": 1.0, "rollback_deployment": 0.8, "restart": 0.4}  # how easily an action can be undone (a restart cannot)

class FailedAction(BaseModel):
    type: str
    target: str | None
    round: int
    cause: str = ""
    reason: str = ""
    simulated: str = ""


class StrategyScore(BaseModel):
    total: float
    parts: dict[str, float] = Field(description="Each criterion 0..1 (1 = best).")
    weighted: dict[str, float]
    notes: list[str] = Field(default_factory=list)


class Strategy(BaseModel):
    plan_id: str
    incident_id: str
    round: int = 1
    scope: str = "incident"
    fault_ids: list[str] = Field(default_factory=list)
    label: str
    steps: list[dict[str, Any]]
    source: str = ""
    target_services: list[str] = Field(default_factory=list)
    expected_impact: str = ""
    preconditions: list[str] = Field(default_factory=list)
    risk_level: str | None = None
    risk_points: int | None = None
    risk_factors: list[str] = Field(default_factory=list)
    affected_services: list[str] = Field(default_factory=list, description="Services that depend on a target and see the interruption.")
    required_permissions: list[str] = Field(default_factory=list)
    rollback: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    history: list[str] = Field(default_factory=list)
    simulation: dict[str, Any] | None = None
    simulated: str = "not_simulated"  # not_simulated | RECOVERED | PARTIALLY_RECOVERED | FAILED | INCONCLUSIVE | UNSUPPORTED | ...
    eliminated: bool = False
    elimination_kind: str | None = None  # policy | adaptive | simulation
    elimination_reasons: list[str] = Field(default_factory=list)
    history_net: float = 0.0
    learned_net: float = 0.0
    learned_used: int = 0
    learned_notes: list[str] = Field(default_factory=list, description="Verified outcomes of comparable earlier recoveries that shaped the score (or were ignored, and why).")
    cross: dict[str, Any] | None = Field(None, description="Cross-System Intelligence (Feature 12): what verified experience of OTHER systems said about this action, with every record's verdict.")
    cross_net: float = 0.0
    cross_used: int = 0
    cross_delta: float = Field(0.0, description="Points the transferred experience added to / took from the score (0 = it did not count).")
    score: StrategyScore | None = None
    rank: int | None = None
    status: str = "candidate"  # candidate | selected | alternative | eliminated
    real_outcome: dict[str, Any] | None = Field(None, description="What happened on the REAL system (separate from the simulation): verified / not verified.")


class StrategySet(BaseModel):
    set_id: str
    incident_id: str
    round: int
    scope: str = "incident"
    created_at: str = ""
    updated_at: str = ""
    cause: str = Field("", description="The diagnosis this was decided on (root-cause services).")
    strategies: list[Strategy] = Field(default_factory=list)
    selected_plan_id: str | None = None
    decision: str = "pending"  # selected | needs_attention | defer_to_safety
    rationale: str = ""
    adapted_from: list[str] = Field(default_factory=list, description="Earlier failed actions that shaped this selection.")
    weights: dict[str, float] = Field(default_factory=dict)
    note: str = NOTE
    notes: list[str] = Field(default_factory=list)
    ranking: list[str] = Field(default_factory=list, description="The diagnosis's candidate order this decision was made on.")
    basis: str = Field("", description="Fingerprint of the diagnosis and evidence this decision rests on; checked again before execution.")
    revision: int = 1
    changes: list[dict[str, Any]] = Field(default_factory=list, description="Previous vs new decision, with reasons (oldest first).")
    abstention: dict[str, Any] | None = Field(None, description="Why the system chose not to act, when it did.")
    cross_effect: dict[str, Any] | None = Field(None, description="Did transferred experience of other systems change which plan was selected? (compared with the same scores without it)")
    sim_mismatches: int = Field(0, description="Plans that recovered the sandbox but were verified NOT to recover the real system, in this incident.")


def _label(steps: list[dict[str, Any]]) -> str:
    return " -> ".join(f"{s['action']['type']} {s['action'].get('target')}" for s in steps) or "no action"


def _key(steps: list[dict[str, Any]]) -> tuple[tuple[str, str | None], ...]:
    return tuple((s["action"]["type"], s["action"].get("target")) for s in steps)


class StrategySelector:
    def __init__(self, system: SystemConfig, memory: MemoryStore | None = None, cross: Any = None) -> None:
        self._cross = cross  # CrossSystemEngine | None: verified experience of other systems (advice only)
        self._evidence_dicts: list[dict[str, Any]] = []
        self.system = system
        self.cfg = system.strategy
        self._memory = memory
        self._graph = build_dependency_graph(system)
        self._by_container = {s.container: s for s in system.services if s.container}
        self._slo_breached: dict[str, list[str]] = {}
        self._learned: list[RecoveryOutcome] = []
        self._sim_distrust = False

    # --- building --------------------------------------------------------------------------------------------------

    def build(
        self, incident: IncidentRecord, candidates: list[tuple[list[dict[str, Any]], str]], evidence: list[Any], *, round_: int, scope: str, set_id: str, now: str,
        failed: list[FailedAction] | None = None, busy: frozenset[str] = frozenset(), attempts_used: int = 0, learned: list[RecoveryOutcome] | None = None,
    ) -> StrategySet:
        """``candidates``: (steps as PlanStep dumps, where it came from), the planner's first choice first."""
        failed = failed or []
        self._evidence_dicts = [e.model_dump() if hasattr(e, "model_dump") else e for e in evidence]
        self._learned = [o for o in (learned or []) if o.system_id == self.system.system_id and o.incident_id != incident.incident_id]  # this incident's own rounds are handled by the adaptive elimination
        mismatches = sum(1 for f in failed if f.simulated == "RECOVERED")  # the sandbox said "recovered", the real system said no
        self._sim_distrust = mismatches >= 1
        self._slo_breached = {e.service: [x for x in e.refers_to if x != e.service] for e in evidence if getattr(e, "id", "").endswith(":slo")}  # service -> dependencies it inherits from
        cause = ",".join(sorted({c.service for c in incident.root_cause_candidates} | {f.root_cause for f in incident.faults}))
        sset = StrategySet(set_id=set_id, incident_id=incident.incident_id, round=round_, scope=scope, created_at=now, updated_at=now, cause=cause,
                           weights=self.cfg.weights.model_dump(), sim_mismatches=mismatches, ranking=[c.service for c in incident.root_cause_candidates])
        seen: set[tuple[tuple[str, str | None], ...]] = set()
        matches = self._matches(incident, evidence)
        for steps, source in candidates:
            if not steps or _key(steps) in seen or any(s["action"]["type"] == "no_action" for s in steps):
                continue
            seen.add(_key(steps))
            if len(sset.strategies) >= self.cfg.max_strategies:
                break
            sset.strategies.append(self._strategy(incident, steps, source, f"P{len(sset.strategies) + 1}", round_, scope, matches, failed, busy, attempts_used, cause))
        sset.adapted_from = [f"{f.type} {f.target} (round {f.round}): {f.reason or 'did not fix it'}" for f in failed]
        self.choose(sset, incident)
        return sset

    def _matches(self, incident: IncidentRecord, evidence: list[Any]) -> list[Any]:
        if self._memory is None:
            return []
        try:
            dumps = [e.model_dump() if hasattr(e, "model_dump") else e for e in evidence]
            signature = extract_signature(incident.affected_services, [e for e in dumps if e.get("kind") not in ("memory", "probe")])
            return [m for m in self._memory.search(self.system.system_id, signature, k=3, exclude=incident.incident_id) if m.similarity >= self.cfg.history_min_similarity]
        except Exception:  # noqa: BLE001 - memory is optional
            return []

    def _strategy(self, incident: IncidentRecord, steps: list[dict[str, Any]], source: str, plan_id: str, round_: int, scope: str, matches: list[Any],
                  failed: list[FailedAction], busy: frozenset[str], used: int, cause: str) -> Strategy:
        policy = self.system.safety
        st = Strategy(plan_id=plan_id, incident_id=incident.incident_id, round=round_, scope=scope, label=_label(steps), steps=steps, source=source,
                      fault_ids=sorted({f for s in steps for f in s.get("fault_ids", [])}))
        reasons: dict[str, list[str]] = {"policy": [], "adaptive": [], "simulation": []}
        candidates = {c.service for c in incident.root_cause_candidates} | {f.root_cause for f in incident.faults}
        points = 0
        level_rank = {"low": 0, "medium": 1, "high": 2, "unacceptable": 3}
        worst = "low"
        affected: set[str] = set()
        for step in steps:
            action = ProposedAction.model_validate(step["action"])
            service = self._by_container.get(action.target or "")
            where = f"{action.type} {action.target}"
            if service is None:
                reasons["policy"].append(f"{where}: '{action.target}' is not a container of this system")
                continue
            st.target_services.append(service.id)
            if action.type not in policy.allowed_action_types or action.type not in service.allowed_actions:
                reasons["policy"].append(f"{where}: this action is not allowed for '{service.id}'")
            if service.id in policy.protected_services:
                reasons["policy"].append(f"{where}: '{service.id}' is a protected service")
            if policy.require_target_in_candidates and service.id not in candidates:
                reasons["policy"].append(f"{where}: '{service.id}' is not a root-cause candidate")
            if (action.target or "") in busy:
                reasons["policy"].append(f"{where}: another recovery is working on '{action.target}' right now")
            prior = next((f for f in failed if (f.type, f.target) == (action.type, action.target)), None)
            if prior is not None and prior.cause == cause:
                reasons["adaptive"].append(f"{where} already failed in round {prior.round} ({prior.reason or 'verification failed'}) and the diagnosis has not changed: not repeated without new evidence")
            elif prior is not None:
                st.preconditions.append(f"{where} failed in round {prior.round}, but the diagnosis changed since ({prior.cause or '?'} -> {cause}): allowed again")
            view = incident.model_copy(update={"proposed_action": action})
            risk = assess_risk(self.system, view, used)
            if risk is None:
                reasons["policy"].append(f"{where}: no risk assessment possible")
                continue
            points += risk.points
            if level_rank[risk.level] > level_rank[worst]:
                worst = risk.level
            if risk.level == "unacceptable":
                reasons["policy"].append(f"{where}: unacceptable risk ({'; '.join(f.detail for f in risk.factors if f.name == 'policy_violation')})")
            if risk.needs_approval and "human approval" not in st.required_permissions:
                st.required_permissions.append("human approval")
            st.risk_factors += [f"{f.name} (+{f.points}): {f.detail}" for f in risk.factors if f.points]
            st.expected_impact = (st.expected_impact + "; " if st.expected_impact else "") + risk.expected_impact
            affected |= dependents_of(self._graph, service.id)
            st.preconditions.append(f"{action.target} is a managed container the executor allow-list contains (checked by Safety before the real action)")
            st.required_permissions.append(f"safety review of '{where}'")
            if action.type == "rollback_config":
                st.rollback = "the configuration can be set again (reversible)"
            elif action.type == "rollback_deployment":
                st.rollback = "the release that was active before can be deployed again (reversible)"
        st.risk_level, st.risk_points, st.affected_services = worst, points, sorted(affected - set(st.target_services))
        st.required_permissions = list(dict.fromkeys(st.required_permissions))
        st.evidence_ids = sorted({e for c in incident.root_cause_candidates if c.service in st.target_services for e in c.evidence_ids} |
                                 {e for f in incident.faults if f.root_cause in st.target_services for e in f.evidence_ids})
        # structural checks of the plan as a whole (overlap, protected...) by the Safety Agent's own plan review
        try:
            _, real = SafetyAgent(self.system, None).review_plan(steps, busy)  # type: ignore[arg-type]
            for c in real.checks:
                if not c.passed and c.detail not in reasons["policy"]:
                    reasons["policy"].append(c.detail)
        except Exception:  # noqa: BLE001
            pass
        self._history(st, steps, matches, cause)
        if self._learned:
            lr = learned_signal(self._learned, steps, set(cause.split(",")) - {""}, set(incident.affected_services), self.cfg.history_min_similarity, self.cfg.adaptive.learning_prior)
            st.learned_net, st.learned_used, st.learned_notes = lr.net, lr.used, lr.notes + [f"ignored: {i}" for i in lr.ignored[:4]]
        if self._cross is not None and not any(reasons.values()):  # an eliminated plan is never helped by anybody's experience
            try:
                cs = self._cross.signal(self.system, self._graph, incident, self._evidence_dicts, st)
                if cs.enabled:
                    st.cross, st.cross_net, st.cross_used = cs.model_dump(), cs.net, cs.used
            except Exception:  # noqa: BLE001 - advice only: trouble with other systems' experience never blocks or changes a decision
                import logging

                logging.getLogger(__name__).exception("cross-system signal failed; the comparison stands without it")
        for kind in ("policy", "adaptive", "simulation"):
            if reasons[kind]:
                st.eliminated, st.elimination_kind = True, st.elimination_kind or kind
                st.elimination_reasons += reasons[kind]
        if st.eliminated:
            st.status = "eliminated"
        return st

    def _history(self, st: Strategy, steps: list[dict[str, Any]], matches: list[Any], cause: str) -> None:
        net = 0.0
        for m in matches:
            past_cause = m.record.confirmed_root_cause or m.record.predicted_root_cause
            if past_cause is not None and past_cause not in cause.split(","):
                st.history.append(f"{m.record.incident_id}: similar ({m.similarity:.2f}) but its root cause was '{past_cause}', not comparable: ignored")
                continue
            diff = {k: v for k, v in m.only_in_current.items() if v} | {f"past-only {k}": v for k, v in m.only_in_past.items() if v}
            weight = m.similarity * (1.0 if m.record.confirmed_root_cause else 0.5)  # unverified history counts half
            for step in steps:
                for a in m.record.actions:
                    if (a.type, a.target) == (step["action"]["type"], step["action"].get("target")):
                        sign = 1 if a.result == "success" else -1
                        net += sign * weight / max(1, len(steps))
                        st.history.append(f"{a.type} {a.target} {a.result} in {m.record.incident_id} (similarity {m.similarity:.2f}{', unconfirmed' if not m.record.confirmed_root_cause else ''}"
                                          + (f"; differences: {diff}" if diff else "") + "): a hint only, never a safety approval")
        st.history_net = max(-1.0, min(1.0, net))

    # --- simulation ------------------------------------------------------------------------------------------------

    def apply_simulation(self, sset: StrategySet, report: Any, incident: IncidentRecord, now: str) -> None:
        """Fold the simulator's measurements into the strategies and rank again. What was simulated is kept apart from what happens for real."""
        by_key = {_key(p.steps): p for p in report.plans}
        for st in sset.strategies:
            p = by_key.get(_key(st.steps))
            if p is None:
                continue
            st.simulation = {"simulation_id": report.simulation_id, "plan_id": p.plan_id, "status": p.status, "summary": p.summary, "recovery_time_s": p.recovery_time_s,
                             "error_rate_after": p.after.error_rate if p.after else None, "side_effects": list(p.side_effects), "interrupted": list(p.affected_services),
                             "safety_for_simulation": p.safety.approved if p.safety else None}
            st.simulated = p.status
            if p.status in ("FAILED", "REJECTED") and not st.eliminated:
                st.eliminated, st.elimination_kind, st.status = True, "simulation", "eliminated"
                st.elimination_reasons.append(f"simulation: {p.status.lower()} ({p.summary or 'no detail'})")
        sset.updated_at = now
        self.choose(sset, incident)

    # --- scoring and choice ----------------------------------------------------------------------------------------

    def _score(self, st: Strategy, incident: IncidentRecord) -> StrategyScore:
        w = self.cfg.weights.model_dump()
        notes: list[str] = []
        sim = {"RECOVERED": 1.0, "PARTIALLY_RECOVERED": 0.4}.get(st.simulated)
        if sim is not None and self._sim_distrust:
            sim = None  # a simulated success was already contradicted by the real system in this incident: it earns no credit
            notes.append("simulation: " + st.simulated.lower().replace("_", " ") + " but an earlier simulated success did not hold on the real system - no credit")
        if sim is None:
            sim = 0.5
            notes.append("simulation: " + ("not simulated" if st.simulated == "not_simulated" else st.simulated.lower().replace("_", " ")) + " - neutral, not a success")
        time_s = (st.simulation or {}).get("recovery_time_s")
        limit = (self.system.simulation.recovery_timeout_s if self.system.simulation else 30.0)
        if time_s is None:
            rt = 0.5
            notes.append("recovery time not measured - neutral")
        else:
            rt = max(0.0, 1 - time_s / limit)
        top = {c.service: c for c in incident.root_cause_candidates}
        order = [c.service for c in incident.root_cause_candidates]
        quality = [0.5 * min(1.0, len(top[s].evidence_ids) / 4) + (0.5 if order and order[0] == s else 0.25) for s in st.target_services if s in top]
        ev = (sum(quality) / len(quality)) if quality else 0.0
        if incident.diagnosis_inconclusive:
            ev *= 0.5
            notes.append("diagnosis is inconclusive: evidence counts half")
        health = sum(1 for s in st.target_services if s in incident.affected_services or s in top) / max(1, len(st.target_services))
        slo_hit = self._slo_relevance(st)
        parts = {
            "simulation": sim,
            "risk": max(0.0, 1 - (st.risk_points or 0) / (UNACCEPTABLE_AT * max(1, len(st.steps)))),
            "blast_radius": 1 / (1 + len(st.affected_services)),
            "evidence": max(0.0, min(1.0, ev)),
            "history": 0.5 + 0.5 * st.history_net,
            "health": health,
            "recovery_time": rt,
            "reversibility": sum(REVERSIBILITY.get(s["action"]["type"], 0.4) for s in st.steps) / max(1, len(st.steps)),
        }
        if st.learned_used:
            parts["learned"] = 0.5 + 0.5 * st.learned_net
            notes.append(f"learned from {st.learned_used} verified comparable outcome(s): net {st.learned_net:+.2f} (a hint, shrunk towards neutral)")
        else:
            w = {k: v for k, v in w.items() if k != "learned"}  # no comparable verified outcome: the criterion does not exist (older scores are unchanged)
        if st.cross_used:
            parts["cross"] = 0.5 + 0.5 * st.cross_net
            notes.append(f"experience of other systems: {st.cross['successes']} verified success(es), {st.cross['against']} verified failure(s) after the negative-transfer checks: net {st.cross_net:+.2f} (a small capped hint, never a safety approval)")
        else:
            w = {k: v for k, v in w.items() if k != "cross"}  # no transferable experience: the criterion does not exist (every older score is unchanged)
        if slo_hit is not None:
            parts["slo"] = slo_hit
            notes.append(f"SLO: {'the target is (or serves) a service that misses its objectives' if slo_hit >= 0.5 else 'the target is not involved in an SLO breach'}")
        else:
            w = {k: v for k, v in w.items() if k != "slo"}  # no SLO evidence: the criterion does not exist (scores of systems without SLOs are unchanged)
        total_w = sum(w.values()) or 1.0
        weighted = {k: round(parts[k] * w[k] / total_w * 100, 2) for k in parts}
        st.cross_delta = round(weighted["cross"] - 0.5 * w["cross"] / total_w * 100, 2) if "cross" in parts else 0.0
        return StrategyScore(total=round(sum(weighted.values()), 1), parts={k: round(v, 3) for k, v in parts.items()}, weighted=weighted, notes=notes)

    def _slo_relevance(self, st: Strategy) -> float | None:
        """1.0 when the action's target IS in an SLO breach (it is the cause), 0.6 when a service that depends on it breaches (it may be the source), 0 otherwise.
        None when no SLO evidence exists."""
        if not self._slo_breached:
            return None
        values = []
        for target in st.target_services:
            if target in self._slo_breached:
                values.append(0.6 if self._slo_breached[target] else 1.0)  # a breach inherited from a dependency says the cause is elsewhere
            elif any(target in inherited for inherited in self._slo_breached.values()):
                values.append(0.9)  # somebody downstream suffers from this service
            else:
                values.append(0.0)
        return sum(values) / max(1, len(values))

    def choose(self, sset: StrategySet, incident: IncidentRecord) -> None:
        for st in sset.strategies:
            st.rank, st.score = None, None
            if st.eliminated:
                st.status = "eliminated"
        alive = [s for s in sset.strategies if not s.eliminated]
        for s in alive:
            s.score = self._score(s, incident)
        alive.sort(key=lambda s: (-(s.score.total if s.score else 0), s.risk_points or 0, s.plan_id))
        if any(s.cross_delta for s in alive):
            plain = sorted(alive, key=lambda s: (-((s.score.total if s.score else 0) - s.cross_delta), s.risk_points or 0, s.plan_id))
            sset.cross_effect = {"changed_selection": plain[0].plan_id != alive[0].plan_id, "selected_without_other_systems": plain[0].plan_id,
                                 "note": "compared with the same scores without the experience of other systems"}
        else:
            sset.cross_effect = None
        for n, s in enumerate(alive, 1):
            s.rank, s.status = n, "alternative"
        if alive:
            best = alive[0]
            best.status = "selected"
            sset.selected_plan_id, sset.decision = best.plan_id, "selected"
            others = "; ".join(f"{s.plan_id} {s.label}: {s.score.total if s.score else '-'} ({s.simulated})" for s in alive[1:])
            gone = "; ".join(f"{s.plan_id} {s.label}: " + " | ".join(s.elimination_reasons)[:160] for s in sset.strategies if s.eliminated)
            sset.rationale = (f"{best.plan_id} ({best.label}) scores {best.score.total if best.score else '-'} of 100, risk {best.risk_level}, simulation: {best.simulated}."
                              + (f" Compared with {others}." if others else "") + (f" Eliminated: {gone}." if gone else "") + " " + NOTE)
        else:
            sset.selected_plan_id = None
            kinds = {s.elimination_kind for s in sset.strategies if s.eliminated}
            # a policy elimination is left to the Safety Agent to refuse (and record); running out of adaptive/simulation options is NEEDS_ATTENTION
            sset.decision = "needs_attention" if kinds and "policy" not in kinds else "defer_to_safety"
            sset.rationale = ("no strategy is left: " + "; ".join(f"{s.plan_id} {s.label}: " + " | ".join(s.elimination_reasons)[:200] for s in sset.strategies)
                              if sset.strategies else "the planner proposed no acting strategy") + ". No automatic action."


def failed_actions_from(sets: list[StrategySet]) -> list[FailedAction]:
    out: list[FailedAction] = []
    for s in sets:
        for st in s.strategies:
            if st.real_outcome and st.real_outcome.get("verified") is False:
                for step in st.steps:
                    out.append(FailedAction(type=step["action"]["type"], target=step["action"].get("target"), round=s.round, cause=s.cause, reason=str(st.real_outcome.get("summary", ""))[:160],
                                        simulated=str(st.real_outcome.get("simulated_as", ""))))
    return out
