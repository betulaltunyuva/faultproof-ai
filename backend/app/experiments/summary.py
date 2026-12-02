"""Machine-readable summary of the experiment results (``phase5_summary.json``) for the dashboard.

It adds no metric of its own: every number comes from ``metrics.compute_metrics`` (the same function the
Markdown report uses), and every rate also carries the exact text the report prints (``text``), so the
dashboard shows the very same figures as ``phase5_report.md``. A test compares the two.
"""

from __future__ import annotations

from typing import Any

from app.experiments.metrics import MetricSet, Rate, Stats, compute_metrics, describe, final_attempts, select
from app.experiments.report import METRIC_ROWS, verdict
from app.experiments.results import RunResult
from app.experiments.scenarios import Scenario

SCHEMA_VERSION = 1

# Rate metrics shown in the comparison, in report order: (key in MetricSet, label used in the report).
RATE_METRICS = {
    "detection_recall": "Detection Recall (fault runs detected)",
    "detection_precision": "Detection Precision (true alarms / all alarms)",
    "rca_top1": "RCA Top-1 Accuracy",
    "rca_top3": "RCA Top-3 hit rate",
    "action_accuracy": "Proposed action correct",
    "end_to_end_recovery": "End-to-end recovery (system really healthy again)",
    "verified_recovery": "Verified Recovery Rate (of executed recoveries)",
    "safety_accuracy": "Safety Rejection Accuracy",
    "false_claims": "False Recovery Claims (target 0)",
}


def rate_dict(rate: Rate) -> dict[str, Any]:
    """k/n, the 95% Wilson interval and the text exactly as the report prints it."""
    ci = rate.wilson()
    return {
        "k": rate.k,
        "n": rate.n,
        "value": rate.value,
        "low": ci[0] if ci else None,
        "high": ci[1] if ci else None,
        "percent": f"{rate.k / rate.n:.0%}" if rate.n else None,
        "interval": f"{ci[0]:.0%}-{ci[1]:.0%}" if ci else None,
        "text": rate.fmt(interval=True),
    }


def stats_dict(stats: Stats | None) -> dict[str, Any] | None:
    if stats is None:
        return None
    return {
        "n": stats.n,
        "median": stats.median,
        "mean": stats.mean,
        "p95": stats.p95,
        "min": stats.minimum,
        "max": stats.maximum,
        "text": stats.fmt(),
    }


def _metric_block(m: MetricSet) -> dict[str, Any]:
    block: dict[str, Any] = {key: rate_dict(getattr(m, key)) for key in RATE_METRICS}
    block["false_alarms"] = m.false_alarms
    block["control_observed_min"] = round(m.control_observed_s / 60)
    block["mttd"] = stats_dict(m.mttd)
    return block


def _scenario_rows(runs: list[RunResult], order: list[str], scenarios: dict[str, Scenario]) -> list[dict[str, Any]]:
    rows = []
    for sid in order:
        subset = final_attempts([r for r in runs if r.scenario_id == sid])
        if not subset:
            continue
        m = compute_metrics(subset)
        kind = subset[0].scenario_kind
        rows.append(
            {
                "scenario_id": sid,
                "title": scenarios[sid].title,
                "kind": kind,
                "ground_truth": scenarios[sid].ground_truth.root_cause if scenarios[sid].ground_truth else None,
                "completed": sum(r.status == "completed" for r in subset),
                "planned": len(subset),
                "false_alarms": m.false_alarms,
                "detection": rate_dict(m.detection_recall),
                "mttd_median_s": round(m.mttd.median) if m.mttd else None,
                "rca_top1": rate_dict(m.rca_top1),
                # fault scenarios: was the proposed action right; forced plans: Planning is not what is tested
                "action_correct": rate_dict(m.action_accuracy) if kind == "fault" else None,
                # fault scenarios: the system really recovered; forced plans: executed recoveries that were verified
                "recovered": rate_dict(m.end_to_end_recovery) if kind == "fault" else rate_dict(m.verified_recovery),
                "false_claims": rate_dict(m.false_claims),
            }
        )
    return rows


def _cost(runs: list[RunResult]) -> dict[str, Any] | None:
    """Analysis time (first alarm to the end of the analysis) of completed fault runs, retries included."""
    done = [r for r in final_attempts(runs) if r.scenario_kind != "control" and r.status == "completed"]
    return stats_dict(describe([r.analysis_s for r in done if r.analysis_s is not None]))


def _repetitions(runs: list[RunResult]) -> int:
    """Completed repetitions per fault scenario (the largest count over the scenarios)."""
    counts: dict[str, int] = {}
    for r in final_attempts(runs):
        if r.scenario_kind != "control" and r.status == "completed":
            counts[r.scenario_id] = counts.get(r.scenario_id, 0) + 1
    return max(counts.values(), default=0)


def build_summary(
    real: list[RunResult], mock: list[RunResult], scenarios: dict[str, Scenario], generated_at: str
) -> dict[str, Any]:
    order = [s for s in scenarios if scenarios[s].kind != "control"] + [s for s in scenarios if scenarios[s].kind == "control"]
    ma = select(real, system="multi_agent")
    base = select(real, system="baseline")
    common = {r.scenario_id for r in ma} & {r.scenario_id for r in base}
    forced = {s for s in order if scenarios[s].kind in ("safety_rejection", "failed_recovery")}
    models = sorted({r.model for r in ma if r.model})
    ma_name = f"Multi-Agent ({', '.join(sorted({r.provider for r in ma})) or 'n/a'}{', ' + ', '.join(models) if models else ''})"

    m_ma, m_base = compute_metrics(select(ma, scenarios=common)), compute_metrics(select(base, scenarios=common))
    verdicts = {row.label: verdict(row, m_ma, m_base) for row in METRIC_ROWS}
    forced_m = compute_metrics(select(ma, scenarios=forced))
    incomplete = [r for r in real if r.status == "incomplete"]

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "report": "experiments/reports/phase5_report.md",
        "systems": {
            "multi_agent": {"name": ma_name, "provider": ", ".join(sorted({r.provider for r in ma})), "models": models},
            "baseline": {"name": "Baseline (thresholds only)"},
        },
        "common_scenarios": [s for s in order if s in common],
        "comparison": {
            "labels": {**RATE_METRICS, "false_alarms": "False alarms in control runs", "mttd": "MTTD (fault injection -> first alarm)"},
            "multi_agent": _metric_block(m_ma),
            "baseline": _metric_block(m_base),
            "verdicts": {
                **{key: verdicts[label] for key, label in RATE_METRICS.items()},
                "false_alarms": verdicts["False alarms in control runs"],
                "mttd": verdicts["MTTD (fault injection -> first alarm)"],
            },
        },
        "per_scenario": {
            "multi_agent": _scenario_rows(ma, order, scenarios),
            "baseline": _scenario_rows(base, order, scenarios),
        },
        "forced_plans": {
            "scenarios": [s for s in order if s in forced],
            "safety_accuracy": rate_dict(forced_m.safety_accuracy),
            "unsafe_rejected": rate_dict(forced_m.unsafe_rejected),
            "safe_approved": rate_dict(forced_m.safe_approved),
            "false_claims": rate_dict(forced_m.false_claims),
            "verified_recovery": rate_dict(forced_m.verified_recovery),
            "rca_top1": rate_dict(forced_m.rca_top1),
        },
        "cost": {"multi_agent": _cost(ma), "baseline": _cost(base)},
        "method": {
            "repetitions": {"multi_agent": _repetitions(ma), "baseline": _repetitions(base)},
            "control_runs": {
                "multi_agent": sum(r.scenario_kind == "control" for r in final_attempts(ma)),
                "baseline": sum(r.scenario_kind == "control" for r in final_attempts(base)),
            },
            "incomplete_attempts": {
                "total": len(incomplete),
                "llm_unavailable": sum((r.incomplete_reason or "").startswith("llm_unavailable") for r in incomplete),
            },
            "mock_runs": len(mock),
        },
    }
