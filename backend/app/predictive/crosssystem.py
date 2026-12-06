"""What the predictive layer may hand to Cross-System Intelligence, and what it adds to an incident's root-cause picture.

Only VERIFIED material is shareable: a warning that became a real incident which has a trusted, verified recovery outcome, and only when the system's own
cross_system policy shares outcomes. The shape is abstract (kinds, metric families, lead times): no service names, no text, no values. A warning that did not
materialize, or whose outcome is unknown, is never shared and never counted as a hit.
"""

from __future__ import annotations

from typing import Any

from app.predictive.assess import FAMILY
from app.predictive.store import PredictiveStore
from app.schemas.system import SystemConfig


def shareable_precursors(store: PredictiveStore, systems: dict[str, SystemConfig], outcomes: Any, incidents: Any, system_id: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for w in store.list(system_id, ("ACTUAL_INCIDENT",), limit=500):
        system = systems.get(w["system_id"])
        cfg = system.cross_system if system else None
        if cfg is None or not (cfg.enabled and cfg.share_outcomes) or w["outcome"] != "materialized" or not w["linked_incident_id"]:
            continue
        verified = [o for o in outcomes.for_incident(w["linked_incident_id"]) if o.trusted and o.result == "success"]
        if not verified:  # the incident was not (yet) recovered and verified: nothing to learn from
            continue
        inc = incidents.get(w["linked_incident_id"])
        svc = system.service(w["service_id"]) if system else None
        out.append({
            "organization": cfg.organization, "source_system": w["system_id"], "warning_id": w["warning_id"],
            "kind": w["kind"], "metric_family": FAMILY.get(w["metric"], w["metric"]), "service_kind": svc.kind if svc else None,
            "risk_level": w["peak_level"], "horizon_min": w["horizon_s"] / 60.0, "link_relation": w["link_relation"],
            "lead_time_s": round(max(0.0, _ts(inc.detected_at) - w["created_ts"]), 1) if inc else None,
            "note": "A precursor, not a cause and not evidence about recovery; it may only inform how early to look.",
        })
    return out


def _ts(iso: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(iso).timestamp()


def incident_view(store: PredictiveStore, incident: Any) -> dict[str, Any]:
    """Warnings linked to an incident, and how their origin candidates compare with the incident's root-cause candidates (a hint for the reader, not evidence)."""
    warnings = store.list(incident_id=incident.incident_id, limit=100)
    rc = {c.service for c in incident.root_cause_candidates}
    origins = {o for w in warnings for g in w["reasoning"] for o in g.get("origin_candidates", [])}
    return {
        "incident_id": incident.incident_id, "warnings": warnings,
        "rca_alignment": {"warning_origin_candidates": sorted(origins), "diagnosed_root_cause_services": sorted(rc), "agree": sorted(origins & rc), "differ": sorted(origins ^ rc) if rc and origins else [],
                          "note": "Precursor timing is a hint. It is not evidence for a root cause and does not change the diagnosis."},
    }
