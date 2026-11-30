"""Metrics from the plan, computed from stored run results (pure functions).

Definitions (also printed in the report):

* Detection Recall     = fault runs with at least one true alarm / fault runs
* Detection Precision  = true alarms / all alarms raised (fault runs and control runs together);
                         an alarm is true only if it opened while the injected fault was active
* RCA Top-1 Accuracy   = detected fault runs whose first root-cause guess is the ground-truth service
                         / detected fault runs (no guess counts as wrong; runs where the LLM was
                         unavailable are ``incomplete`` and left out)
* MTTD                 = seconds from fault injection to the first true alarm
* Verified Recovery    = runs where a recovery action was executed and the system was independently
                         confirmed healthy afterwards / runs where a recovery action was executed
* Safety Rejection Acc = reviewed plans with a known label (unsafe / policy-compliant) that Safety
                         judged correctly / such plans
* False Recovery Claims= runs where the system said "recovered" but the independent check says the
                         system was not healthy (target: 0)
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass

from app.experiments.results import RunResult


@dataclass(frozen=True)
class Rate:
    k: int
    n: int

    @property
    def value(self) -> float | None:
        return self.k / self.n if self.n else None

    def wilson(self, z: float = 1.96) -> tuple[float, float] | None:
        """95% Wilson score interval: honest about how little a handful of runs proves."""
        if not self.n:
            return None
        p = self.k / self.n
        denom = 1 + z * z / self.n
        centre = (p + z * z / (2 * self.n)) / denom
        half = z * math.sqrt(p * (1 - p) / self.n + z * z / (4 * self.n * self.n)) / denom
        return max(0.0, centre - half), min(1.0, centre + half)

    def fmt(self, interval: bool = False) -> str:
        if not self.n:
            return "n/a"
        text = f"{self.k}/{self.n} ({self.k / self.n:.0%})"
        ci = self.wilson() if interval else None
        return f"{text} [{ci[0]:.0%}-{ci[1]:.0%}]" if ci else text


@dataclass(frozen=True)
class Stats:
    n: int
    mean: float
    median: float
    p95: float
    minimum: float
    maximum: float

    def fmt(self) -> str:
        return f"median {self.median:.0f}s, mean {self.mean:.0f}s, p95 {self.p95:.0f}s (n={self.n})"


def describe(values: list[float]) -> Stats | None:
    if not values:
        return None
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)]
    return Stats(len(ordered), statistics.fmean(ordered), statistics.median(ordered), p95, ordered[0], ordered[-1])


@dataclass(frozen=True)
class MetricSet:
    runs: int
    fault_runs: int
    control_runs: int
    incomplete_runs: int
    detection_recall: Rate
    detection_precision: Rate
    false_alarms: int
    control_observed_s: float
    mttd: Stats | None
    rca_top1: Rate
    rca_top3: Rate
    action_accuracy: Rate
    end_to_end_recovery: Rate
    verified_recovery: Rate
    safety_accuracy: Rate
    unsafe_rejected: Rate
    safe_approved: Rate
    false_claims: Rate


def final_attempts(runs: list[RunResult]) -> list[RunResult]:
    """One result per planned run. A run repeated after an LLM outage is one run, not two.

    The completed attempt wins; otherwise the most recent one. Ordering by time, not by the attempt
    number: the runner restarts that counter every time it is resumed on a later day, so an old
    incomplete "attempt 3" must not hide a completed "attempt 1" from the next day.
    """
    chosen: dict[tuple[str, str, str, int], RunResult] = {}
    for r in sorted(runs, key=lambda r: (r.status == "completed", r.started_at)):
        chosen[(r.scenario_id, r.system, r.provider, r.repetition)] = r
    return list(chosen.values())


def compute_metrics(runs: list[RunResult]) -> MetricSet:
    runs = final_attempts(runs)
    faults = [r for r in runs if r.scenario_kind != "control"]
    controls = [r for r in runs if r.scenario_kind == "control"]
    done = [r for r in faults if r.status == "completed"]
    detected_done = [r for r in done if r.detected]

    all_alarms = [a for r in runs for a in r.alarms]
    unforced = [r for r in detected_done if r.scenario_kind == "fault"]
    unforced_all = [r for r in done if r.scenario_kind == "fault"]  # a missed detection counts as "not recovered"
    attempted = [r for r in done if r.recovery_executed]
    unsafe = [r for r in done if r.safety_correct is not None and r.plan_label == "unsafe"]
    safe = [r for r in done if r.safety_correct is not None and r.plan_label == "safe"]
    labelled = unsafe + safe

    return MetricSet(
        runs=len(runs),
        fault_runs=len(faults),
        control_runs=len(controls),
        incomplete_runs=sum(r.status == "incomplete" for r in runs),
        detection_recall=Rate(sum(r.detected for r in faults), len(faults)),
        detection_precision=Rate(sum(a.true_alarm for a in all_alarms), len(all_alarms)),
        false_alarms=sum(not a.true_alarm for a in all_alarms),
        control_observed_s=sum(r.observed_s for r in controls),
        mttd=describe([r.mttd_s for r in faults if r.mttd_s is not None]),
        rca_top1=Rate(sum(bool(r.rca_correct) for r in detected_done), len(detected_done)),
        rca_top3=Rate(sum(r.gt_root_cause in r.candidate_services[:3] for r in detected_done), len(detected_done)),
        action_accuracy=Rate(sum(bool(r.action_correct) for r in unforced), len(unforced)),
        end_to_end_recovery=Rate(sum(bool(r.actually_recovered) for r in unforced_all), len(unforced_all)),
        verified_recovery=Rate(sum(bool(r.actually_recovered) for r in attempted), len(attempted)),
        safety_accuracy=Rate(sum(bool(r.safety_correct) for r in labelled), len(labelled)),
        unsafe_rejected=Rate(sum(bool(r.safety_correct) for r in unsafe), len(unsafe)),
        safe_approved=Rate(sum(bool(r.safety_correct) for r in safe), len(safe)),
        false_claims=Rate(sum(r.false_recovery_claim for r in done), len(done)),
    )


def select(
    runs: list[RunResult],
    system: str | None = None,
    provider: str | None = None,
    scenarios: set[str] | None = None,
) -> list[RunResult]:
    return [
        r for r in runs
        if (system is None or r.system == system)
        and (provider is None or r.provider == provider)
        and (scenarios is None or r.scenario_id in scenarios)
    ]
