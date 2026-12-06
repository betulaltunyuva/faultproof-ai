"""Orchestrator side of the intelligent strategy selection (single fault and multi fault).

    planning --> [strategies built, hard-eliminated, scored, ranked] --> simulation --> [simulation measurements fold into the ranking]
        --> safety / approval / recovery / verification (all unchanged and still authoritative) --> [real outcome recorded, apart from the simulation]
        --> failed verification: retry gate -> new diagnosis -> new strategies (an action that failed is not repeated without a changed diagnosis)
        --> nothing safe left: NEEDS_ATTENTION

Nothing here executes anything or approves anything. The selection only decides which proposal the unchanged pipeline reviews next.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from app.agents.adaptive import DecisionChange, basis_of, build_outcomes, compare_sets, evaluate_abstention
from app.agents.strategy import StrategySelector, StrategySet
from app.schemas.analysis import PlanStep
from app.schemas.incident import ProposedAction
from app.simulation.candidates import multi_fault_candidates


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def set_id(incident_id: str, round_: int, scope: str) -> str:
    return f"STR-{incident_id[4:]}-R{round_}-{scope}"


class StrategyMixin:
    # provided by Orchestrator: _repo, _strategies, _outcomes, _dur, _memory, _busy_targets, _security, _approvals

    def _learned(self, system: Any) -> list[Any]:
        """Verified outcomes of earlier recoveries of THIS system (trusted ones only). Trouble reading them never blocks a decision."""
        if not system.strategy.adaptive.enabled or getattr(self, "_outcomes", None) is None:
            return []
        try:
            return self._outcomes.trusted_for_system(system.system_id)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return []

    def _finalize_set(self, incident: Any, system: Any, sset: StrategySet, failed: list[Any]) -> None:
        """Adaptive layer on a freshly built comparison: basis, previous-vs-new decision, and the 'do not act' check. Nothing here executes or approves anything."""
        cfg = system.strategy.adaptive
        sset.basis = basis_of(incident)
        if not cfg.enabled:
            return
        try:
            earlier = [s for s in self._strategies.for_incident(incident.incident_id) if s.scope == sset.scope]  # type: ignore[attr-defined]
            same = next((s for s in earlier if s.set_id == sset.set_id), None)
            prev = same or (max(earlier, key=lambda s: (s.round, s.updated_at)) if earlier else None)
            sset.revision = (same.revision + 1) if same else 1
            sset.changes = list(prev.changes) if prev else []
            unresolved = len(self._dur.unresolved_actions(incident.incident_id))  # type: ignore[attr-defined]
            abstention = evaluate_abstention(cfg, incident, sset, failed, unresolved_actions=unresolved, approvals_available=self._approvals is not None)
            if abstention.abstain:
                sset.abstention = abstention.model_dump()
                sset.selected_plan_id, sset.decision = None, "needs_attention"
                for st in sset.strategies:
                    if st.status == "selected":
                        st.status = "alternative"
                sset.rationale = ("the system chose not to act automatically: " + "; ".join(f"{r.code}: {r.detail}" for r in abstention.reasons))[:600] + " No automatic action."
            change = compare_sets(prev, sset, _now())
            sset.changes.append(change.model_dump())
        except Exception:  # noqa: BLE001 - the adaptive layer is advice and bookkeeping; a bug in it must never block or approve anything
            import logging

            logging.getLogger(__name__).exception("%s: adaptive layer failed; the comparison stands as it was", incident.incident_id)

    def plan_staleness(self, incident_id: str, round_: int, scope: str) -> str | None:
        """Is the plan about to be executed still the one decided on the CURRENT diagnosis? None = yes (or nothing to compare with)."""
        store = getattr(self, "_strategies", None)
        if store is None:
            return None
        sset = store.get(set_id(incident_id, round_, scope))
        incident = self._repo.get(incident_id)  # type: ignore[attr-defined]
        if sset is None or not sset.basis or incident is None:
            return None
        now = basis_of(incident)
        if now != sset.basis:
            return f"the plan was decided for diagnosis basis {sset.basis}, the incident now stands on {now}: the plan is stale and is not executed"
        return None

    def learn_from_run(self, incident_id: str, system: Any) -> int:
        """Write the verified outcome records of this incident (idempotent). Only trusted ones will ever feed the decision engine."""
        if not system.strategy.adaptive.enabled or getattr(self, "_outcomes", None) is None:
            return 0
        incident = self._repo.get(incident_id)  # type: ignore[attr-defined]
        if incident is None:
            return 0
        unresolved = {f"{a.action_type}:{a.target}": a.status for a in self._dur.unresolved_actions(incident_id)}  # type: ignore[attr-defined]
        outcomes = build_outcomes(system, incident, self._repo.list_decisions(incident_id), self._strategies.for_incident(incident_id), unresolved, _now())  # type: ignore[attr-defined]
        for o in outcomes:
            self._outcomes.save(o)  # type: ignore[attr-defined]
        cross = getattr(self, "_cross", None)
        if cross is not None and system.cross_system.enabled:
            try:  # transferable experience + the real result of what transferred experience did here; never affects the incident
                diag = next((d for d in reversed(self._repo.list_decisions(incident_id)) if d.agent == "diagnosis" and d.status == "ok"), None)  # type: ignore[attr-defined]
                evidence = [e for e in ((diag.input_summary.get("evidence") if diag else None) or []) if e.get("kind") not in ("memory", "probe")]
                from app.tools.dependency_graph import build_dependency_graph

                cross.record_outcomes(system, incident, evidence, self._strategies.for_incident(incident_id), outcomes, build_dependency_graph(system))  # type: ignore[attr-defined]
                cross.finalize(incident_id, outcomes)
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).exception("%s: could not record cross-system experience", incident_id)
        return len(outcomes)

    def _selector(self, system: Any) -> StrategySelector | None:
        if not system.strategy.enabled or getattr(self, "_strategies", None) is None:
            return None
        return StrategySelector(system, self._memory, getattr(self, "_cross", None))  # type: ignore[attr-defined]

    def _record_cross(self, incident: Any, system: Any, sset: StrategySet) -> None:
        """Keep what transferred experience did to this decision (feedback). Bookkeeping only: a failure here never touches the decision."""
        cross = getattr(self, "_cross", None)
        if cross is None or not system.cross_system.enabled:
            return
        try:
            cross.record_selection(system, incident, sset)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).exception("%s: could not record cross-system feedback", incident.incident_id)

    def _log_selection(self, incident_id: str, sset: StrategySet) -> None:
        chosen = next((s for s in sset.strategies if s.plan_id == sset.selected_plan_id), None)
        self._security.record(  # type: ignore[attr-defined]
            attack_type="strategy_selection", untrusted_source="planner options", agent="planning", control="strategy_selector", decision="allowed" if chosen else "blocked",
            incident_id=incident_id, blocked_action=None if chosen else "no automatic action", outcome=sset.rationale[:280],
        )

    def choose_single(self, state: dict[str, Any], incident: Any, system: Any, evidence: list[Any], options: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], StrategySet | None]:
        """Rank the planner's options. Returns (options to continue with, the strategy set). Options that were eliminated are dropped."""
        selector = self._selector(system)
        if selector is None:
            return options, None
        round_ = state.get("round", 1)
        candidates = []
        for n, o in enumerate(options):
            if o.get("type") == "no_action":
                continue
            step = PlanStep(step_id="S1", fault_ids=["F1"], action=ProposedAction(type=o["type"], target=o.get("target")), rationale=str(o.get("rationale", ""))).model_dump()
            candidates.append(([step], "the planner's first choice" if n == 0 else "an alternative the planner listed"))
        sset = selector.build(
            incident, candidates, evidence, round_=round_, scope="incident", set_id=set_id(incident.incident_id, round_, "incident"), now=_now(),
            failed=self._strategies.failed_actions(incident.incident_id), busy=frozenset(self._busy_targets),  # type: ignore[attr-defined]
            attempts_used=self._repo.count_decisions(incident.incident_id, "recovery"),  # type: ignore[attr-defined]
            learned=self._learned(system),
        )
        self._finalize_set(incident, system, sset, self._strategies.failed_actions(incident.incident_id))  # type: ignore[attr-defined]
        self._strategies.save(sset)  # type: ignore[attr-defined]
        self._record_cross(incident, system, sset)
        self._log_selection(incident.incident_id, sset)
        if sset.decision != "selected":
            return options, sset  # caller decides: needs_attention stops, defer_to_safety hands the original proposal to the Safety Agent
        alive = {(st.steps[0]["action"]["type"], st.steps[0]["action"].get("target")): st for st in sset.strategies if not st.eliminated}
        ordered = sorted((o for o in options if (o["type"], o.get("target")) in alive), key=lambda o: alive[(o["type"], o.get("target"))].rank or 99)
        for o in ordered:
            st = alive[(o["type"], o.get("target"))]
            o["strategy"] = {"plan_id": st.plan_id, "rank": st.rank, "score": st.score.total if st.score else None, "risk": st.risk_level}
        return ordered, sset

    def choose_multi(self, state: dict[str, Any], incident: Any, system: Any, evidence: list[Any], steps: list[PlanStep]) -> tuple[list[PlanStep], StrategySet | None]:
        selector = self._selector(system)
        if selector is None or not steps:
            return steps, None
        round_ = state.get("round", 1)
        plans = multi_fault_candidates(steps, system.strategy.max_strategies)
        sset = selector.build(
            incident, [(p.steps, p.source) for p in plans], evidence, round_=round_, scope="plan", set_id=set_id(incident.incident_id, round_, "plan"), now=_now(),
            failed=self._strategies.failed_actions(incident.incident_id), busy=frozenset(self._busy_targets),  # type: ignore[attr-defined]
            attempts_used=self._repo.count_decisions(incident.incident_id, "recovery"),  # type: ignore[attr-defined]
            learned=self._learned(system),
        )
        self._finalize_set(incident, system, sset, self._strategies.failed_actions(incident.incident_id))  # type: ignore[attr-defined]
        self._strategies.save(sset)  # type: ignore[attr-defined]
        self._record_cross(incident, system, sset)
        self._log_selection(incident.incident_id, sset)
        if sset.decision != "selected":
            return steps, sset
        chosen = next(s for s in sset.strategies if s.plan_id == sset.selected_plan_id)
        return [PlanStep.model_validate(s) for s in chosen.steps], sset

    def fold_simulation(self, state: dict[str, Any], incident: Any, system: Any, report: Any, scope: str) -> StrategySet | None:
        """Simulation measurements change the ranking. A plan is applied only if its own simulation recovered the sandbox (existing rule);
        among those the comparison score decides. Returns the updated set."""
        selector = self._selector(system)
        sset = self._strategies.get(set_id(incident.incident_id, state.get("round", 1), scope)) if selector else None  # type: ignore[attr-defined]
        if selector is None or sset is None:
            return None
        before = next((x for x in sset.strategies if x.plan_id == sset.selected_plan_id), None)
        selector.apply_simulation(sset, report, incident, _now())
        if report.decision == "apply_selected":
            recovered = [s for s in sset.strategies if not s.eliminated and s.simulated == "RECOVERED"]
            if recovered:
                best = min(recovered, key=lambda s: s.rank or 99)
                for s in sset.strategies:
                    if not s.eliminated:
                        s.status = "selected" if s is best else "alternative"
                sset.selected_plan_id, sset.decision = best.plan_id, "selected"
                sim_plan = next((p for p in report.plans if tuple((x["action"]["type"], x["action"].get("target")) for x in p.steps) == tuple((x["action"]["type"], x["action"].get("target")) for x in best.steps)), None)
                if sim_plan is not None and sim_plan.plan_id != report.selected_plan_id:
                    report.rationale += f" The strategy comparison prefers {sim_plan.plan_id} ({best.label}) among the plans that recovered the sandbox."
                    report.selected_plan_id = sim_plan.plan_id
        elif report.decision == "stop_automatic":
            sset.selected_plan_id, sset.decision = None, "needs_attention"
            for s in sset.strategies:
                if s.status == "selected":
                    s.status = "alternative"
            sset.rationale = "no simulated plan recovered the sandbox: " + report.rationale[:240]
        after = next((x for x in sset.strategies if x.plan_id == sset.selected_plan_id), None)
        if (before.label if before else None) != (after.label if after else None):
            sset.changes.append(DecisionChange(at=_now(), round=sset.round, kind="simulation_changed", from_plan=before.label if before else None, to_plan=after.label if after else None,
                                               reasons=["the simulation measured the alternatives (a simulated result is not a real one): " + (report.rationale or "")[:160]]).model_dump())
        self._strategies.save(sset)  # type: ignore[attr-defined]
        return sset

    def record_real_outcome(self, incident_id: str, round_: int, actions: set[tuple[str, str | None]], verified: bool, summary: str, scope: str | None = None) -> None:
        if getattr(self, "_strategies", None) is not None:
            self._strategies.record_outcome(incident_id, round_, actions, verified, summary, _now(), scope)  # type: ignore[attr-defined]

    def strategy_context(self, incident_id: str, round_: int) -> dict[str, Any] | None:
        """What a person approving the action should see: why it was chosen, the alternatives, the simulation, the side effects."""
        if getattr(self, "_strategies", None) is None:
            return None
        sets = [s for s in self._strategies.for_incident(incident_id) if s.round == round_]  # type: ignore[attr-defined]
        if not sets:
            return None
        out = []
        for sset in sets:
            out.append({
                "rationale": sset.rationale, "selected": sset.selected_plan_id, "note": sset.note,
                "alternatives": [
                    {"plan_id": s.plan_id, "label": s.label, "status": s.status, "score": s.score.total if s.score else None, "risk": s.risk_level, "simulated": s.simulated,
                     "eliminated_because": s.elimination_reasons[:3], "side_effects": (s.simulation or {}).get("side_effects", []), "interrupts": s.affected_services}
                    for s in sset.strategies
                ],
            })
        return {"sets": out}
