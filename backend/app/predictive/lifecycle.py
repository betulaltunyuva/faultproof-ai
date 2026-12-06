"""Warning lifecycle: confirmation, deduplication, cooldown, hysteresis, closing, expiry, linking to incidents and outcome bookkeeping.

A warning is a prediction. It is stored in its own table with its own statuses; the incident lifecycle is untouched. Every creation, update and
closure keeps its reason (``predictive_events``), and a closed warning is never deleted.
"""

from __future__ import annotations

from typing import Any

from app.predictive.model import LEVEL_ORDER, Assessment, ReasoningGroup, ServiceRisk, Signal
from app.predictive.store import PredictiveStore, iso
from app.schemas.system import PredictiveConfig, SystemConfig

Key = tuple[str, str]  # (service, metric)


def _level(sig: Signal, svc: ServiceRisk) -> str:
    """The risk the warning is judged on: the signal's own, raised to the service level when the signal takes part in a multi-evidence picture."""
    if not sig.degrading:
        return "LOW" if sig.quality.usable else "UNKNOWN"
    lvl = sig.risk
    if LEVEL_ORDER.get(svc.level, -1) > LEVEL_ORDER.get(lvl, -1):
        lvl = svc.level
    return lvl


def _horizon_min(sig: Signal, cfg: PredictiveConfig) -> float:
    if sig.forecast:
        sup = [p for p in sig.forecast.projections if p.supported]
        for attr in ("may_reach_threshold", "could_reach_threshold"):
            hit = next((p.horizon_min for p in sup if getattr(p, attr)), None)
            if hit is not None:
                return hit
        if sup:
            return sup[0].horizon_min
    return min(cfg.horizons_min) if cfg.horizons_min else 5.0


class WarningManager:
    def __init__(self, store: PredictiveStore, system: SystemConfig, cfg: PredictiveConfig) -> None:
        self.store, self.system, self.cfg = store, system, cfg
        self._streak: dict[Key, int] = {}  # consecutive evaluations that showed the signal (in memory: after a restart confirmation starts again, never earlier)
        self._clear: dict[Key, int] = {}
        self._missing: dict[Key, int] = {}

    # ------------------------------------------------------------------------------------------------------------------
    def _evidence(self, sig: Signal, svc: ServiceRisk, groups: list[ReasoningGroup]) -> dict[str, Any]:
        others = [{"metric": s.metric, "label": s.label, "risk": s.risk, "reasons": s.reasons} for s in svc.signals if s.degrading and s.metric != sig.metric]
        return {
            "signal": {"metric": sig.metric, "label": sig.label, "unit": sig.unit, "kind": sig.kind, "reasons": sig.reasons, "current": sig.current, "latest": sig.latest, "latest_t": sig.latest_t,
                       "threshold": sig.threshold, "proximity": sig.proximity, "deviation": sig.deviation, "trend": sig.trend.model_dump() if sig.trend else None,
                       "onset_t": sig.onset_t, "observed_breach": sig.observed_breach, "transient": sig.transient, "repeated_blips": sig.repeated_blips,
                       "factors": [f.model_dump() for f in sig.factors], "risk_index": sig.risk_index,
                       "risk_index_note": "heuristic ranking value, not a probability of failure"},
            "corroborating_signals": others, "service_summary": svc.summary, "service_criticality": svc.criticality, "slo_risk": svc.slo_risk,
        }

    def _missing_evidence(self, sig: Signal, svc: ServiceRisk) -> list[str]:
        miss = list(sig.missing)
        miss += [f"{s.label}: {s.quality.detail or s.quality.state}" for s in svc.signals if not s.quality.usable and s.metric != sig.metric]
        return miss

    def _relevant_groups(self, a: Assessment, service: str) -> list[ReasoningGroup]:
        return [g for g in a.groups if service in g.services]

    # ------------------------------------------------------------------------------------------------------------------
    def apply(self, a: Assessment, now: float, open_incidents: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """One evaluation. ``open_incidents`` maps the services of the currently open incident to its id. Returns what changed (for logs/tests)."""
        cfg, st, sid = self.cfg, self.store, a.system_id
        open_incidents = open_incidents or {}
        changes: list[dict[str, Any]] = []
        active = {(w["service_id"], w["metric"]): w for w in st.active(sid)}
        seen_keys: set[Key] = set()
        for svc in a.services:
            groups = self._relevant_groups(a, svc.service)
            for sig in svc.signals:
                key = (svc.service, sig.metric)
                seen_keys.add(key)
                w = active.get(key)
                if not sig.quality.usable:
                    self._streak[key] = 0  # a gap never joins two sides of a streak, and a missing metric is never an anomaly
                    if w is not None:
                        self._data_missing(w, sig, now, changes)
                    continue
                self._missing[key] = 0
                lvl = _level(sig, svc)
                candidate = sig.degrading and LEVEL_ORDER.get(lvl, -1) >= 1
                if w is None:
                    if not candidate:
                        self._streak[key] = 0
                        continue
                    if svc.service in open_incidents:  # already an actual incident: not a prediction any more
                        continue
                    self._streak[key] = self._streak.get(key, 0) + 1
                    if self._streak[key] < cfg.confirm_cycles:
                        continue
                    last = st.last_closed(sid, svc.service, sig.metric)
                    if last is not None and last["closed_ts"] is not None and now - last["closed_ts"] < cfg.cooldown_s and LEVEL_ORDER[lvl] <= LEVEL_ORDER.get(last["peak_level"], 1):
                        st.bump(last["warning_id"], "suppressed")
                        st.event(last["warning_id"], "suppressed", f"same signal returned {now - last['closed_ts']:.0f}s after the warning closed (cooldown {cfg.cooldown_s:.0f}s) and is not worse: no new warning", now)
                        changes.append({"warning_id": last["warning_id"], "change": "suppressed"})
                        continue
                    changes.append(self._create(a, svc, sig, groups, lvl, now))
                    continue
                # an active warning for this signal
                self._streak[key] = self._streak.get(key, 0)
                st.bump(w["warning_id"], "cycles_seen")
                if candidate:
                    self._clear[key] = 0
                    self._update(w, a, svc, sig, groups, lvl, now, changes)
                elif not sig.degrading:
                    self._clear[key] = self._clear.get(key, 0) + 1
                    if self._clear[key] >= cfg.clear_cycles:
                        self._close(w, "RESOLVED_WARNING", f"the signal no longer holds for {self._clear[key]} consecutive evaluations (hysteresis {cfg.clear_cycles})", now, changes)
                        self._clear[key] = 0
                # degrading but below MEDIUM: inside the hysteresis band, the warning stays as it is
        # warnings whose signal is no longer reported at all (metric dropped from the system's series): data missing
        for key, w in active.items():
            if key not in seen_keys:
                self._data_missing(w, None, now, changes)
        self._link_open(sid, open_incidents, now, changes)
        self.finalize(sid, now, changes)
        return changes

    def _create(self, a: Assessment, svc: ServiceRisk, sig: Signal, groups: list[ReasoningGroup], lvl: str, now: float) -> dict[str, Any]:
        h = _horizon_min(sig, self.cfg)
        status = "CONFIRMED_ANOMALY" if sig.observed_breach else "PREDICTIVE_WARNING"
        impact = sorted({s for g in groups for s in g.possible_impact})
        evidence = self._evidence(sig, svc, groups)
        w = self.store.create({
            "system_id": a.system_id, "service_id": svc.service, "metric": sig.metric, "kind": sig.kind, "status": status, "risk_level": lvl, "risk_index": svc.risk_index,
            "peak_level": lvl, "horizon_s": h * 60.0, "expires_at": iso(now + h * 60.0), "expires_ts": now + h * 60.0,
            "metrics_used": sorted({s.metric for s in svc.signals if s.quality.usable}), "baseline": sig.baseline.model_dump() if sig.baseline else {},
            "evidence": {**evidence, "possible_impact": impact}, "missing": self._missing_evidence(sig, svc), "forecast": sig.forecast.model_dump() if sig.forecast else None,
            "reasoning": [g.model_dump() for g in groups], "data_quality": sig.quality.model_dump(),
            "status_reason": (f"{svc.service}: " + "; ".join(sig.reasons[:3])) if sig.reasons else sig.kind,
        }, now)
        why = f"confirmed by {self.cfg.confirm_cycles} consecutive evaluations; " + "; ".join(sig.reasons[:3])
        self.store.event(w["warning_id"], "created", why, now, {"status": status, "risk": lvl, "horizon_min": h})
        self._streak[(svc.service, sig.metric)] = 0
        return {"warning_id": w["warning_id"], "change": "created", "status": status, "service": svc.service, "metric": sig.metric, "risk": lvl}

    def _update(self, w: dict[str, Any], a: Assessment, svc: ServiceRisk, sig: Signal, groups: list[ReasoningGroup], lvl: str, now: float, changes: list[dict[str, Any]]) -> None:
        st = self.store
        fields: dict[str, Any] = {"last_seen_at": iso(now), "risk_index": svc.risk_index, "evidence": {**self._evidence(sig, svc, groups), "possible_impact": sorted({s for g in groups for s in g.possible_impact}),
                               **({"health_recheck": w["evidence"]["health_recheck"]} if "health_recheck" in w["evidence"] else {})},
                                  "missing": self._missing_evidence(sig, svc), "forecast": sig.forecast.model_dump() if sig.forecast else w.get("forecast"), "reasoning": [g.model_dump() for g in groups],
                                  "data_quality": sig.quality.model_dump(), "updates": w["updates"] + 1}
        status = w["status"]
        if status == "UNKNOWN":
            status = "CONFIRMED_ANOMALY" if sig.observed_breach else "PREDICTIVE_WARNING"
            st.event(w["warning_id"], "data_restored", "measurements are available again", now)
            changes.append({"warning_id": w["warning_id"], "change": "data_restored"})
        if sig.observed_breach and status == "PREDICTIVE_WARNING":
            status = "CONFIRMED_ANOMALY"
            st.event(w["warning_id"], "confirmed_anomaly", "the limit is now crossed in the measurements (observed, no longer only predicted)", now, {"current": sig.current, "limit": sig.threshold})
            changes.append({"warning_id": w["warning_id"], "change": "confirmed_anomaly"})
        fields["status"] = status
        if lvl != w["risk_level"]:
            fields["risk_level"] = lvl
            if LEVEL_ORDER[lvl] > LEVEL_ORDER.get(w["peak_level"], 1):
                fields["peak_level"] = lvl
            kind = "escalated" if LEVEL_ORDER[lvl] > LEVEL_ORDER.get(w["risk_level"], 1) else "deescalated"
            st.event(w["warning_id"], kind, f"risk {w['risk_level']} -> {lvl}: " + "; ".join(sig.reasons[:2]), now)
            changes.append({"warning_id": w["warning_id"], "change": kind})
        st.update(w["warning_id"], now, **fields)  # same warning, newer evidence: no second alarm

    def _data_missing(self, w: dict[str, Any], sig: Signal | None, now: float, changes: list[dict[str, Any]]) -> None:
        st = self.store
        st.bump(w["warning_id"], "cycles_missing")
        if w["status"] != "UNKNOWN":
            reason = (sig.quality.detail or sig.quality.state) if sig else "the metric is no longer reported"
            st.update(w["warning_id"], now, status="UNKNOWN", status_reason=f"data unavailable: {reason}")
            st.event(w["warning_id"], "unknown", f"data unavailable ({reason}); the warning is neither confirmed nor cleared", now)
            changes.append({"warning_id": w["warning_id"], "change": "unknown"})

    def _close(self, w: dict[str, Any], status: str, reason: str, now: float, changes: list[dict[str, Any]]) -> None:
        self.store.update(w["warning_id"], now, status=status, closed_at=iso(now), closed_ts=now, status_reason=reason)
        self.store.event(w["warning_id"], "resolved" if status == "RESOLVED_WARNING" else "expired", reason, now)
        changes.append({"warning_id": w["warning_id"], "change": status.lower()})

    # ------------------------------------------------------------------------------------------------------------------
    def link_incident(self, system_id: str, incident_id: str, affected: list[str], now: float) -> list[str]:
        """An incident opened (or grew): warnings of this system still inside their horizon that concern one of its services become ACTUAL_INCIDENT.
        The warning is kept (history intact) and points at the incident; nothing is created or executed here."""
        linked: list[str] = []
        st = self.store
        for w in st.list(system_id, limit=500):
            if w["linked_incident_id"] or w["outcome"] != "pending" or now > w["expires_ts"] + self.cfg.expire_grace_s:
                continue
            impact = set(w["evidence"].get("possible_impact", []))
            if w["service_id"] in affected:
                rel = "direct"
            elif impact & set(affected):
                rel = "dependency_impact"
            else:
                continue
            was_open = w["closed_ts"] is None
            st.update(w["warning_id"], now, status="ACTUAL_INCIDENT", linked_incident_id=incident_id, link_relation=rel, outcome="materialized",
                      outcome_reason=f"incident {incident_id} opened {now - w['created_ts']:.0f}s after the warning, inside its {w['horizon_s'] / 60:g} min horizon ({rel})", outcome_at=iso(now),
                      **({"closed_at": iso(now), "closed_ts": now} if was_open else {}), status_reason=f"linked to incident {incident_id}")
            st.event(w["warning_id"], "linked_incident", f"incident {incident_id} ({rel}); the warning's history is kept", now, {"incident_id": incident_id, "relation": rel})
            linked.append(w["warning_id"])
        return linked

    def _link_open(self, system_id: str, open_incidents: dict[str, str], now: float, changes: list[dict[str, Any]]) -> None:
        by_inc: dict[str, list[str]] = {}
        for s, i in open_incidents.items():
            by_inc.setdefault(i, []).append(s)
        for inc, services in by_inc.items():
            for wid in self.link_incident(system_id, inc, services, now):
                changes.append({"warning_id": wid, "change": "linked_incident", "incident_id": inc})

    def finalize(self, system_id: str, now: float, changes: list[dict[str, Any]] | None = None) -> None:
        """Warnings whose horizon has passed get their outcome. What could not be measured is 'not_evaluable' - never a hit and never a false alarm."""
        changes = changes if changes is not None else []
        st = self.store
        for w in st.pending_outcomes(system_id):
            if now < w["expires_ts"] + self.cfg.expire_grace_s:
                continue
            total = w["cycles_seen"] + w["cycles_missing"]
            missing_share = w["cycles_missing"] / total if total else 1.0
            if w["status"] == "UNKNOWN" or missing_share > 0.5:
                outcome, why = "not_evaluable", f"measurements were missing in {w['cycles_missing']} of {total} evaluations: the result cannot be judged"
            else:
                outcome, why = "not_materialized", f"no incident on {w['service_id']} (or the services it could affect) within the {w['horizon_s'] / 60:g} min horizon; unconfirmed - not proof that the warning was wrong"
            fields: dict[str, Any] = {"outcome": outcome, "outcome_reason": why, "outcome_at": iso(now)}
            if w["status"] in ("PREDICTIVE_WARNING", "CONFIRMED_ANOMALY", "UNKNOWN"):
                fields.update(status="EXPIRED", closed_at=iso(now), closed_ts=now, status_reason="horizon passed without an incident")
            st.update(w["warning_id"], now, **fields)
            st.event(w["warning_id"], "expired" if "status" in fields else "outcome", why, now, {"outcome": outcome})
            changes.append({"warning_id": w["warning_id"], "change": "expired" if "status" in fields else "outcome", "outcome": outcome})
