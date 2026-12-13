"""The evaluation of scripts/predictive_validation.py: lead time, the level a warning came at, false alarms (recorded runs, no Docker)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import predictive_validation as pv  # noqa: E402

T0 = 1_000_000.0


def warning(service: str, metric: str, at: float, linked: str | None = None, outcome: str = "pending") -> dict:
    return {"warning_id": f"W-{service}-{at}", "service_id": service, "metric": metric, "kind": "trend", "created_ts": at,
            "linked_incident_id": linked, "outcome": outcome, "peak_level": "MEDIUM"}


def ramp_run(warnings: list[dict], incident_at: float | None = T0 + 100) -> dict:
    return {
        "kind": "gradual", "case": "latency_ramp_inventory", "rep": 1, "system": "commerce-demo", "service": "inventory", "t0": T0,
        "schedule": [[T0, 50], [T0 + 15, 100], [T0 + 30, 150], [T0 + 45, 200], [T0 + 60, 250], [T0 + 75, 300], [T0 + 90, 350]],
        "incident": None if incident_at is None else {"incident_id": "INC-001", "detected_ts": incident_at, "affected_services": ["inventory", "gateway"]},
        "warnings": warnings,
    }


def test_lead_time_is_measured_from_the_first_warning_on_a_service_of_the_incident() -> None:
    run = ramp_run([warning("redis", "p95_latency", T0 + 20),  # another service: not about this incident
                    warning("gateway", "p95_latency", T0 + 70), warning("inventory", "p95_latency", T0 + 50)])
    row = pv.gradual_row(run)
    assert row["warned_first"] and row["lead_s"] == 50.0
    assert row["warning_metric"] == "inventory:p95_latency"
    assert row["warning_level"] == 200 and row["incident_level"] == 350  # the injected level at each moment
    assert row["warnings_total"] == 3
    assert row["symptom_metric"] == "inventory:p95_latency" and row["symptom_lead_s"] == 50.0  # the fault's own signal


def test_a_warning_on_another_signal_counts_as_a_warning_but_not_as_one_on_the_faults_own_signal() -> None:
    row = pv.gradual_row(ramp_run([warning("gateway", "cpu", T0 + 20), warning("inventory", "p95_latency", T0 + 90)]))
    assert row["lead_s"] == 80.0 and row["warning_metric"] == "gateway:cpu"
    assert row["symptom_lead_s"] == 10.0 and row["symptom_level"] == 350


def test_a_warning_after_the_incident_has_a_negative_lead_time_and_does_not_count_as_early() -> None:
    row = pv.gradual_row(ramp_run([warning("inventory", "p95_latency", T0 + 130, linked="INC-001")]))
    assert row["lead_s"] == -30.0 and row["warned_first"] is False


def test_a_run_without_incident_or_warning_is_reported_as_such() -> None:
    row = pv.gradual_row(ramp_run([], incident_at=None))
    assert row == {"case": "latency_ramp_inventory", "rep": 1, "incident": False, "warned": False, "warnings_total": 0, "outcomes": []}


def test_the_report_counts_false_alarms_of_transients_and_of_healthy_traffic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = [
        ramp_run([warning("inventory", "p95_latency", T0 + 40, outcome="materialized")]) | {"rep": 1},
        ramp_run([], incident_at=T0 + 60) | {"rep": 2},
        {"kind": "transient", "case": "transient_errors_order", "rep": 1, "system": "commerce-demo", "t0": T0, "incidents": [],
         "warnings": [warning("order", "error_rate", T0 + 10, outcome="not_materialized")]},
        {"kind": "healthy", "case": "healthy_soak", "rep": 1, "minutes": 30.0, "t0": T0,
         "incidents": {"commerce-demo": [], "file-processing-demo": []},
         "warnings": {"commerce-demo": [], "file-processing-demo": [warning("queue", "queue_depth", T0 + 5)]}},
    ]
    data = tmp_path / "data" / "20261213T000000Z"
    data.mkdir(parents=True)
    (data / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
    monkeypatch.setattr(pv, "DATA", tmp_path / "data")
    monkeypatch.setattr(pv, "REPORT_MD", tmp_path / "report.md")
    monkeypatch.setattr(pv, "REPORT_JSON", tmp_path / "report.json")
    assert pv.evaluate(argparse.Namespace()) == 0
    r = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    case = r["gradual"]["per_case"][0]
    assert (case["runs"], case["incidents"], case["warned_before_incident"], case["median_lead_s"]) == (2, 2, 1, 60.0)
    assert r["transients"][0]["warnings"] == 1
    h = r["healthy"]
    assert (h["minutes"], h["warnings"], h["incidents"], h["warnings_per_hour"], h["warning_metrics"]) == (30.0, 1, 0, 2.0, ["queue:queue_depth"])
    assert h["runs"][0]["warnings"] == ["queue:queue_depth (trend, 5 s after the start)"]
    assert r["warning_outcomes"] == {"materialized": 1, "not_materialized": 1, "pending": 1}
    md = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "**1/2**" in md and "**1 warning(s)**" in md
