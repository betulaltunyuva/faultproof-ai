"""Benchmark and ablation study: five systems, the same scenarios, honest numbers.

Systems (each adds exactly one thing to the previous one; their definitions are printed in every report):

1. ``rule_baseline``  thresholds + restart the worst service, no analysis, no verification (the phase 5 baseline).
2. ``graph_rca``      the same, but the root cause is found with the dependency graph and ``dependency_up`` metrics
                      (no LLM): isolates what *structure* alone buys.
3. ``ma_no_memory``   the Multi-Agent pipeline (LLM Diagnosis/Planning, Safety, Recovery, Verification) with hypothesis
                      testing, tracing and incident memory switched OFF.
4. ``ma_hypothesis``  3 + evidence-based hypothesis testing (still no memory, no traces).
5. ``full``           4 + incident memory + distributed traces: everything FaultProof AI does.

Results go to their own database and ``experiments/reports/ablation_*`` files; the phase 5 results are never touched or
mixed in. Mock-LLM batches and real-LLM batches are reported in separate sections. The ground truth lives only in the
scenario files and in the evaluation code: no agent reads it.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.experiments.baseline import ThresholdBaseline, create_baseline_app, pick_worst
from app.experiments.metrics import MetricSet, Rate, compute_metrics, describe, final_attempts
from app.experiments.results import RunResult
from app.experiments.scenarios import Scenario
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import build_dependency_graph
from app.tools.metrics import MetricsSnapshot

VARIANT_ORDER = ["rule_baseline", "graph_rca", "ma_no_memory", "ma_hypothesis", "full"]


@dataclass(frozen=True)
class Variant:
    id: str
    title: str
    kind: str  # "baseline": handled by a ThresholdBaseline subclass; "agents": the Multi-Agent app
    uses_llm: bool
    hypothesis_testing: bool = False
    tracing: bool = False
    memory: bool = False
    definition: str = ""

    @property
    def scenario_system(self) -> str:
        """Which ``systems`` entry of a scenario file this variant belongs to."""
        return "multi_agent" if self.kind == "agents" else "baseline"

    @property
    def evaluator(self) -> str:
        return self.scenario_system


VARIANTS: dict[str, Variant] = {
    v.id: v
    for v in [
        Variant("rule_baseline", "Rule-Based Baseline", "baseline", False, definition="thresholds, restart the worst service, declare success without checking"),
        Variant("graph_rca", "Graph-Based Root Cause Analysis", "baseline", False, definition="like the baseline, but the root cause is the deepest failing component of the dependency graph (dependency_up metrics)"),
        Variant("ma_no_memory", "Multi-Agent without Incident Memory", "agents", True, definition="LLM Diagnosis/Planning + Safety + Recovery + Verification; no hypothesis testing, no traces, no memory"),
        Variant("ma_hypothesis", "Multi-Agent with Hypothesis Verification", "agents", True, hypothesis_testing=True, definition="adds rival-hypothesis scoring and read-only tests; still no memory, no traces"),
        Variant("full", "Full FaultProof AI", "agents", True, hypothesis_testing=True, tracing=True, memory=True, definition="adds distributed traces and incident memory"),
    ]
}


# --- graph-based root cause (no LLM) -----------------------------------------------------------


def graph_pick(system: SystemConfig, affected: list[str], metrics: MetricsSnapshot | None) -> tuple[str, str]:
    """The deepest anomalous component: affected services plus every dependency a caller reports down; ties by error rate."""
    graph = build_dependency_graph(system)
    down = {dep for _, dep in (metrics.dependencies_down if metrics else []) if dep in graph}
    anomalous = {s for s in affected if s in graph} | down
    if not anomalous:
        raise ValueError("no anomalous services")
    sinks = [s for s in anomalous if not any(d in anomalous for d in graph.successors(s))]  # nothing failing underneath
    order = [s.id for s in system.services]

    def badness(service: str) -> tuple[int, float, int]:
        total = metrics.requests.get(service, 0.0) if metrics else 0.0
        rate = metrics.errors_5xx.get(service, 0.0) / total if total > 0 else 0.0
        return (1 if service in down else 0, rate, -order.index(service))

    best = max(sinks, key=badness)
    why = "reported down by a caller's dependency_up" if best in down else "deepest failing service in the dependency graph"
    return best, f"{why} ({len(anomalous)} anomalous, {len(sinks)} without a failing dependency)"


class GraphRcaBaseline(ThresholdBaseline):
    def choose(self, affected: list[str], metrics: MetricsSnapshot | None) -> tuple[str, str]:
        try:
            return graph_pick(self.system, affected, metrics)
        except ValueError:
            return pick_worst(affected, metrics, [s.id for s in self.system.services])


def create_graph_baseline_app(registry, db_path: str, executor_url: str):  # type: ignore[no-untyped-def]
    return create_baseline_app(registry, db_path, executor_url, baseline_cls=GraphRcaBaseline)


# --- configuration of a variant -----------------------------------------------------------------


def write_variant_systems(target: Path, source: Path, variant: Variant, max_recovery_attempts: int, verify_timeout_s: float) -> Path:
    """Copy of systems/ with the variant's switches (hypothesis testing, tracing) and the scenario's limits."""
    target.mkdir(parents=True, exist_ok=True)
    for path in source.glob("*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data.setdefault("safety", {})["max_recovery_attempts"] = max_recovery_attempts
        data["verification"]["timeout_s"] = verify_timeout_s
        data.setdefault("analysis", {})["hypothesis_testing"] = variant.hypothesis_testing
        if not variant.tracing:
            data.pop("tracing", None)
        (target / path.name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target


def variant_env(variant: Variant, memory_db: Path | None) -> dict[str, str]:
    env = {"FAULTPROOF_MEMORY": "1" if variant.memory else "0"}
    if variant.memory and memory_db is not None:
        env["FAULTPROOF_MEMORY_DB"] = str(memory_db)  # kept across the runs of one batch (that is what memory is for)
    return env


def plan_runs(variants: list[str], scenarios: dict[str, Scenario], reps: int) -> list[tuple[int, str, str]]:
    """(repetition, scenario_id, variant_id) in a fixed order: every variant meets every scenario in every repetition."""
    plan = []
    for rep in range(1, reps + 1):
        for sid, scenario in scenarios.items():
            for vid in variants:
                if VARIANTS[vid].scenario_system in scenario.systems:
                    plan.append((rep, sid, vid))
    return plan


# --- reporting ----------------------------------------------------------------------------------

METRIC_ROWS: list[tuple[str, str]] = [
    ("detection_recall", "Detection recall"),
    ("detection_precision", "Detection precision"),
    ("rca_top1", "Root cause Top-1"),
    ("rca_top3", "Root cause Top-3"),
    ("end_to_end_recovery", "End-to-end recovery (really healthy)"),
    ("verified_recovery", "Verified recovery success (of executed recoveries)"),
    ("false_claims", "False recovery claims (target 0)"),
    ("safety_accuracy", "Safety rejection accuracy (labelled plans)"),
]


def _runs_of(runs: list[RunResult], variant: Variant, provider: str) -> list[RunResult]:
    wanted = provider if variant.uses_llm else "none"
    return [r for r in runs if r.system == variant.id and r.provider == wanted]


def compare_rates(a: Rate, b: Rate, a_name: str, b_name: str) -> str:
    """What the numbers support. Overlapping 95% intervals mean no supported difference, whatever the point estimates say."""
    if not a.n or not b.n:
        return "not comparable (no data)"
    (alo, ahi), (blo, bhi) = a.wilson(), b.wilson()  # type: ignore[misc]
    if ahi < blo:
        return f"supported: {b_name} higher than {a_name} (95% intervals do not overlap)"
    if bhi < alo:
        return f"supported: {a_name} higher than {b_name} (95% intervals do not overlap)"
    return f"no supported difference ({a.k}/{a.n} vs {b.k}/{b.n}: intervals overlap)"


def _rate_dict(rate: Rate) -> dict[str, Any]:
    ci = rate.wilson()
    return {"k": rate.k, "n": rate.n, "value": rate.value, "low": ci[0] if ci else None, "high": ci[1] if ci else None, "text": rate.fmt(interval=True)}


def _time_dict(values: list[float]) -> dict[str, Any] | None:
    stats = describe(values)
    return None if stats is None else {"n": stats.n, "mean": round(stats.mean, 2), "median": round(stats.median, 2), "min": round(stats.minimum, 2), "max": round(stats.maximum, 2)}


def _llm_summary(done: list[RunResult]) -> dict[str, Any]:
    stats = [r.details["llm"] for r in done if isinstance(r.details.get("llm"), dict)]
    if not stats:
        return {"runs_with_data": 0}
    requests = [s.get("requests", 0) for s in stats]
    latency = [s["latency_avg_s"] for s in stats if s.get("latency_avg_s") is not None]
    costs = [s["cost_estimate_usd"] for s in stats if s.get("cost_estimate_usd") is not None]
    failed = sum(sum((s.get("failures") or {}).values()) for s in stats)
    return {
        "runs_with_data": len(stats),
        "calls_per_run": _time_dict([float(x) for x in requests]),
        "calls_total": sum(requests),
        "failed_calls_total": failed,
        "cache_hits_total": sum(s.get("cache_hits", 0) for s in stats),
        "latency_avg_s": _time_dict(latency),
        "cost_estimate_usd_total": round(sum(costs), 6) if costs else None,
    }


def summarize_variant(runs: list[RunResult], variant: Variant, provider: str) -> dict[str, Any]:
    chosen = final_attempts(_runs_of(runs, variant, provider))
    metrics: MetricSet = compute_metrics(chosen)
    done = [r for r in chosen if r.status == "completed" and r.scenario_kind != "control"]
    recovered = [r for r in done if r.actually_recovered and r.recovery_executed and r.mttd_s is not None and r.analysis_s is not None]
    reasons: dict[str, int] = {}
    for r in chosen:
        if r.status == "incomplete":
            reasons[(r.incomplete_reason or "unknown")[:80]] = reasons.get((r.incomplete_reason or "unknown")[:80], 0) + 1
    all_attempts = _runs_of(runs, variant, provider)
    return {
        "variant": variant.id,
        "title": variant.title,
        "runs": len(chosen),
        "completed": sum(r.status == "completed" for r in chosen),
        "incomplete": metrics.incomplete_runs,
        "incomplete_rate": round(metrics.incomplete_runs / len(chosen), 3) if chosen else None,
        "failed_attempts_not_hidden": len(all_attempts) - len(chosen),
        "incomplete_reasons": reasons,
        "metrics": {key: _rate_dict(getattr(metrics, key)) for key, _ in METRIC_ROWS},
        "false_alarms": metrics.false_alarms,
        "mttd_s": _time_dict([r.mttd_s for r in chosen if r.mttd_s is not None]),
        "time_to_verified_recovery_s": _time_dict([r.mttd_s + r.analysis_s for r in recovered]),  # type: ignore[operator]
        "llm": _llm_summary(done) if variant.uses_llm else None,
        "per_scenario": _per_scenario(chosen),
    }


def _per_scenario(runs: list[RunResult]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sid in sorted({r.scenario_id for r in runs}):
        group = [r for r in runs if r.scenario_id == sid and r.status == "completed"]
        faulty = [r for r in group if r.scenario_kind != "control"]
        out[sid] = {
            "completed": len(group),
            "rca_top1": _rate_dict(Rate(sum(bool(r.rca_correct) for r in faulty if r.detected), sum(r.detected for r in faulty))),
            "recovered": _rate_dict(Rate(sum(bool(r.actually_recovered) for r in faulty), len(faulty))),
        }
    return out


def build_ablation(runs: list[RunResult], variants: list[str] | None = None, label: str = "") -> dict[str, Any]:
    """Everything the report shows, as data (the Markdown and CSV are rendered from this)."""
    chosen_variants = [VARIANTS[v] for v in (variants or VARIANT_ORDER)]
    groups = []
    for provider in ("gemini", "mock"):
        if not any(r.provider == provider for r in runs):
            continue
        summaries = [summarize_variant(runs, v, provider) for v in chosen_variants]
        by_id = {s["variant"]: s for s in summaries}
        steps = []
        for prev, nxt in zip(chosen_variants, chosen_variants[1:]):
            for key, name in (("rca_top1", "Root cause Top-1"), ("end_to_end_recovery", "End-to-end recovery"), ("false_claims", "False recovery claims")):
                a, b = by_id[prev.id]["metrics"][key], by_id[nxt.id]["metrics"][key]
                steps.append(
                    {
                        "from": prev.id, "to": nxt.id, "metric": name,
                        "verdict": compare_rates(Rate(a["k"], a["n"]), Rate(b["k"], b["n"]), prev.id, nxt.id),
                    }
                )
        groups.append({"provider": provider, "real_llm": provider != "mock", "variants": summaries, "steps": steps})
    return {
        "schema_version": 1,
        "label": label,
        "definitions": [{"id": v.id, "title": v.title, "definition": v.definition, "uses_llm": v.uses_llm} for v in chosen_variants],
        "groups": groups,
        "notes": [
            "Rates are k/n with 95% Wilson intervals. With a handful of runs per cell the intervals are wide: overlapping intervals mean the data does not support a difference.",
            "Mock-LLM results only show that the pipeline works; they say nothing about the quality of a real model.",
            "Unfinished runs (for example the model was unavailable) are counted and listed, never dropped.",
            "Time to verified recovery = MTTD + the system's own analysis time, for runs that executed a recovery and really ended healthy.",
            "Incident memory accumulates across the runs of a batch (that is what it is for); the ground truth is never given to any agent.",
        ],
    }


def render_markdown(data: dict[str, Any]) -> str:
    lines = [f"# Ablation study{': ' + data['label'] if data['label'] else ''}", ""]
    lines += [f"> {n}" for n in data["notes"]]
    lines += ["", "## Systems compared", "", "| id | System | Definition |", "|---|---|---|"]
    lines += [f"| `{d['id']}` | {d['title']} | {d['definition']} |" for d in data["definitions"]]
    for group in data["groups"]:
        kind = "real LLM" if group["real_llm"] else "MOCK LLM: pipeline check only, not evidence about a real model"
        lines += ["", f"## Results ({group['provider']}: {kind})", ""]
        head = "| Metric | " + " | ".join(v["variant"] for v in group["variants"]) + " |"
        lines += [head, "|---|" + "---|" * len(group["variants"])]
        for key, name in METRIC_ROWS:
            lines.append(f"| {name} | " + " | ".join(v["metrics"][key]["text"] for v in group["variants"]) + " |")

        def t(stats: dict[str, Any] | None, field: str) -> str:
            return "n/a" if not stats else f"{stats[field]:.1f}s (n={stats['n']})"

        lines.append("| MTTD median | " + " | ".join(t(v["mttd_s"], "median") for v in group["variants"]) + " |")
        lines.append("| MTTD mean | " + " | ".join(t(v["mttd_s"], "mean") for v in group["variants"]) + " |")
        lines.append("| Time to verified recovery (median) | " + " | ".join(t(v["time_to_verified_recovery_s"], "median") for v in group["variants"]) + " |")
        lines.append("| False alarms (control runs) | " + " | ".join(str(v["false_alarms"]) for v in group["variants"]) + " |")
        lines += ["", "### Cost and reliability", "", head, "|---|" + "---|" * len(group["variants"])]
        lines.append("| Runs (completed / total) | " + " | ".join(f"{v['completed']}/{v['runs']}" for v in group["variants"]) + " |")
        lines.append("| Unfinished-run rate | " + " | ".join("n/a" if v["incomplete_rate"] is None else f"{v['incomplete_rate']:.0%}" for v in group["variants"]) + " |")
        lines.append("| Extra attempts (repeated runs) | " + " | ".join(str(v["failed_attempts_not_hidden"]) for v in group["variants"]) + " |")

        def llm(v: dict[str, Any], f) -> str:  # type: ignore[no-untyped-def]
            if v["llm"] is None:
                return "no LLM"
            return f(v["llm"]) if v["llm"].get("runs_with_data") else "no data"

        lines.append("| LLM calls per run (median) | " + " | ".join(llm(v, lambda s: "n/a" if not s["calls_per_run"] else f"{s['calls_per_run']['median']:.1f}") for v in group["variants"]) + " |")
        lines.append("| Failed LLM calls (total) | " + " | ".join(llm(v, lambda s: str(s["failed_calls_total"])) for v in group["variants"]) + " |")
        lines.append("| LLM latency per call (mean) | " + " | ".join(llm(v, lambda s: t(s["latency_avg_s"], "mean")) for v in group["variants"]) + " |")
        lines.append("| Estimated API cost (total) | " + " | ".join(llm(v, lambda s: "not configured" if s["cost_estimate_usd_total"] is None else f"${s['cost_estimate_usd_total']:.4f}") for v in group["variants"]) + " |")
        reasons = [(v["variant"], r, n) for v in group["variants"] for r, n in v["incomplete_reasons"].items()]
        if reasons:
            lines += ["", "Unfinished runs by reason:", ""] + [f"* `{vid}`: {n} x {reason}" for vid, reason, n in reasons]
        lines += ["", "### What each added component is supported to change", "", "| Step | Metric | Verdict |", "|---|---|---|"]
        lines += [f"| {s['from']} -> {s['to']} | {s['metric']} | {s['verdict']} |" for s in group["steps"]]
        lines += ["", "### Per scenario (really recovered, k/n)", "", "| Scenario | " + " | ".join(v["variant"] for v in group["variants"]) + " |", "|---|" + "---|" * len(group["variants"])]
        scenarios = sorted({sid for v in group["variants"] for sid in v["per_scenario"]})
        for sid in scenarios:
            cells = [v["per_scenario"].get(sid, {}).get("recovered", {}).get("text", "-").split(" [")[0] for v in group["variants"]]
            lines.append(f"| `{sid}` | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def render_csv(runs: list[RunResult]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["variant", "provider", "scenario", "repetition", "attempt", "status", "incomplete_reason", "detected", "mttd_s", "rca_correct", "predicted", "analysis_s", "claimed_recovered", "actually_recovered", "llm_calls", "llm_failed_calls"])
    for r in runs:
        llm = r.details.get("llm") if isinstance(r.details.get("llm"), dict) else {}
        writer.writerow([
            r.system, r.provider, r.scenario_id, r.repetition, r.attempt, r.status, r.incomplete_reason or "", int(r.detected),
            r.mttd_s if r.mttd_s is not None else "", "" if r.rca_correct is None else int(r.rca_correct), r.predicted_root_cause or "",
            r.analysis_s if r.analysis_s is not None else "", int(r.claimed_recovered), "" if r.actually_recovered is None else int(r.actually_recovered),
            llm.get("requests", ""), sum((llm.get("failures") or {}).values()) if llm else "",
        ])
    return out.getvalue()


def write_reports(runs: list[RunResult], directory: Path, label: str, variants: list[str] | None = None) -> list[Path]:
    """Markdown, JSON and CSV into ``directory`` as ``ablation_<label>.*`` (never anything named phase5_*)."""
    directory.mkdir(parents=True, exist_ok=True)
    data = build_ablation(runs, variants, label)
    stem = directory / f"ablation_{label}"
    paths = [stem.with_suffix(".md"), stem.with_suffix(".json"), Path(f"{stem}_runs.csv")]
    paths[0].write_text(render_markdown(data), encoding="utf-8", newline="\n")
    paths[1].write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    paths[2].write_text(render_csv(runs), encoding="utf-8", newline="\n")
    return paths
