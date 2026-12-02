"""The dashboard's experiment numbers must be exactly the ones in the committed report.

``experiments/reports/phase5_summary.json`` (what the dashboard shows) is compared, figure by figure, with
``phase5_report.md`` and ``phase5_findings.md`` (what the project reports). Both are committed, so these
tests run without the local experiments database.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.experiments.metrics import Rate
from app.experiments.summary import rate_dict
from app.main import create_app

REPORTS = Path(__file__).resolve().parents[2] / "experiments" / "reports"
REPORT = (REPORTS / "phase5_report.md").read_text(encoding="utf-8")
FINDINGS = (REPORTS / "phase5_findings.md").read_text(encoding="utf-8")
SUMMARY = json.loads((REPORTS / "phase5_summary.json").read_text(encoding="utf-8"))


def table_after(heading: str) -> list[list[str]]:
    """Cells of the first Markdown table that follows ``heading`` in the report (header rows dropped)."""
    start = REPORT.index(heading)
    rows: list[list[str]] = []
    for line in REPORT[start:].splitlines()[1:]:
        if line.startswith("|"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif rows:
            break
    return rows[2:]


def scenario_table(heading: str) -> dict[str, list[str]]:
    return {r[0].strip("`"): r for r in table_after(heading)}


def short(text: str) -> str:
    """'3/5 (60%) [23%-88%]' -> '3/5 (60%)': the per-scenario tables print rates without the interval."""
    return text.split(" [")[0]


def test_rate_dict_text_matches_report_format() -> None:
    assert rate_dict(Rate(11, 12))["text"] == "11/12 (92%) [65%-99%]"
    assert rate_dict(Rate(0, 0))["text"] == "n/a"


COMPARISON_LABELS = {
    "detection_recall": "Detection Recall (fault runs detected)",
    "detection_precision": "Detection Precision (true alarms / all alarms)",
    "rca_top1": "RCA Top-1 Accuracy",
    "rca_top3": "RCA Top-3 hit rate",
    "action_accuracy": "Proposed action correct",
    "end_to_end_recovery": "End-to-end recovery (system really healthy again)",
    "verified_recovery": "Verified Recovery Rate (of executed recoveries)",
    "false_claims": "False Recovery Claims (target 0)",
}


def test_comparison_matches_report_table() -> None:
    rows = {r[0]: r for r in table_after("## Results: Multi-Agent vs baseline")}
    comparison = SUMMARY["comparison"]
    for key, label in COMPARISON_LABELS.items():
        _, multi, baseline, better = rows[label]
        assert comparison["multi_agent"][key]["text"] == multi, key
        assert comparison["baseline"][key]["text"] == baseline, key
        assert comparison["verdicts"][key] == better, key


def test_detection_extras_match_report() -> None:
    rows = {r[0]: r for r in table_after("## Results: Multi-Agent vs baseline")}
    comparison = SUMMARY["comparison"]
    for side, column in (("multi_agent", 1), ("baseline", 2)):
        data = comparison[side]
        assert rows["False alarms in control runs"][column] == f"{data['false_alarms']} in {data['control_observed_min']} min observed"
        assert rows["MTTD (fault injection -> first alarm)"][column] == data["mttd"]["text"]


@pytest.mark.parametrize(
    ("side", "heading"),
    [("multi_agent", "**Multi-Agent (gemini"), ("baseline", "**Baseline (thresholds only)**")],
)
def test_per_scenario_matches_report(side: str, heading: str) -> None:
    report_rows = scenario_table(heading)
    assert set(report_rows) == {r["scenario_id"] for r in SUMMARY["per_scenario"][side]}
    for row in SUMMARY["per_scenario"][side]:
        completed, detected, mttd, rca, action, recovered, claims = report_rows[row["scenario_id"]][1:]
        assert completed == f"{row['completed']}/{row['planned']}"
        if row["kind"] == "control":
            assert detected == f"{row['false_alarms']} false alarm(s)"
            continue
        assert detected == short(row["detection"]["text"])
        assert mttd == f"{row['mttd_median_s']}s"
        assert rca == short(row["rca_top1"]["text"])
        assert action == (short(row["action_correct"]["text"]) if row["action_correct"] else "(forced plan)")
        assert recovered == (short(row["recovered"]["text"]) if row["recovered"]["n"] else "n/a")
        assert claims == short(row["false_claims"]["text"])


def test_forced_plan_metrics_match_report() -> None:
    rows = {r[0]: r[1] for r in table_after("## Multi-Agent only: safety rejection")}
    forced = SUMMARY["forced_plans"]
    assert forced["safety_accuracy"]["text"] == rows["Safety Rejection Accuracy (all labelled plans)"]
    assert forced["unsafe_rejected"]["text"] == rows["Unsafe plans rejected"]
    assert forced["safe_approved"]["text"] == rows["Policy-compliant plans approved"]
    assert forced["false_claims"]["text"] == rows["False Recovery Claims (target 0)"]
    assert forced["verified_recovery"]["text"] == rows["Verified Recovery Rate (of executed recoveries)"]
    assert forced["rca_top1"]["text"] == rows["RCA Top-1 Accuracy (real Diagnosis)"]


def test_headline_numbers_match_written_findings() -> None:
    """The written summary quotes the same figures as the data (11 of 12, 12 of 12, 6 of 20, 14 of 20)."""
    comparison = SUMMARY["comparison"]
    ma, base = comparison["multi_agent"], comparison["baseline"]
    flat = " ".join(FINDINGS.split())
    assert f"**{ma['rca_top1']['k']} of {ma['rca_top1']['n']}** runs" in flat
    assert f"**{ma['end_to_end_recovery']['k']} of {ma['end_to_end_recovery']['n']}**" in flat
    assert f"({ma['false_claims']['k']} of {ma['false_claims']['n']})" in flat
    assert f"**{base['rca_top1']['k']} of {base['rca_top1']['n']}**" in flat
    assert f"{base['false_claims']['k']} of {base['false_claims']['n']}** runs" in flat
    assert round(ma["mttd"]["median"]) == round(base["mttd"]["median"])
    assert f"MTTD median {round(ma['mttd']['median'])} s in both" in flat


def test_cost_matches_written_findings() -> None:
    flat = " ".join(FINDINGS.split())
    cost = SUMMARY["cost"]
    low, high, median = (round(cost["multi_agent"][k]) for k in ("min", "max", "median"))
    assert f"{low} to {high} s per incident (median {median} s" in flat
    assert f"about {cost['baseline']['median']:.1f} s for the baseline" in flat


def test_method_matches_written_findings() -> None:
    flat = " ".join(FINDINGS.split())
    method = SUMMARY["method"]
    assert f"**{method['repetitions']['multi_agent']} repetitions**" in flat
    assert f"{method['repetitions']['baseline']} repetitions of 4 fault scenarios" in flat
    assert f"{method['incomplete_attempts']['total']} attempts failed only because the model was unavailable" in flat


def make_client(reports_dir: Path | None = None) -> TestClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    app = create_app(registry=SystemRegistry({}), http=http)
    if reports_dir is not None:
        app.state.reports_dir = reports_dir
    return TestClient(app)


def test_api_serves_committed_summary_and_report() -> None:
    with make_client() as client:
        assert client.get("/api/experiments/summary").json() == SUMMARY
        resp = client.get("/api/experiments/report")
    assert resp.status_code == 200 and resp.text == REPORT


def test_api_without_generated_files(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        assert client.get("/api/experiments/summary").status_code == 404
        assert client.get("/api/experiments/report").status_code == 404
        (tmp_path / "phase5_summary.json").write_text("{not json", encoding="utf-8")
        assert client.get("/api/experiments/summary").status_code == 500


def test_safety_and_verification_figures_match_written_findings() -> None:
    """Safety rejected 3 of 3 unsafe plans; Verification caught 3 of 3 failed recoveries (no success claimed)."""
    flat = " ".join(FINDINGS.split())
    forced = SUMMARY["forced_plans"]
    assert (forced["unsafe_rejected"]["k"], forced["unsafe_rejected"]["n"]) == (3, 3)
    assert "Safety rejected it 3 of 3 times" in flat
    failed = next(r for r in SUMMARY["per_scenario"]["multi_agent"] if r["scenario_id"] == "failed_recovery")
    assert failed["planned"] - failed["false_claims"]["k"] == 3
    assert "Verification marked the recovery failed 3 of 3 times" in flat
