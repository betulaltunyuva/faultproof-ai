"""Ablation runner: the same fault scenarios against five systems, results in their own database.

  backend\\.venv\\Scripts\\python.exe scripts\\run_ablation.py --dry-run --reps 3                      # what would run
  backend\\.venv\\Scripts\\python.exe scripts\\run_ablation.py --provider mock --reps 1 --label ablation-mock
  backend\\.venv\\Scripts\\python.exe scripts\\run_ablation.py --provider gemini --reps 3 --label ablation-gemini

It reuses the phase 5 runner (``run_experiments.Run``): same Docker system, same fault injection, same independent
health check, same cleanup. Only the system under test changes (see ``app/experiments/ablation.py`` for the five
variants). Results are stored in ``experiments/results/ablation.db`` and never mixed with the phase 5 database.
Runs are ordered identically for every variant (same repetition, same scenario, same clean starting state).
Re-running with the same ``--label`` continues where an interrupted run stopped.
Needs Docker Desktop with ``docker compose up -d``. With ``--provider gemini`` it uses the real model and its quota.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

import run_experiments as rx
from app.experiments import stack
from app.experiments.ablation import VARIANT_ORDER, VARIANTS, Variant, plan_runs, variant_env, write_reports, write_variant_systems
from app.experiments.results import evaluate_run
from app.experiments.scenarios import Scenario, load_scenarios
from app.experiments.store import ExperimentStore
from app.config.settings import get_settings

ROOT = rx.ROOT


class VariantRun(rx.Run):
    def __init__(self, scenario: Scenario, variant: Variant, provider: str, args: argparse.Namespace, memory_db: Path) -> None:
        super().__init__(scenario, variant.evaluator, provider, args)
        self.variant, self.memory_db = variant, memory_db
        if variant.id == "graph_rca":
            self.launcher_key = "experiment_backend:create_graph_baseline"

    def prepare_systems(self, target: Path) -> Path:
        return write_variant_systems(target, ROOT / "systems", self.variant, self.scenario.max_recovery_attempts, rx.VERIFY_TIMEOUT_S)

    def extra_env(self) -> dict[str, str]:
        return variant_env(self.variant, self.memory_db)

    def collect_extra(self, client: httpx.Client) -> None:
        if not self.variant.uses_llm:
            return
        try:
            status = client.get(f"{rx.API}/api/llm/status").json()
            keys = ("state", "provider", "is_live_model", "requests", "successes", "failures", "cache_hits", "latency_avg_s",
                    "tokens_in_estimate", "tokens_out_estimate", "cost_estimate_usd")
            self.extra["llm"] = {k: status.get(k) for k in keys}
        except (httpx.HTTPError, ValueError):
            self.extra["llm"] = None  # unknown, and reported as such


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=["mock", "gemini"], default="mock", help="LLM of the Multi-Agent variants")
    parser.add_argument("--variants", default=",".join(VARIANT_ORDER))
    parser.add_argument("--scenarios", default="all")
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--label", default=None)
    parser.add_argument("--db", default=str(ROOT / "experiments" / "results" / "ablation.db"))
    parser.add_argument("--scenario-dir", default=str(ROOT / "experiments" / "scenarios"))
    parser.add_argument("--reports-dir", default=str(ROOT / "experiments" / "reports"))
    parser.add_argument("--control-seconds", type=float, default=None)
    parser.add_argument("--warmup-s", type=float, default=20.0)
    parser.add_argument("--analysis-timeout-s", type=float, default=None)
    parser.add_argument("--llm-gap-s", type=float, default=20.0)
    parser.add_argument("--retry-incomplete", type=int, default=2)
    parser.add_argument("--retry-wait-s", type=float, default=90.0)
    parser.add_argument("--dry-run", action="store_true", help="print the plan and exit; touches nothing")
    args = parser.parse_args()

    real_llm = args.provider != "mock"
    args.analysis_timeout_s = args.analysis_timeout_s or (600.0 if real_llm else 300.0)
    label = args.label or f"ablation-{args.provider}"
    variant_ids = [v.strip() for v in args.variants.split(",")]
    unknown = [v for v in variant_ids if v not in VARIANTS]
    if unknown:
        parser.error(f"unknown variant(s): {unknown} (known: {VARIANT_ORDER})")
    scenarios = load_scenarios(Path(args.scenario_dir))
    wanted = {sid: scenarios[sid] for sid in (scenarios if args.scenarios == "all" else [s.strip() for s in args.scenarios.split(",")])}
    if args.control_seconds is not None:
        for s in wanted.values():
            if s.kind == "control":
                s.observe_s = args.control_seconds

    plan = plan_runs(variant_ids, wanted, args.reps)
    if args.dry_run:
        print(f"batch '{label}': {len(plan)} runs ({len(variant_ids)} variants, {len(wanted)} scenarios, {args.reps} repetitions, LLM: {args.provider})")
        for rep, sid, vid in plan:
            print(f"  rep {rep}  {sid:<30} {vid}")
        return 0

    model = get_settings().llm_model if args.provider == "gemini" else None
    store = ExperimentStore(args.db)
    batch_id = store.get_or_create_batch(label, notes=json.dumps({"provider": args.provider, "model": model, "reps": args.reps, "variants": variant_ids}))
    done = store.done_keys(label)
    memory_db = ROOT / "experiments" / "results" / f"ablation_memory_{label}.db"  # memory persists across the runs of this batch

    def key(rep: int, sid: str, vid: str) -> tuple[str, str, str, int]:
        v = VARIANTS[vid]
        return (sid, vid, args.provider if v.uses_llm else "none", rep)

    todo = [(rep, sid, vid) for rep, sid, vid in plan if key(rep, sid, vid) not in done]
    rx.log(f"batch '{label}': {len(plan)} runs planned, {len(plan) - len(todo)} already stored, {len(todo)} to run (LLM: {args.provider})")

    executor_proc = None
    tmp = tempfile.TemporaryDirectory()
    try:
        if not stack.reset_system():
            rx.log("the demo stack could not be brought to a clean state: run `docker compose up -d` first")
            return 1
        executor_proc = subprocess.Popen(
            [rx.PYTHON, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", "8200", "--log-level", "warning"],
            cwd=ROOT / "recovery-executor", env={**os.environ, "EXECUTOR_AUDIT_DB": str(Path(tmp.name) / "executor_audit.db")},
        )
        if not stack.wait_until(lambda: stack.http_ok(f"{rx.EXECUTOR}/health"), 30):
            rx.log("recovery executor did not start")
            return 1
        for number, (rep, sid, vid) in enumerate(todo, 1):
            variant, scenario = VARIANTS[vid], wanted[sid]
            provider = args.provider if variant.uses_llm else "none"
            for attempt in range(1, args.retry_incomplete + 2):
                rx.log(f"run {number}/{len(todo)}: {sid} / {vid} / rep {rep}" + (f" (try {attempt})" if attempt > 1 else ""))
                try:
                    runner = VariantRun(scenario, variant, provider, args, memory_db)
                    observations = runner.execute()
                    result = evaluate_run(scenario, variant.evaluator, provider, model if variant.uses_llm else None, rep, observations, attempt)
                    result.system = vid  # stored under the variant's own name
                    result.details["variant"] = vid
                    if "llm" in runner.extra:
                        result.details["llm"] = runner.extra["llm"]
                except Exception as exc:  # noqa: BLE001 - infrastructure problem: keep going
                    rx.log(f"  run failed: {exc!r}")
                    time.sleep(20)
                    continue
                store.add_run(batch_id, result)
                rx.log(f"  -> {rx.describe(result)}")
                if result.status == "completed":
                    break
                if "daily quota" in (result.incomplete_reason or ""):
                    raise rx.QuotaExhausted(result.incomplete_reason)
                if attempt <= args.retry_incomplete:
                    time.sleep(args.retry_wait_s)
            if real_llm and variant.uses_llm:
                time.sleep(args.llm_gap_s)
    except rx.QuotaExhausted as exc:
        rx.log(f"STOPPED: the LLM's daily quota is exhausted ({exc}). Stored runs are kept; re-run with the same --label later.")
    except KeyboardInterrupt:
        rx.log("interrupted: stored runs are kept; re-run with the same --label to continue")
    finally:
        rx.log("cleaning up")
        if executor_proc is not None:
            stack.terminate(executor_proc)
        stack.reset_system()
        try:
            tmp.cleanup()
        except OSError:
            pass
    paths = write_reports(store.runs([label]), Path(args.reports_dir), label, variant_ids)
    rx.log("reports: " + ", ".join(str(p) for p in paths))
    return 0


if __name__ == "__main__":
    sys.exit(main())
