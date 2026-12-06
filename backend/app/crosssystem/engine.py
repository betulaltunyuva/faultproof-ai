"""Cross-System Intelligence engine: records transferable experience, finds comparable experience of other systems, protects against negative transfer,
and keeps the feedback of what the transferred experience did. Deterministic; no model text is ever used.

The result is only ever a small, capped addition to the strategy comparison score. It cannot approve, execute, eliminate or relax anything: the target system's own
Safety Agent, allow-lists, simulation, human approval and verification decide, exactly as if no other system existed.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from app.crosssystem.profile import FailureProfile, build_profile
from app.crosssystem.similarity import compare
from app.crosssystem.store import TransferRecord, TransferStore
from app.crosssystem.transfer import Verdict, assess, sharing_problem
from app.schemas.system import SystemConfig

log = logging.getLogger(__name__)
NOTE = "Experience of other systems is a small hint for comparing alternatives. It is never a safety approval and never replaces this system's own evidence, Safety Agent, approval or verification."


class CrossSignal(BaseModel):
    enabled: bool = False
    net: float = 0.0
    used: int = 0
    successes: int = 0
    against: int = 0
    verdicts: list[Verdict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    hints: list[dict[str, Any]] = Field(default_factory=list)
    reason: str = ""


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CrossSystemEngine:
    def __init__(self, store: TransferStore, registry: Any, outcomes: Any, repo: Any, clock: Any = _now) -> None:
        self.store, self.registry, self.outcomes, self.repo, self._clock = store, registry, outcomes, repo, clock

    # --- provenance -----------------------------------------------------------------------------------------------------

    def check_provenance(self, rec: TransferRecord, cache: dict[str, Any] | None = None) -> str | None:
        """The record must still rest on a real, verified outcome of a real incident of the stated system. Anything invented or since withdrawn fails."""
        cache = cache if cache is not None else {}
        try:
            outs = cache.get(rec.source_incident)
            if outs is None:
                outs = cache[rec.source_incident] = self.outcomes.for_incident(rec.source_incident)
            out = next((o for o in outs if o.outcome_id == rec.source_outcome), None)
            if out is None:
                return "the source outcome does not exist (any more)"
            if not out.trusted or out.result != rec.result:
                return "the source outcome is not (or no longer) verified with this result"
            inc = self.repo.get(rec.source_incident)
            if inc is None:
                return "the source incident does not exist (any more)"
            if inc.system_id != rec.source_system or out.system_id != rec.source_system:
                return "the source incident belongs to another system than stated"
        except Exception as exc:  # noqa: BLE001 - when provenance cannot be checked, the experience is not used
            return f"provenance could not be checked ({type(exc).__name__})"
        return None

    def revalidate_all(self) -> dict[str, int]:
        """Re-evaluate every derived record against its source (a deleted or no longer trusted source invalidates it; a restored one is valid again)."""
        cache: dict[str, Any] = {}
        changed = invalid = 0
        for rec in self.store.records(include_invalid=True, limit=5000):
            problem = self.check_provenance(rec, cache)
            if (problem is None) != rec.valid:
                self.store.set_validity(rec.record_id, problem is None, problem)
                changed += 1
            invalid += problem is not None
        return {"changed": changed, "invalid": invalid}

    # --- recording ------------------------------------------------------------------------------------------------------

    def record_outcomes(self, system: SystemConfig, incident: Any, evidence: list[dict[str, Any]], sets: list[Any], outcomes: list[Any], graph: Any) -> int:
        """Make the VERIFIED outcomes of this incident transferable (abstract features + provenance). Only when this system has cross-system intelligence on."""
        if not system.cross_system.enabled:
            return 0
        to_service = {s.container: s.id for s in system.services if s.container}
        cache: dict[str, Any] = {}
        n = 0
        for o in outcomes:
            if not o.trusted or o.result not in ("success", "failure") or not o.actions:
                continue
            a = o.actions[0]
            service = to_service.get(str(a.get("target")))
            sset = next((s for s in sets if s.round == o.round and o.selected_plan_id and any(st.plan_id == o.selected_plan_id for st in s.strategies)), None)
            st = next((x for x in sset.strategies if x.plan_id == o.selected_plan_id), None) if sset else None
            if service is None or st is None:
                continue
            profile = build_profile(system, graph, action_type=str(a.get("type")), service_id=service, affected=list(o.state_before.get("affected_services", incident.affected_services)),
                                    evidence=evidence, risk_factors=st.risk_factors, risk_level=st.risk_level, inconclusive=bool(getattr(incident, "diagnosis_inconclusive", False)))
            if profile is None:
                continue
            rec = TransferRecord(record_id=f"TRF-{o.outcome_id}", source_incident=o.incident_id, source_outcome=o.outcome_id, source_system=o.system_id, action_type=profile.action_type,
                                 result=o.result, failure_category=o.failure.category if o.failure else None, slo_status=o.slo.get("status"), profile=profile, recorded_at=o.recorded_at)
            if self.check_provenance(rec, cache) is None:  # an outcome that cannot be traced to a real verified record is never stored
                self.store.save_record(rec)
                n += 1
        return n

    # --- using ----------------------------------------------------------------------------------------------------------

    def signal(self, system: SystemConfig, graph: Any, incident: Any, evidence: list[dict[str, Any]], strategy: Any) -> CrossSignal:
        cfg = system.cross_system
        if not cfg.enabled or not cfg.learn_from_others:
            return CrossSignal(reason="cross-system learning is off for this system")
        by_container = {s.container: s for s in system.services if s.container}
        out = CrossSignal(enabled=True)
        now = self._clock()
        cache: dict[str, Any] = {}
        per_incident: dict[str, Verdict] = {}
        for step in strategy.steps:
            action = step["action"]
            svc = by_container.get(action.get("target") or "")
            if svc is None:
                continue
            target = build_profile(system, graph, action_type=action["type"], service_id=svc.id, affected=list(incident.affected_services), evidence=evidence, risk_factors=strategy.risk_factors,
                                   risk_level=strategy.risk_level, inconclusive=bool(getattr(incident, "diagnosis_inconclusive", False)))
            if target is None:
                continue
            allowed = action["type"] in system.safety.allowed_action_types and action["type"] in svc.allowed_actions
            for rec in self.store.records(action["type"], include_invalid=True, limit=500):
                if rec.source_system == system.system_id:
                    continue  # this system's own history is the job of Feature 10
                src_cfg = self.registry.get(rec.source_system)
                block = sharing_problem(cfg, rec.source_system, src_cfg.cross_system if src_cfg else None)
                if block:
                    out.verdicts.append(Verdict(record_id=rec.record_id, source_incident=rec.source_incident, source_system=rec.source_system, source_result=rec.result, status="rejected", reasons=[f"not shared: {block}"]))
                    continue
                problem = self.check_provenance(rec, cache)
                if problem and rec.valid:
                    self.store.set_validity(rec.record_id, False, problem)
                elif not problem and not rec.valid:
                    self.store.set_validity(rec.record_id, True, None)
                weights = {**cfg.weights}
                sim = compare(target, rec.profile, weights)
                v = assess(rec, target, sim, cfg, action_allowed=allowed, now=now, provenance_problem=problem)
                key = rec.source_incident + "|" + action["type"]
                prev = per_incident.get(key)
                if v.counts != "none" and prev is not None and prev.counts != "none":
                    keep = v if v.counts == "against" and prev.counts != "against" else prev
                    drop = prev if keep is v else v
                    drop.counts = "none"
                    drop.status = "rejected"
                    drop.reasons.append("the same source incident is counted once (duplicate record)")
                    per_incident[key] = keep
                elif v.counts != "none":
                    per_incident[key] = v
                out.verdicts.append(v)
        succ = [v for v in per_incident.values() if v.counts == "success"]
        against = [v for v in per_incident.values() if v.counts == "against"]
        if succ and len({v.source_incident for v in succ}) < cfg.min_sources:
            for v in succ:
                v.status, v.counts = "warning", "none"
                v.reasons.append(f"too little support: {len(succ)} distinct source incident(s), {cfg.min_sources} needed before a transferred success counts")
            succ = []
        out.successes, out.against = len(succ), len(against)
        out.used = out.successes + out.against
        if out.used:
            out.net = max(-cfg.max_influence, min(cfg.max_influence, (out.successes - out.against) / (out.used + cfg.prior)))
            out.notes.append(f"{out.successes} verified success(es) and {out.against} verified failure(s) of other systems: net {out.net:+.2f} (capped at ±{cfg.max_influence}); " + NOTE)
        out.warnings = [f"{v.source_system}/{v.source_incident}: " + "; ".join(v.flags or v.reasons) for v in out.verdicts if v.status == "warning"]
        out.hints = [{"source_system": v.source_system, "source_incident": v.source_incident, "similarity": v.similarity, "source_result": v.source_result,
                      "note": "a hint for ordering hypotheses only; another system's diagnosis does not prove the cause here"} for v in out.verdicts if v.status in ("accepted", "warning")]
        if not out.verdicts:
            out.reason = "No transferable evidence"
        elif not out.used and not out.warnings:
            out.reason = "No transferable evidence: every earlier experience of other systems was rejected (see reasons)"
        return out

    # --- feedback -------------------------------------------------------------------------------------------------------

    @staticmethod
    def _fid(incident_id: str, round_: int, scope: str, plan_id: str) -> str:
        return f"XFB-{incident_id[4:]}-R{round_}-{scope}-{plan_id}"

    def record_selection(self, system: SystemConfig, incident: Any, sset: Any) -> int:
        n = 0
        for st in sset.strategies:
            cross = getattr(st, "cross", None)
            if not cross or not cross.get("enabled") or not cross.get("verdicts"):
                continue
            body = {
                "incident_id": incident.incident_id, "system_id": system.system_id, "round": sset.round, "scope": sset.scope, "plan_id": st.plan_id, "label": st.label,
                "selected": st.plan_id == sset.selected_plan_id, "eliminated": st.eliminated, "net": cross["net"], "used": cross["used"], "successes": cross["successes"], "against": cross["against"],
                "effect_points": st.cross_delta, "changed_selection": bool((sset.cross_effect or {}).get("changed_selection")) and st.plan_id == sset.selected_plan_id,
                "verdicts": [{k: v for k, v in x.items() if k not in ("missing",)} for x in cross["verdicts"]][:12], "warnings": cross["warnings"][:6], "hints": cross["hints"][:6],
                "reason": cross["reason"], "risk_level": st.risk_level, "required_permissions": st.required_permissions, "note": NOTE,
            }
            self.store.save_feedback(self._fid(incident.incident_id, sset.round, sset.scope, st.plan_id), incident.incident_id, system.system_id, sset.round, st.plan_id, body, self._clock().isoformat(timespec="seconds"))
            n += 1
        return n

    def finalize(self, incident_id: str, outcomes: list[Any]) -> int:
        """Attach what REALLY happened (the real verification, Safety, approval) to the feedback rows. Rows are never deleted; a bad result stays."""
        n = 0
        now = self._clock().isoformat(timespec="seconds")
        for fb in self.store.feedback(incident_id):
            if fb.get("real_result"):
                continue
            mine = [o for o in outcomes if o.round == fb["round"] and o.selected_plan_id == fb["plan_id"]]
            if not fb["selected"]:
                result, impact = "not_selected", "this alternative was not chosen"
            elif not mine:
                result, impact = "not_executed", "no outcome was recorded for the chosen plan"
            elif any(o.result == "not_executed" for o in mine):
                o = next(o for o in mine if o.result == "not_executed")
                result, impact = "not_executed", f"nothing was executed: {o.reason}"
            elif any(o.result == "failure" for o in mine):
                result, impact = "failure", "the real verification did not confirm recovery"
            elif all(o.result == "success" for o in mine):
                result, impact = "success", "the real verification confirmed recovery"
            else:
                result, impact = "inconclusive", "the real outcome could not be established (insufficient evidence)"
            o0 = mine[0] if mine else None
            helped = ("helped" if result == "success" and fb["net"] > 0 else "did_not_help" if result in ("failure",) and fb["net"] > 0 else
                      "pointed_the_right_way" if result == "failure" and fb["net"] < 0 else "uncertain")
            fb2 = {k: v for k, v in fb.items() if k not in ("feedback_id", "real_result", "updated_at")}
            fb2.update(real_result=result, real_impact=impact, helped=helped if fb["used"] else "not_counted",
                       safety=(o0.safety if o0 else {}), approval=(o0.approval if o0 else {}),
                       safety_refused=bool(o0 and (o0.safety or {}).get("decision") == "rejected"), verification=(o0.verification if o0 else {}))
            self.store.finalize_feedback(fb["feedback_id"], fb2, result, now)
            n += 1
        return n

    # --- views ----------------------------------------------------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        fbs = self.store.feedback(limit=2000)
        done = [f for f in fbs if f.get("real_result")]
        used = [f for f in fbs if f.get("used")]
        systems = [{"system_id": s.system_id, "enabled": s.cross_system.enabled, "organization": s.cross_system.organization, "share_outcomes": s.cross_system.share_outcomes,
                    "learn_from_others": s.cross_system.learn_from_others, "allowed_sources": s.cross_system.allowed_sources} for s in self.registry.all()]
        return {**self.store.counts(), "systems": systems, "feedback_with_counted_transfer": len(used), "feedback_finalized": len(done),
                "helped": sum(1 for f in done if f.get("helped") == "helped"), "did_not_help": sum(1 for f in done if f.get("helped") == "did_not_help"),
                "uncertain": sum(1 for f in done if f.get("helped") == "uncertain"), "note": NOTE + " No success rate is claimed from these counts."}
