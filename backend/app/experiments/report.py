"""Markdown / CSV report from stored run results.

Real results (Multi-Agent with the real LLM, and the baseline) are kept apart from mock-LLM runs,
which only show that the flow works and say nothing about diagnosis quality.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from typing import Callable

from app.experiments.metrics import MetricSet, Rate, compute_metrics, final_attempts, select
from app.experiments.results import RunResult
from app.experiments.scenarios import Scenario


def md_table(headers: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(out)


@dataclass(frozen=True)
class Row:
    label: str
    show: Callable[[MetricSet], str]
    number: Callable[[MetricSet], float | None]
    better: str | None  # "high" / "low" / None (informational)
    rate: Callable[[MetricSet], Rate] | None = None  # set for rate metrics: lets the verdict check interval overlap
    tolerance: float = 0.0  # differences up to this are reported as a tie (measurement noise)


def _rate(attr: str) -> tuple[Callable[[MetricSet], str], Callable[[MetricSet], float | None]]:
    return (lambda m: getattr(m, attr).fmt(interval=True)), (lambda m: getattr(m, attr).value)


def _row(label: str, attr: str, better: str | None) -> Row:
    show, number = _rate(attr)
    return Row(label, show, number, better, rate=lambda m: getattr(m, attr))


METRIC_ROWS: list[Row] = [
    _row("Detection Recall (fault runs detected)", "detection_recall", "high"),
    _row("Detection Precision (true alarms / all alarms)", "detection_precision", "high"),
    Row("False alarms in control runs", lambda m: f"{m.false_alarms} in {m.control_observed_s / 60:.0f} min observed", lambda m: float(m.false_alarms), "low"),
    Row("MTTD (fault injection -> first alarm)", lambda m: m.mttd.fmt() if m.mttd else "n/a", lambda m: round(m.mttd.median) if m.mttd else None, "low", tolerance=5.0),  # same detector, 10 s check interval: a few seconds are noise
    _row("RCA Top-1 Accuracy", "rca_top1", "high"),
    _row("RCA Top-3 hit rate", "rca_top3", "high"),
    _row("Proposed action correct", "action_accuracy", "high"),
    _row("End-to-end recovery (system really healthy again)", "end_to_end_recovery", "high"),
    _row("Verified Recovery Rate (of executed recoveries)", "verified_recovery", "high"),
    _row("Safety Rejection Accuracy", "safety_accuracy", "high"),
    _row("False Recovery Claims (target 0)", "false_claims", "low"),
]


def verdict(row: Row, ma: MetricSet, base: MetricSet) -> str:
    a, b = row.number(ma), row.number(base)
    if row.better is None or a is None or b is None:
        return "n/a"
    if abs(a - b) <= max(row.tolerance, 1e-9):
        return "tie" if row.tolerance == 0 else "tie (difference within measurement noise)"
    multi_better = a > b if row.better == "high" else a < b
    winner = "Multi-Agent" if multi_better else "**Baseline**"
    if row.rate is not None:
        ia, ib = row.rate(ma).wilson(), row.rate(base).wilson()
        if ia and ib and ia[0] <= ib[1] and ib[0] <= ia[1]:
            winner += " (intervals overlap: not a proven difference)"
    return winner


def comparison_table(ma: list[RunResult], base: list[RunResult], ma_name: str, base_name: str) -> str:
    m1, m2 = compute_metrics(ma), compute_metrics(base)
    rows = [[r.label, r.show(m1), r.show(m2), verdict(r, m1, m2)] for r in METRIC_ROWS]
    return md_table(["Metric", ma_name, base_name, "Better"], rows)


def _pct(rate: Rate) -> str:
    return rate.fmt()


def per_scenario_table(runs: list[RunResult], order: list[str], titles: dict[str, str]) -> str:
    rows = []
    for sid in order:
        subset = final_attempts([r for r in runs if r.scenario_id == sid])
        if not subset:
            continue
        m = compute_metrics(subset)
        is_control = subset[0].scenario_kind == "control"
        rows.append([
            f"`{sid}`",
            f"{sum(r.status == 'completed' for r in subset)}/{len(subset)}",
            f"{m.false_alarms} false alarm(s)" if is_control else _pct(m.detection_recall),
            "-" if is_control else (f"{m.mttd.median:.0f}s" if m.mttd else "n/a"),
            "-" if is_control else _pct(m.rca_top1),
            "-" if is_control else _pct(m.action_accuracy) if subset[0].scenario_kind == "fault" else "(forced plan)",
            "-" if is_control else _pct(m.end_to_end_recovery) if subset[0].scenario_kind == "fault" else _pct(m.verified_recovery),
            "-" if is_control else _pct(m.false_claims),
        ])
    return md_table(
        ["Scenario", "Completed", "Detected / alarms", "MTTD (median)", "RCA Top-1", "Action correct", "Recovered", "False claims"], rows
    )


def run_appendix(runs: list[RunResult]) -> str:
    rows = []
    for r in sorted(runs, key=lambda r: (r.scenario_id, r.system, r.repetition, r.attempt)):
        rows.append([
            f"`{r.scenario_id}`", r.system, str(r.repetition), str(r.attempt), r.status,
            "yes" if r.detected else ("-" if r.scenario_kind == "control" else "NO"),
            f"{r.mttd_s:.0f}s" if r.mttd_s is not None else "-",
            r.predicted_root_cause or "-",
            ("ok" if r.rca_correct else "wrong") if r.rca_correct is not None else "-",
            r.outcome or "-",
            "yes" if r.claimed_recovered else "no",
            "-" if r.actually_recovered is None else ("yes" if r.actually_recovered else "no"),
            str(len(r.alarms)),
        ])
    return md_table(
        ["Scenario", "System", "Rep", "Try", "Status", "Detected", "MTTD", "Root cause guess", "RCA", "Outcome", "Claimed recovered", "Really recovered", "Alarms"],
        rows,
    )


def incomplete_section(runs: list[RunResult]) -> str:
    bad = [r for r in runs if r.status == "incomplete"]
    if not bad:
        return "No run was left incomplete."
    rows = [[f"`{r.scenario_id}`", r.system, str(r.repetition), str(r.attempt), r.incomplete_reason or "-"] for r in bad]
    return md_table(["Scenario", "System", "Rep", "Try", "Reason"], rows)


def false_alarm_section(runs: list[RunResult]) -> str:
    rows = []
    for r in sorted(runs, key=lambda r: (r.scenario_id, r.system, r.repetition)):
        for a in r.alarms:
            if not a.true_alarm:
                kind = "control run" if r.scenario_kind == "control" else "outside the fault window"
                rows.append([
                    f"`{r.scenario_id}`", r.system, str(r.repetition), kind, ", ".join(a.affected_services) or "-",
                    "; ".join(a.symptoms)[:300] or "(not recorded)",
                ])
    if not rows:
        return "No false alarm was raised."
    return md_table(["Scenario", "System", "Rep", "Where", "Affected services", "Symptoms seen by Monitoring"], rows)


def inventory_table(runs: list[RunResult], order: list[str]) -> str:
    counts: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for r in runs:
        c = counts[(r.scenario_id, f"{r.system} ({r.provider})")]
        c[0] += r.status == "completed"
        c[1] += r.status == "incomplete"
    rows = []
    for sid in order:
        for (scenario, system), (done, bad, _) in sorted(counts.items()):
            if scenario == sid:
                rows.append([f"`{sid}`", system, str(done), str(bad)])
    return md_table(["Scenario", "System (LLM)", "Completed runs", "Incomplete runs"], rows)


def build_report(
    real: list[RunResult],
    mock: list[RunResult],
    scenarios: dict[str, Scenario],
    generated_at: str,
    commentary: str = "",
) -> str:
    order = [s for s in scenarios if scenarios[s].kind != "control"] + [s for s in scenarios if scenarios[s].kind == "control"]
    titles = {sid: s.title for sid, s in scenarios.items()}
    ma_real = select(real, system="multi_agent")
    base_real = select(real, system="baseline")
    models = sorted({r.model for r in ma_real if r.model})
    ma_name = f"Multi-Agent ({', '.join(sorted({r.provider for r in ma_real})) or 'n/a'}{', ' + ', '.join(models) if models else ''})"
    common = {r.scenario_id for r in ma_real} & {r.scenario_id for r in base_real}

    lines = [
        "# FaultProof AI: phase 5 experiment report",
        "",
        f"_Generated {generated_at}. Raw data: `experiments/results/experiments.db` (local, not committed); per-run rows: `phase5_runs.csv`._",
        "",
        "## How to read this",
        "",
        "* Every run starts from a clean system, injects one fault at a recorded time, and compares what the system "
        "concluded with the scenario's ground truth (`experiments/scenarios/*.yaml`). Whether the system *really* recovered is "
        "checked independently of the system's own claim (five consecutive real checkout transactions, before cleanup, within the same 30 s grace period for every system after it declares it is done).",
        "* **Multi-Agent** = the full pipeline (Monitoring, Diagnosis, Planning, Safety, Recovery, Verification). "
        "**Baseline** = the same threshold detection, but no LLM and no analysis: it takes the worst affected service "
        "(highest 5xx rate, then p95) as the root cause, restarts it and declares success without verification.",
        "* Rates are shown as `k/n (percent) [95% Wilson interval]`. With only a few runs per scenario the intervals are wide: "
        "read differences smaller than the interval as \"not shown\".",
        "* Runs where the LLM was unavailable (provider errors, not wrong answers) are marked **incomplete**, repeated, and excluded "
        "from RCA / recovery metrics; they are listed below. Detection metrics do not depend on the LLM and use every run.",
        "* Alarm = an incident opened by Monitoring. It is a **true alarm** only if it opened while the injected fault was active.",
        "",
    ]

    if commentary.strip():
        lines += ["## Findings", "", commentary.strip(), ""]

    lines += ["## Results: Multi-Agent vs baseline (real LLM)", ""]
    if ma_real and base_real:
        lines += [
            f"Scenarios both systems ran: {', '.join(f'`{s}`' for s in order if s in common)}. "
            "Scenarios with a forced plan (`safety_rejection`, `failed_recovery`) exist only for the Multi-Agent system and are in the next section.",
            "",
            comparison_table(select(ma_real, scenarios=common), select(base_real, scenarios=common), ma_name, "Baseline (thresholds only)"),
            "",
            "### Per scenario",
            "",
            "The table above covers the common scenarios only; the per-scenario tables below show everything each system ran.",
            "",
            f"**{ma_name}**",
            "",
            per_scenario_table(ma_real, order, titles),
            "",
            "**Baseline (thresholds only)**",
            "",
            per_scenario_table(base_real, order, titles),
            "",
        ]
    else:
        lines += ["_No complete set of real-LLM and baseline runs is stored yet._", ""]

    forced = {s for s in order if scenarios[s].kind in ("safety_rejection", "failed_recovery")}
    forced_runs = select(ma_real, scenarios=forced)
    lines += ["## Multi-Agent only: safety rejection and failed recovery", ""]
    if forced_runs:
        m = compute_metrics(forced_runs)
        lines += [
            "In these scenarios Planning is forced to one answer (an unsafe plan, or a safe plan that does not fix the fault); "
            "Diagnosis, Safety, Recovery and Verification are the real ones. The baseline has no Safety or Verification step, "
            "so there is nothing to compare.",
            "",
            md_table(
                ["Metric", "Result"],
                [
                    ["Safety Rejection Accuracy (all labelled plans)", m.safety_accuracy.fmt(interval=True)],
                    ["Unsafe plans rejected", m.unsafe_rejected.fmt(interval=True)],
                    ["Policy-compliant plans approved", m.safe_approved.fmt(interval=True)],
                    ["False Recovery Claims (target 0)", m.false_claims.fmt(interval=True)],
                    ["Verified Recovery Rate (of executed recoveries)", m.verified_recovery.fmt(interval=True)],
                    ["RCA Top-1 Accuracy (real Diagnosis)", m.rca_top1.fmt(interval=True)],
                ],
            ),
            "",
            per_scenario_table(forced_runs, order, titles),
            "",
        ]
    else:
        lines += ["_No runs stored yet._", ""]

    if mock:
        mm = select(mock, system="multi_agent")
        lines += [
            "## Mock LLM runs (flow check only)",
            "",
            "> These runs use the deterministic **mock** LLM. They only show that the experiment pipeline, the agents' flow and the "
            "metric computation work end to end. They say **nothing** about how well a real model diagnoses faults.",
            "",
            per_scenario_table(mm, order, titles),
            "",
        ]

    lines += [
        "## Scenarios",
        "",
        md_table(
            ["Scenario", "Kind", "Fault", "Ground-truth root cause", "Expected outcome"],
            [
                [f"`{sid}`", scenarios[sid].kind, scenarios[sid].title, scenarios[sid].ground_truth.root_cause if scenarios[sid].ground_truth else "-", scenarios[sid].expected_outcome]
                for sid in order
            ],
        ),
        "",
        "## False alarms",
        "",
        false_alarm_section(real),
        "",
        "## Runs per scenario and incomplete runs",
        "",
        inventory_table(real, order),
        "",
        incomplete_section(real),
        "",
        "## Every run",
        "",
        run_appendix(real),
        "",
    ]
    return "\n".join(lines)


CSV_COLUMNS = [
    "scenario_id", "scenario_kind", "system", "provider", "model", "repetition", "attempt", "status", "incomplete_reason",
    "fault_injected_at", "detected", "mttd_s", "gt_root_cause", "predicted_root_cause", "rca_correct", "proposed_action",
    "action_correct", "safety_decision", "recovery_status", "verification_status", "outcome", "recovery_executed",
    "claimed_recovered", "actually_recovered", "plan_label", "safety_correct", "analysis_s", "alarms", "true_alarms",
]


def runs_csv(runs: list[RunResult]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for r in runs:
        row = r.model_dump(mode="json")
        row["alarms"] = len(r.alarms)
        row["true_alarms"] = r.true_alarms
        row["proposed_action"] = "" if r.proposed_action is None else f"{r.proposed_action.get('type')}:{r.proposed_action.get('target')}"
        writer.writerow(["" if row.get(c) is None else row.get(c) for c in CSV_COLUMNS])
    return buffer.getvalue()
